"""Local, append-only reconciliation of payment and ledger CSV exports."""
from __future__ import annotations

import argparse
import csv
from itertools import groupby
import json
import re
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from typing import TextIO

HEADER = ["id", "reference", "currency", "amount_minor", "booked_on"]
SOURCES = ("payment", "ledger")
SCHEMA = ("""
CREATE TABLE IF NOT EXISTS entries (
    source TEXT NOT NULL CHECK (source IN ('payment', 'ledger')),
    id TEXT NOT NULL,
    reference TEXT NOT NULL,
    currency TEXT NOT NULL,
    amount_minor INTEGER NOT NULL CHECK (typeof(amount_minor) = 'integer'),
    booked_on TEXT NOT NULL,
    PRIMARY KEY (source, id)
) WITHOUT ROWID""", """
CREATE INDEX IF NOT EXISTS reconciliation_order
    ON entries(currency, reference, source, id)""")
SIGNED_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,18})")
CURRENCY = re.compile(r"[A-Z]{3}")
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
TOKEN = re.compile(r"[^\x00-\x1f\x7f]{1,128}")


class InputError(ValueError):
    """Malformed feed or conflicting immutable identity."""


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    return sqlite3.connect(path)


def parse(row: list[str]) -> tuple[str, str, str, int, str]:
    if len(row) != len(HEADER):
        raise InputError("expected five columns")
    entry_id, reference, currency, amount, booked_on = row
    if any(not TOKEN.fullmatch(s) or s != s.strip() for s in (entry_id, reference)):
        raise InputError("id and reference must be 1–128 characters with no surrounding space or control characters")
    if not CURRENCY.fullmatch(currency):
        raise InputError("currency must be three uppercase ASCII letters")
    if not SIGNED_DECIMAL.fullmatch(amount):
        raise InputError("amount_minor must be an integer in minor units")
    units = int(amount)
    if not -(2**63) <= units < 2**63:
        raise InputError("amount_minor exceeds signed 64-bit range")
    if not DATE.fullmatch(booked_on):
        raise InputError("booked_on must be a real YYYY-MM-DD date")
    try:
        date.fromisoformat(booked_on)
    except ValueError as exc:
        raise InputError("booked_on must be a real YYYY-MM-DD date") from exc
    return entry_id, reference, currency, units, booked_on


@contextmanager
def import_transaction(db: sqlite3.Connection):
    """Keep one feed atomic without committing the caller's transaction."""
    nested = db.in_transaction
    if nested:
        db.execute("SAVEPOINT reconcile_import")
    else:
        # Reserve the writer before checking identities or inserting rows.
        db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("RELEASE SAVEPOINT reconcile_import" if nested else "COMMIT")
    except BaseException:
        if db.in_transaction:
            if nested:
                db.execute("ROLLBACK TO SAVEPOINT reconcile_import")
                db.execute("RELEASE SAVEPOINT reconcile_import")
            else:
                db.execute("ROLLBACK")
        raise


def import_csv(db: sqlite3.Connection, source: str, stream: TextIO) -> dict:
    if source not in SOURCES:
        raise InputError("invalid source")
    reader = csv.reader(stream, strict=True)
    # Standalone imports preserve the CLI's empty initialized database on
    # input failure. Nested imports keep schema changes in the caller's scope.
    nested = db.in_transaction
    if not nested:
        for statement in SCHEMA:
            db.execute(statement)
    inserts = replays = 0
    with import_transaction(db):
        if nested:
            for statement in SCHEMA:
                db.execute(statement)
        try:
            if next(reader, None) != HEADER:
                raise InputError("expected header: " + ",".join(HEADER))
            for row in reader:
                entry = parse(row)
                cur = db.execute(
                    """INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source, id) DO NOTHING""",
                    (source, *entry),
                )
                if cur.rowcount == 1:
                    inserts += 1
                    continue
                old = db.execute(
                    """SELECT reference, currency, amount_minor, booked_on
                    FROM entries WHERE source = ? AND id = ?""",
                    (source, entry[0]),
                ).fetchone()
                if old != entry[1:]:
                    raise InputError(f"conflicting record for {source} id {entry[0]!r}")
                replays += 1
        except (InputError, csv.Error, UnicodeError) as exc:
            raise InputError(f"CSV near line {max(1, reader.line_num)}: {exc}") from exc
    return {"inserted": inserts, "replayed": replays, "source": source}


def report(db: sqlite3.Connection):
    """Yield ordered groups from one SQLite read snapshot."""
    cursor = db.execute(
        """SELECT currency, reference, source, id, amount_minor, booked_on
        FROM entries ORDER BY currency, reference, source, id"""
    )
    for (currency, reference), group in groupby(cursor, key=lambda row: row[:2]):
        sides: dict[str, list[dict]] = {s: [] for s in SOURCES}
        for _, _, source, entry_id, units, booked_on in group:
            sides[source].append(
                {"id": entry_id, "amount_minor": units, "booked_on": booked_on}
            )
        payments, ledger = sides["payment"], sides["ledger"]
        delta = None
        if len(payments) > 1 or len(ledger) > 1:
            state = "ambiguous"
        elif not payments:
            state = "ledger_only"
        elif not ledger:
            state = "payment_only"
        else:
            # Python arithmetic preserves the exact difference even when it
            # is wider than either input's signed 64-bit storage.
            delta = payments[0]["amount_minor"] - ledger[0]["amount_minor"]
            state = "matched" if delta == 0 else "amount_mismatch"
        # Money is encoded as strings on the wire to preserve precision in JS.
        for entries in sides.values():
            for entry in entries:
                entry["amount_minor"] = str(entry["amount_minor"])
        yield {
            "currency": currency,
            "reference": reference,
            "status": state,
            "delta_minor": None if delta is None else str(delta),
            **sides,
        }


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import", help="atomically import one CSV")
    importer.add_argument("source", choices=SOURCES)
    importer.add_argument("file", type=Path)
    commands.add_parser("report", help="emit a deterministic NDJSON report")
    args = parser.parse_args(argv)
    try:
        with closing(connect(args.db, readonly=args.command == "report")) as db:
            if args.command == "import":
                with args.file.open("r", encoding="utf-8-sig", newline="") as stream:
                    print(json.dumps(import_csv(db, args.source, stream), sort_keys=True))
            else:
                for row in report(db):
                    print(json.dumps(row, sort_keys=True))
    except BrokenPipeError:
        return 1
    except (InputError, OSError, sqlite3.Error) as exc:
        print(f"reconcile: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
