# Three-Way Sales Recon: design plan

Three-Way Sales Recon reconciles every sale across three daily CSV exports: the marketplace, the payment
processor and the tax vendor. It runs locally, makes no network calls and is fully
deterministic: the same input files always give the same results.

## Stack

Python 3.12, FastAPI + Jinja2 (server-rendered, plain HTML forms, no HTMX, no CDN),
SQLite via SQLAlchemy 2, pandas for CSV reading, openpyxl for XLSX, pytest. uv with a
committed `uv.lock`; every direct dependency pinned with `==`.

Packages beyond the ones named in the brief, and why:

| Package | Why |
|---|---|
| `uvicorn` | ASGI server: FastAPI cannot serve HTTP without one. |
| `python-multipart` | FastAPI needs it to parse HTML form posts and file uploads. |
| `pyyaml` | Reads `config/sources.yaml`. |
| `httpx` (dev only) | Required by FastAPI's `TestClient` for the web tests. |

Not added: `itsdangerous`/sessions (a signed cookie is ~30 lines of `hmac`), `python-dotenv`
(a 10-line `.env` reader), `passlib`/`bcrypt` (`hashlib.scrypt` as required).

## Folder layout

```
config/sources.yaml          per-source column mappings, formats, sign rules, natural keys
recon/
  config.py                  paths, .env loading, sources.yaml loading
  db.py                      SQLAlchemy engine/session, Money column type (Decimal stored as TEXT)
  models.py                  ORM tables
  money.py                   Decimal parsing/formatting helpers
  parsing.py                 CSV reading, field parsers, validation, card-number scrub
  importer.py                import one file, drop-folder run, idempotency, versioning, import log
  engine.py                  PURE reconciliation functions (no DB, no I/O)
  service.py                 loads records -> engine -> persists results and exceptions
  story.py                   merged timeline + plain-English transaction story (templates)
  reports.py                 dashboard / month-end aggregation, CSV + XLSX export
  auth.py                    scrypt password hashing, signed session cookie, CSRF
  cli.py                     `recon seed | import | reconcile | load-samples | serve`
  web/app.py, web/templates/, web/static/
scripts/generate_data.py     seeded synthetic data + answer key
samples/data/<source>/       generated daily files (committed, reproducible)
samples/answer_key.csv       expected status per order; answer_key_summary.csv = counts
samples/broken/              two deliberately broken demo files
inbox/<source>/  archive/  failed/     drop-folder workflow (contents git-ignored)
data/                        SQLite DB + stored copies of imported files (git-ignored)
tests/                       parser, importer, engine, web, end-to-end, idempotency
.github/workflows/tests.yml
```

## Canonical model

One `records` table, one row per source row (natural key unique per source):
`order_id` (normalized), `source`, `source_record_id` (natural key), `event_type`,
`event_date`, `amount` (signed Decimal, major units), `tax_amount`, `fee_amount`,
`currency`, `import_id`, `source_fields` (JSON of the original row), plus `version`.
When a later file carries the same natural key with different content, the old version is
copied to `record_history` and the record is updated (version + 1). Identical rows are
counted as "unchanged" and skipped.

Decimals are stored as TEXT through a custom SQLAlchemy type, so SQLite never turns money
into floats. Sums are done in Python with `Decimal`.

Sign conventions are config-driven (`sign` per event: `positive`, `negative`, `as_is`):
marketplace refunds/cancels are forced negative whether written `-$45.00` or `(45.00)`;
processor refunds and chargebacks are negative, reversals positive, adjustments as-is;
tax returns negative, adjustments as-is.

## Import pipeline

1. Detect source from file name (regex per source in `sources.yaml`), overridable.
2. SHA-256 of the bytes. Already imported -> log "duplicate file, nothing done", stop.
3. Read as UTF-8 with BOM stripping, every cell as string, skip blank lines.
4. Card-number scrub: any column with a value of 13-19 digits passing Luhn is dropped
   before anything else and logged; a `card_last4` column is kept and masked to 4 digits.
   The stored copy of the file is rewritten without that column.
5. Required columns check: fail the whole file, listing missing and found columns.
6. Trailing totals row detection (last non-empty row whose first cell starts with "total").
7. Row-by-row typing (amounts, cents vs dollars, three date formats, UTC timestamps to the
   local date in the configured time zone). Bad rows are reported with the file row number
   and reason (first 50 shown, plus a count of the rest); good rows load.
8. Upsert by natural key with history. Import log entry with counts, duration, user.
9. Re-run reconciliation for the affected orders only (plus any orders whose
   amount-and-date match changed).

Drop folder: `uv run recon import` processes `inbox/{marketplace,processor,tax}` in file
date order; success -> `archive/`, failure -> `failed/` plus `<file>.error.txt`.

## Reconciliation engine (`recon/engine.py`, pure)

Order IDs normalized: trim, uppercase, strip `ORD-` prefix and `-R1`/`-A2` suffixes.

Per order: marketplace net (sum of Totals) and net sales tax; processor net (signed sum)
and fees; tax vendor net tax. Then:

- payments: |marketplace net - processor net| <= tolerance
- tax: |marketplace tax - tax vendor net tax| <= tolerance
- event checks: each marketplace refund/cancel/shipping change is matched (greedy, in date
  order, each counterpart used once) to a processor row of the same amount within the
  window and to a tax return/adjustment with the same tax within the window.
- duplicate charge: two or more charges of the same amount on one order.
- secondary match for processor rows with no usable `merchant_ref`: same amount as a
  marketplace sale, same currency, within 2 days, among orders with no processor records,
  only when exactly one candidate. Always routed to review.
- timing: all three agree but the matching legs fall in different calendar months.

One status per order, by priority (first hit wins):
missing in marketplace > missing in processor > missing in tax vendor > chargeback >
possible duplicate charge > matched by amount and date > refund not reflected > shipping
change not reflected > payments mismatch > tax mismatch > reconciled, timing difference >
reconciled. Differences within tolerance but not zero produce an informational
"rounding within tolerance" item that Finance can bulk-accept; the order still counts as
reconciled.

## Exceptions and audit

One exception per (order, type). Re-running reconciliation updates the explanation and
difference but never overrides a human status; if the problem disappears, the exception
is auto-resolved by user `system`. Every change to status, note or assignee (human or
system) writes an `audit_log` row with user and timestamp. Resolving or accepting needs a note.

## Synthetic data (`scripts/generate_data.py`, seed 20261031)

October 2026, ~600 online-auction orders on a fictional marketplace (lot titles and estimates modelled on public auction listings), daily files
2026-10-01 .. 2026-11-03. Planted cases and exact counts are written to
`samples/answer_key_summary.csv`; `samples/answer_key.csv` lists every order (and orphan)
with its expected status and detail.

## Users

Email + password; roles `finance` (everything) and `support` (dashboard + lookup,
read-only). scrypt hashes with per-user salt. Signed session cookie, CSRF token on every form.

## Build order (one commit each)

1. skeleton, config, models  2. generator + answer key  3. parsers + import + tests
4. engine + tests  5. end-to-end test  6. UI pages  7. README
