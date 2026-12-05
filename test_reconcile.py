import csv
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("reconcile.py")
HEADER = "id,reference,currency,amount_minor,booked_on".split(",")


class ReconcileCLI(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.database = self.root / "a b#test.sqlite"

    def command(self, *args):
        return [sys.executable, str(SCRIPT), "--db", str(self.database), *map(str, args)]

    def run_cli(self, *args, expected=0):
        result = subprocess.run(self.command(*args), capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result

    def feed(self, name, *records):
        file = self.root / f"{name}.csv"
        with file.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(HEADER)
            writer.writerows(records)
        return file

    @staticmethod
    def record(entry_id, reference, units, currency="USD"):
        return entry_id, reference, currency, units, "2026-02-28"

    def test_demo_all_statuses_and_repeatable_output(self):
        for source, fixture in [("payment", "demo-payments.csv"), ("ledger", "demo-ledger.csv")]:
            self.run_cli("import", source, SCRIPT.with_name(fixture))
        first = self.run_cli("report").stdout
        self.assertEqual(first, self.run_cli("report").stdout)
        rows = [json.loads(line) for line in first.splitlines()]
        self.assertEqual([r["status"] for r in rows], [
            "matched", "amount_mismatch", "payment_only", "ambiguous", "ledger_only"
        ])
        self.assertEqual(rows[1]["delta_minor"], "50")
        self.assertIsNone(rows[3]["delta_minor"])
        self.assertEqual([e["id"] for e in rows[3]["payment"]], ["p-04", "p-05"])

    def test_replay_and_source_namespaced_identity(self):
        source = self.feed("source", self.record("shared", "a", 1), self.record("shared", "a", 1))
        self.assertEqual(json.loads(self.run_cli("import", "payment", source).stdout), {
            "inserted": 1, "replayed": 1, "source": "payment",
        })
        self.assertEqual(json.loads(self.run_cli("import", "payment", source).stdout)["replayed"], 2)
        self.assertEqual(json.loads(self.run_cli("import", "ledger", source).stdout)["inserted"], 1)
        self.assertEqual(json.loads(self.run_cli("report").stdout)["status"], "matched")

    def test_conflict_rolls_back_entire_file(self):
        first = self.feed("first", self.record("p1", "a", 123))
        self.run_cli("import", "payment", first)
        second = self.feed("second", self.record("p2", "b", 456), self.record("p1", "a", 124))
        error = self.run_cli("import", "payment", second, expected=2)
        self.assertIn("near line 3", error.stderr)
        self.assertIn("conflicting record", error.stderr)
        row = json.loads(self.run_cli("report").stdout)
        self.assertEqual(row["reference"], "a")
        self.assertEqual(row["payment"][0]["amount_minor"], "123")

    def test_bad_row_rolls_back_and_no_traceback(self):
        for invalid in [
            ("p2", "a", "USD", "99.9", "2026-01-01"),
            ("p2", "a", "USD", "9223372036854775808", "2026-01-01"),
            ("p2", "a", "USD", "5", "2026-02-29"),
            ("p2", "a", "usd", "5", "2026-01-01"),
            ("p2", " a", "USD", "5", "2026-01-01"),
            ("p2", "bad\x00", "USD", "5", "2026-01-01"),
            ("p2", "a", "USD"),
        ]:
            with self.subTest(invalid=invalid):
                csv_file = self.feed("bad", self.record("p1", "a", 17), invalid)
                result = self.run_cli("import", "payment", csv_file, expected=2)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.run_cli("report").stdout, "")

    def test_exact_delta_larger_than_sqlite_integer(self):
        self.run_cli("import", "payment", self.feed("a", self.record("p", "a", 2**63 - 1)))
        self.run_cli("import", "ledger", self.feed("b", self.record("l", "a", -(2**63))))
        self.assertEqual(json.loads(self.run_cli("report").stdout)["delta_minor"], str(2**64 - 1))

    def test_cross_currency_not_matched_and_single_side_collision(self):
        self.run_cli("import", "payment", self.feed(
            "a", self.record("p2", "a", 5), self.record("p1", "a", 5),
        ))
        self.run_cli("import", "ledger", self.feed("b", self.record("p1", "a", 5, "NGN")))
        rows = [json.loads(line) for line in self.run_cli("report").stdout.splitlines()]
        self.assertEqual([(r["currency"], r["status"]) for r in rows], [
            ("NGN", "ledger_only"), ("USD", "ambiguous"),
        ])

    def test_report_currency_and_reference_preserve_groups(self):
        ref = "refund ' %"
        self.run_cli("import", "payment", self.feed(
            "p", self.record("p1", ref, 90), self.record("p2", ref, 10, "EUR"),
            self.record("p3", "other", 5),
        ))
        self.run_cli("import", "ledger", self.feed(
            "l", self.record("l1", ref, 80), self.record("l2", ref, 10, "EUR"),
        ))
        all_rows = [json.loads(line) for line in self.run_cli("report").stdout.splitlines()]
        usd_rows = [json.loads(line) for line in self.run_cli("report", "--currency", "USD").stdout.splitlines()]
        self.assertEqual(usd_rows, [r for r in all_rows if r["currency"] == "USD"])
        one = json.loads(self.run_cli("report", "--currency", "USD", "--reference", ref).stdout)
        self.assertEqual(one, next(r for r in usd_rows if r["reference"] == ref))
        self.assertEqual(one["delta_minor"], "10")
        self.assertEqual(self.run_cli("report", "--currency", "USD", "--reference", "absent").stdout, "")

    def test_report_rejects_invalid_or_unscoped_reference(self):
        for options, hint in [
            (("--reference", "x"), "requires --currency"),
            (("--currency", "usd"), "three uppercase ASCII letters"),
            (("--currency", "USD", "--reference", " x"), "reference must be"),
        ]:
            with self.subTest(options=options):
                result = self.run_cli("report", *options, expected=2)
                self.assertIn(hint, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertFalse(self.database.exists())

    def test_two_concurrent_identical_imports(self):
        feed = self.feed("parallel", *(self.record(f"p{i}", "a", i) for i in range(150)))
        with subprocess.Popen(self.command("import", "payment", feed), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as p1:
            with subprocess.Popen(self.command("import", "payment", feed), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as p2:
                results = []
                for proc in (p1, p2):
                    output, err = proc.communicate(timeout=15)
                    self.assertEqual(proc.returncode, 0, err)
                    result = json.loads(output)
                    results.append((result["inserted"], result["replayed"]))
        self.assertEqual(sorted(results), [(0, 150), (150, 0)])
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM entries").fetchone(), (150,))

    def test_report_does_not_create_a_database(self):
        self.run_cli("report", expected=2)
        self.assertFalse(self.database.exists())

    def test_wrong_header_and_truncated_quotes(self):
        file = self.root / "broken.csv"
        file.write_text("bad header\n", encoding="utf-8")
        self.assertIn("expected header", self.run_cli("import", "payment", file, expected=2).stderr)
        file.write_text(",".join(HEADER) + '\np,ok,USD,1,2026-01-01\n"unclosed', encoding="utf-8")
        self.assertIn("unexpected end", self.run_cli("import", "payment", file, expected=2).stderr)
        self.assertEqual(self.run_cli("report").stdout, "")


if __name__ == "__main__":
    unittest.main()
