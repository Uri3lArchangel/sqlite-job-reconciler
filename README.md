# SQLite Ledger Reconciler

A dependency-free command-line tool that reconciles two append-only payment and accounting CSV exports. It flags duplicates rather than guessing which records belong together, preserves exact amounts, and gives operators a rerunnable report.

## Try it

Requires Python 3.10+ and the bundled SQLite module. The example files contain synthetic data.

```sh
python3 reconcile.py --db demo.sqlite import payment demo-payments.csv
python3 reconcile.py --db demo.sqlite import ledger demo-ledger.csv
python3 reconcile.py --db demo.sqlite report
python3 -m unittest -v
```

The five sample references produce `matched`, `amount_mismatch`, `payment_only`, `ambiguous`, and `ledger_only`, in that order. Run either import twice to see replay counts instead of duplicate rows.

To inspect one currency or one exact currency/reference group without scanning
unrelated currencies:

```sh
python3 reconcile.py --db demo.sqlite report --currency USD
python3 reconcile.py --db demo.sqlite report --currency USD --reference invoice-42
```

A reference requires its currency because matching is currency-scoped. The
filters apply to both sources before grouping, preserve NDJSON ordering and
precision, and print nothing if no groups match. The default report is unchanged.

## Data contract and decisions

- CSV columns: `id,reference,currency,amount_minor,booked_on`. IDs must be stable within a source. A shared reference identifies a reconciliation group **within a currency**, not an individual entry. Booking dates are evidence, not matching criteria.
- A file imports in one `BEGIN IMMEDIATE` transaction. The primary key is `(source,id)`; identical repeats are counted, conflicting repeats or malformed rows roll back the file. Writers serialize. The reader opens read-only and streams a single ordered query, so one report does not mix database snapshots.
- One row on each side matches only with equal amounts; otherwise the report gives payment minus ledger. Multiple rows on **either** side are ambiguous, even when totals or individual amounts happen to agree.
- Inputs are signed 64-bit integers in the currency's minor unit, with no floating-point conversion. Deltas use arbitrary-precision Python integers and output as strings, as do amounts, so downstream JavaScript does not round large values.
- Report output is newline-delimited JSON ordered by currency/reference and entry ID. The index supports the scan; Python holds one group at a time. The CLI reports input/database errors on stderr and exits nonzero. Report consumers should also check the exit status before accepting output.

This is a local portfolio lab, not a payment integration or a general accounting system. There is no fuzzy matching, split-payment allocation, currency conversion, record deletion, or replacement of old exports. Keep separate databases for unrelated accounts and use a fresh database for a revised snapshot. Platform-specific file locking, remote filesystems and live payment workflows are outside the tests.
