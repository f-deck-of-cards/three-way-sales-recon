"""Dashboard and month-end aggregations, CSV and XLSX export."""

from __future__ import annotations

import csv
import io
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from recon.app_settings import load_settings
from recon.config import SOURCES
from recon.engine import INFO_TYPES, RECONCILED_STATUSES, STATUS_LABELS
from recon.models import ImportLog, OrderResult, ReconException, Record
from recon.money import ZERO, q

OPEN = ("open", "investigating")


def months(session: Session) -> list[str]:
    found = set(session.scalars(select(OrderResult.month).distinct()))
    return sorted(found, reverse=True)


def default_month(session: Session) -> str | None:
    """The latest month with a meaningful number of orders (not a spill-over month)."""
    rows = session.execute(select(OrderResult.month, func.count()).group_by(OrderResult.month)).all()
    if not rows:
        return None
    biggest = max(n for _, n in rows)
    return max(m for m, n in rows if n >= biggest * 0.2)


def month_bounds(month: str) -> tuple[date, date]:
    y, m = map(int, month.split("-"))
    start = date(y, m, 1)
    end = date(y + (m == 12), m % 12 + 1, 1)
    return start, end


def business_days_between(a: date, b: date) -> int:
    """Weekdays strictly after a, up to and including b."""
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n


@dataclass
class SourceTotals:
    currency: str
    mkt: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))
    proc: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))
    tax: dict = field(default_factory=lambda: defaultdict(lambda: ZERO))

    @property
    def payment_variance(self) -> Decimal:
        return self.mkt["net"] - self.proc["net"]

    @property
    def tax_variance(self) -> Decimal:
        return self.mkt["tax"] - self.tax["net"]


MKT_BUCKETS = {"sale": "sales", "refund": "refunds", "cancel": "refunds", "shipping_change": "shipping"}
PROC_BUCKETS = {"charge": "charges", "refund": "refunds", "chargeback": "chargebacks",
                "chargeback_reversal": "chargebacks", "processor_adjustment": "adjustments"}
TAX_BUCKETS = {"tax_invoice": "invoices", "tax_return": "returns", "tax_adjustment": "adjustments"}


def source_totals(session: Session, month: str) -> list[SourceTotals]:
    """What each system booked in the month (by event date), per currency."""
    start, end = month_bounds(month)
    out: dict[str, SourceTotals] = {}
    for rec in session.scalars(select(Record).where(Record.event_date >= start, Record.event_date < end)):
        t = out.setdefault(rec.currency, SourceTotals(rec.currency))
        if rec.source == "marketplace":
            t.mkt[MKT_BUCKETS[rec.event_type]] += rec.amount
            t.mkt["net"] += rec.amount
            t.mkt["tax"] += rec.tax_amount
        elif rec.source == "processor":
            t.proc[PROC_BUCKETS[rec.event_type]] += rec.amount
            t.proc["net"] += rec.amount
            t.proc["fees"] += rec.fee_amount
        else:
            t.tax[TAX_BUCKETS[rec.event_type]] += rec.tax_amount
            t.tax["net"] += rec.tax_amount
    return sorted(out.values(), key=lambda t: (t.currency != "USD", t.currency))


@dataclass
class Dashboard:
    month: str
    orders: int
    reconciled: int
    pct_reconciled: float
    unreconciled_amount: dict  # currency -> Decimal
    open_by_type: list  # (type, label, count)
    oldest_open: ReconException | None
    oldest_age: int | None
    totals: list[SourceTotals]
    last_imports: list  # (source, datetime|None, business days, warning)
    status_counts: list  # (status, label, count)
    hours_saved: Decimal
    baseline_hours: Decimal


def dashboard(session: Session, month: str, today: date | None = None) -> Dashboard:
    today = today or date.today()
    settings = load_settings(session)
    results = list(session.scalars(select(OrderResult).where(OrderResult.month == month)))
    reconciled = sum(1 for r in results if r.status in RECONCILED_STATUSES)
    pct = reconciled / len(results) if results else 0.0
    unrec: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for r in results:
        if r.status not in RECONCILED_STATUSES:
            unrec[r.currency] += abs(r.payment_diff) + abs(r.tax_diff)
    open_ex = list(session.scalars(select(ReconException).where(ReconException.month == month,
                                                                ReconException.status.in_(OPEN))))
    by_type = Counter(e.type for e in open_ex)
    open_by_type = [(t, STATUS_LABELS[t], by_type[t]) for t in sorted(by_type, key=lambda t: (-by_type[t], t))]
    real = [e for e in open_ex if e.type not in INFO_TYPES]
    oldest = min(real, key=lambda e: (e.since_date, e.id)) if real else None
    status_counts = Counter(r.status for r in results)
    return Dashboard(
        month=month, orders=len(results), reconciled=reconciled, pct_reconciled=pct,
        unreconciled_amount=dict(sorted(unrec.items())), open_by_type=open_by_type, oldest_open=oldest,
        oldest_age=(today - oldest.since_date).days if oldest else None, totals=source_totals(session, month),
        last_imports=last_imports(session, today),
        status_counts=[(s, STATUS_LABELS[s], status_counts[s]) for s in sorted(status_counts, key=lambda s: -status_counts[s])],
        hours_saved=q(settings.baseline_hours * Decimal(reconciled) / Decimal(len(results))) if results else ZERO,
        baseline_hours=settings.baseline_hours,
    )


def last_imports(session: Session, today: date) -> list:
    out = []
    for s in SOURCES:
        last = session.scalars(select(ImportLog.started_at).where(ImportLog.source == s, ImportLog.status == "loaded")
                               .order_by(ImportLog.started_at.desc())).first()
        if last is None:
            out.append((s, None, None, True))
            continue
        local_day = _utc_to_local(last).date()
        gap = business_days_between(local_day, today)
        out.append((s, last, gap, gap > 1))
    return out


def _utc_to_local(dt: datetime) -> datetime:
    from datetime import UTC

    return dt.replace(tzinfo=UTC).astimezone()


# ---------------------------------------------------------------- month-end close + export

def close_rows(session: Session, month: str):
    results = list(session.scalars(select(OrderResult).where(OrderResult.month == month).order_by(OrderResult.order_id)))
    exceptions = list(session.scalars(select(ReconException).where(ReconException.month == month)
                                      .order_by(ReconException.type, ReconException.order_id)))
    return results, exceptions


SUMMARY_HEADER = ["currency", "marketplace_sales", "marketplace_refunds", "marketplace_shipping_changes",
                  "marketplace_net", "marketplace_sales_tax", "processor_charges", "processor_refunds",
                  "processor_chargebacks", "processor_adjustments", "processor_net", "processor_fees",
                  "tax_invoices", "tax_returns", "tax_adjustments", "tax_vendor_net_tax",
                  "variance_marketplace_vs_processor", "variance_marketplace_vs_tax_vendor"]
ORDER_HEADER = ["order_id", "month", "status", "detail", "marketplace", "currency", "marketplace_net", "processor_net",
                "payment_difference", "marketplace_tax", "tax_vendor_tax", "tax_difference", "processor_fees",
                "explanation"]
EXC_HEADER = ["exception_id", "order_id", "type", "reason_code", "status", "assignee", "difference", "currency",
              "since", "age_days", "explanation", "note"]


def summary_table(totals: list[SourceTotals]) -> list[list]:
    rows = []
    for t in totals:
        rows.append([t.currency, t.mkt["sales"], t.mkt["refunds"], t.mkt["shipping"], t.mkt["net"], t.mkt["tax"],
                     t.proc["charges"], t.proc["refunds"], t.proc["chargebacks"], t.proc["adjustments"], t.proc["net"],
                     t.proc["fees"], t.tax["invoices"], t.tax["returns"], t.tax["adjustments"], t.tax["net"],
                     t.payment_variance, t.tax_variance])
    return rows


def order_table(results) -> list[list]:
    return [[r.order_id, r.month, STATUS_LABELS[r.status], r.detail, r.marketplace or "", r.currency, r.mkt_net,
             r.proc_net, r.payment_diff, r.mkt_tax, r.tax_net, r.tax_diff, r.proc_fees, r.explanation] for r in results]


def exception_table(exceptions, today: date) -> list[list]:
    return [[e.id, e.order_id, STATUS_LABELS[e.type], e.reason_code, e.status, e.assignee or "", e.difference,
             e.currency, e.since_date.isoformat(), (today - e.since_date).days, e.explanation, e.note]
            for e in exceptions]


def export_csv(session: Session, month: str, part: str, today: date | None = None) -> str:
    today = today or date.today()
    results, exceptions = close_rows(session, month)
    if part == "summary":
        header, rows = SUMMARY_HEADER, summary_table(source_totals(session, month))
    elif part == "exceptions":
        header, rows = EXC_HEADER, exception_table(exceptions, today)
    else:
        header, rows = ORDER_HEADER, order_table(results)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for row in rows:
        w.writerow([str(v) if isinstance(v, Decimal) else v for v in row])
    return buf.getvalue()


def export_xlsx(session: Session, month: str, today: date | None = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    today = today or date.today()
    results, exceptions = close_rows(session, month)
    wb = Workbook()
    sheets = [("Summary", SUMMARY_HEADER, summary_table(source_totals(session, month))),
              ("Orders", ORDER_HEADER, order_table(results)),
              ("Exceptions", EXC_HEADER, exception_table(exceptions, today))]
    for i, (title, header, rows) in enumerate(sheets):
        ws = wb.active if i == 0 else wb.create_sheet()
        ws.title = title
        ws.append(header)
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="2557D6")
        for row in rows:
            ws.append(row)  # Decimals are written as exact numbers, never via float formatting
        for col in ws.iter_cols(min_row=2):
            for c in col:
                if isinstance(c.value, Decimal):
                    c.number_format = "#,##0.00"
        for col in ws.columns:
            width = max(len(str(c.value or "")) for c in col[:200])
            ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 60)
        ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
