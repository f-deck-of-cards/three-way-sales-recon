"""Read a daily export into canonical rows. Config-driven by config/sources.yaml.

Handles: UTF-8 BOM, blank lines, quoted fields with commas and quotes, currency symbols,
thousands separators, minus signs or parentheses for negatives, cents vs dollars, three date
formats, UTC timestamps to local dates, a trailing totals row, and card-number columns.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pandas as pd

from recon.engine import normalize_order_id
from recon.money import MoneyError, parse_cents, parse_dollars

MAX_REPORTED_ERRORS = 50
_TOTALS = re.compile(r"^(grand\s+)?totals?:?$", re.IGNORECASE)


class FileRejected(Exception):
    """The whole file is unusable (wrong layout, unreadable)."""


@dataclass
class RowError:
    row: int  # line number in the file; the header is line 1
    reason: str

    def as_dict(self) -> dict:
        return {"row": self.row, "reason": self.reason}


@dataclass
class CanonicalRow:
    row: int
    order_id: str
    raw_ref: str
    source: str
    source_record_id: str
    event_type: str
    raw_event: str
    event_date: date
    amount: Decimal
    tax_amount: Decimal
    fee_amount: Decimal
    currency: str
    marketplace: str | None
    buyer_id: str | None
    seller_id: str | None
    source_fields: dict

    def content_hash(self) -> str:
        payload = {
            "order_id": self.order_id, "event_type": self.event_type, "event_date": self.event_date.isoformat(),
            "amount": str(self.amount), "tax": str(self.tax_amount), "fee": str(self.fee_amount),
            "currency": self.currency, "fields": self.source_fields,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


@dataclass
class ParseResult:
    source: str
    rows: list[CanonicalRow] = field(default_factory=list)
    errors: list[RowError] = field(default_factory=list)
    rows_read: int = 0
    notes: list[str] = field(default_factory=list)
    columns_found: list[str] = field(default_factory=list)
    dropped_columns: list[str] = field(default_factory=list)
    cleaned_csv: bytes | None = None  # set when columns were dropped, so the stored copy has no card data

    @property
    def rejected(self) -> int:
        return len(self.errors)


# ---------------------------------------------------------------- source detection

def detect_source(file_name: str, sources_cfg: dict) -> tuple[str, date | None] | None:
    for name, cfg in sources_cfg["sources"].items():
        m = re.match(cfg["file_pattern"], file_name)
        if m:
            try:
                return name, datetime.strptime(m.group(1), cfg["file_date_format"]).date()
            except (IndexError, ValueError):
                return name, None
    return None


# ---------------------------------------------------------------- card numbers

def luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def looks_like_card_number(value: str) -> bool:
    digits = re.sub(r"[\s-]", "", value or "")
    return bool(re.fullmatch(r"\d{13,19}", digits)) and luhn_ok(digits)


# ---------------------------------------------------------------- field parsers

def human_format(fmt: str) -> str:
    return fmt.replace("%d", "DD").replace("%m", "MM").replace("%Y", "YYYY")


def parse_date(text: str, fmt: str) -> date:
    return datetime.strptime(text.strip(), fmt).date()


def parse_timestamp_local(text: str, tz: ZoneInfo) -> tuple[datetime, date]:
    """ISO 8601 timestamp (UTC if no offset given) -> (aware UTC datetime, local date)."""
    dt = datetime.fromisoformat(text.strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc), dt.astimezone(tz).date()


def apply_sign(value: Decimal, mode: str) -> Decimal:
    if mode == "positive":
        return abs(value)
    if mode == "negative":
        return -abs(value)
    return value


# ---------------------------------------------------------------- reading

def decode(data: bytes) -> tuple[str, str | None]:
    try:
        return data.decode("utf-8-sig"), None
    except UnicodeDecodeError:
        return data.decode("cp1252"), "File was not UTF-8; read it as Windows-1252."


def read_table(data: bytes) -> tuple[pd.DataFrame, list[str]]:
    """Read the CSV with every cell as a string. Index i is file line i + 2."""
    text, note = decode(data)
    notes = [note] if note else []
    if data.startswith(b"\xef\xbb\xbf"):
        notes.append("File starts with a UTF-8 byte order mark (BOM); it was ignored.")
    if not text.strip():
        raise FileRejected("The file is empty.")
    try:
        df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False, skip_blank_lines=False,
                         skipinitialspace=False)
    except pd.errors.ParserError as exc:
        raise FileRejected(f"Could not read the file as CSV: {exc}") from exc
    df = df.fillna("")
    df.columns = [str(c).strip().lstrip("﻿") for c in df.columns]
    return df, notes


def parse_file(data: bytes, source: str, sources_cfg: dict) -> ParseResult:
    cfg = sources_cfg["sources"][source]
    tz = ZoneInfo(sources_cfg.get("timezone", "UTC"))
    df, notes = read_table(data)
    result = ParseResult(source=source, notes=notes, columns_found=list(df.columns))

    # 1. Card numbers: drop any column that holds a value shaped like a full card number.
    last4_header = cfg["columns"].get(cfg.get("last4_field", ""), None)
    for col in list(df.columns):
        if any(looks_like_card_number(v) for v in df[col]):
            df = df.drop(columns=[col])
            result.dropped_columns.append(col)
            result.notes.append(
                f"Dropped column '{col}': it contains values that look like full card numbers "
                "(13-19 digits passing the Luhn check). Card numbers are never stored."
            )
    if last4_header and last4_header in df.columns:
        df[last4_header] = [re.sub(r"\D", "", v)[-4:] for v in df[last4_header]]
    if result.dropped_columns:
        result.cleaned_csv = df.to_csv(index=False).encode("utf-8")

    # 2. Required columns.
    columns = cfg["columns"]
    missing = [columns[f] for f in cfg["required"] if columns[f] not in df.columns]
    if missing:
        raise FileRejected(
            f"Missing required column{'s' if len(missing) > 1 else ''}: {', '.join(missing)}. "
            f"Columns found: {', '.join(result.columns_found) or '(none)'}."
        )

    # 3. Blank rows and a trailing totals row.
    nonblank = [i for i in range(len(df)) if any(str(v).strip() for v in df.iloc[i])]
    blank_count = len(df) - len(nonblank)
    if blank_count:
        result.notes.append(f"Skipped {blank_count} blank line{'s' if blank_count > 1 else ''}.")
    if nonblank:
        last = df.iloc[nonblank[-1]]
        first_cell = next((str(v).strip() for v in last if str(v).strip()), "")
        if _TOTALS.match(first_cell):
            result.notes.append(f"Skipped trailing totals row (line {nonblank[-1] + 2}).")
            nonblank = nonblank[:-1]
    result.rows_read = len(nonblank)

    # 4. Row by row.
    for i in nonblank:
        raw = {c: str(df.iloc[i][c]) for c in df.columns}
        line = i + 2
        try:
            result.rows.append(_canonical(raw, line, source, cfg, tz))
        except ValueError as exc:
            result.errors.append(RowError(line, str(exc)))
    return result


def _get(raw: dict, cfg: dict, fname: str) -> str:
    header = cfg["columns"].get(fname)
    return raw.get(header, "").strip() if header else ""


def _canonical(raw: dict, line: int, source: str, cfg: dict, tz: ZoneInfo) -> CanonicalRow:
    cols = cfg["columns"]
    problems: list[str] = []
    typed: dict = {}

    raw_event = _get(raw, cfg, cfg["event_field"])
    event_type = cfg["event_map"].get(raw_event)
    if event_type is None:
        problems.append(f"unknown {cols[cfg['event_field']]} '{raw_event}' "
                        f"(expected one of {', '.join(cfg['event_map'])})")

    to_money = parse_cents if cfg["amount_unit"] == "cents" else parse_dollars
    for fname in cfg.get("amount_fields", []):
        if fname not in cols or cols[fname] not in raw:
            continue
        text = _get(raw, cfg, fname)
        if not text and fname not in cfg["required"]:
            typed[fname] = None
            continue
        try:
            typed[fname] = to_money(text)
        except MoneyError as exc:
            problems.append(f"{cols[fname]}: {exc}")

    for fname in cfg.get("date_fields", []):
        if cols.get(fname) not in raw:
            continue
        text = _get(raw, cfg, fname)
        if not text and fname in cfg.get("optional_date_fields", []):
            typed[fname] = None
            continue
        try:
            typed[fname] = parse_date(text, cfg["date_format"])
        except ValueError:
            problems.append(f"bad {cols[fname]} '{text}' (expected {human_format(cfg['date_format'])})")

    for fname in cfg.get("timestamp_columns", []):
        text = _get(raw, cfg, fname)
        try:
            ts, local_day = parse_timestamp_local(text, tz)
            typed[fname] = local_day
            typed[fname + "_utc"] = ts
        except ValueError:
            problems.append(f"bad {cols[fname]} '{text}' (expected an ISO 8601 timestamp like 2026-10-03T14:22:05Z)")

    currency = _get(raw, cfg, "currency").upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        problems.append(f"bad {cols['currency']} '{currency}' (expected a 3-letter code)")

    raw_ref = _get(raw, cfg, "order_id")
    if not raw_ref and source != "processor":
        problems.append(f"blank {cols['order_id']}")
    if source == "processor" and not _get(raw, cfg, "txn_id"):
        problems.append(f"blank {cols['txn_id']}")

    if problems:
        raise ValueError("; ".join(problems))

    sign = cfg["sign"][raw_event]
    amount = apply_sign(typed[cfg["amount_field"]], sign)
    tax = apply_sign(typed.get(cfg.get("tax_field", ""), None) or Decimal("0.00"), sign)
    fee = typed.get(cfg.get("fee_field", ""), None) or Decimal("0.00")
    event_date = typed[cfg.get("event_date_field", "event_date")]

    if source == "processor" and not normalize_order_id(raw_ref):
        order_id = f"UNREF-{_get(raw, cfg, 'txn_id').upper()}"
    else:
        order_id = normalize_order_id(raw_ref)
        if not order_id:
            raise ValueError(f"{cols['order_id']} '{raw_ref}' is empty after normalizing")

    key_parts = []
    for fname in cfg["natural_key"]:
        if fname == "order_id":
            key_parts.append(raw_ref.strip().upper())
        elif fname in typed and isinstance(typed[fname], (Decimal, date)):
            value = typed[fname]
            key_parts.append(value.isoformat() if isinstance(value, date) else str(value))
        else:
            key_parts.append(_get(raw, cfg, fname))
    fields = dict(raw)
    for fname in cfg.get("timestamp_columns", []):
        fields["_local_date"] = event_date.isoformat()

    return CanonicalRow(
        row=line, order_id=order_id, raw_ref=raw_ref, source=source, source_record_id="|".join(key_parts),
        event_type=event_type, raw_event=raw_event, event_date=event_date, amount=amount, tax_amount=tax,
        fee_amount=fee, currency=currency, marketplace=_get(raw, cfg, "marketplace") or None,
        buyer_id=_get(raw, cfg, "buyer_id") or None, seller_id=_get(raw, cfg, "seller_id") or None,
        source_fields=fields,
    )
