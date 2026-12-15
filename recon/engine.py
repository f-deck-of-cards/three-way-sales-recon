"""Reconciliation engine. Pure functions: no database, no I/O, no clock.

Input: the canonical events of one order from all three sources. Output: one status, a list
of findings (each with a reason code, plain-English explanation, difference and start date),
and the event pairings that the transaction story is built from.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from recon.money import ZERO, fmt

_PREFIX = re.compile(r"^ORD[-_#\s]*", re.IGNORECASE)
_SUFFIX = re.compile(r"-[A-Z]\d+$")

MARKETPLACE, PROCESSOR, TAX = "marketplace", "processor", "tax"
SYSTEM_NAMES = {MARKETPLACE: "marketplace", PROCESSOR: "processor", TAX: "tax vendor"}
DETAIL_NAMES = {PROCESSOR: "processor", TAX: "tax_vendor"}

# Statuses, in priority order: the first one that applies is the order's status.
STATUS_PRIORITY = [
    "missing_in_marketplace",
    "missing_in_processor",
    "missing_in_tax_vendor",
    "chargeback",
    "possible_duplicate_charge",
    "matched_by_amount_date",
    "refund_not_reflected",
    "shipping_change_not_reflected",
    "amount_mismatch_payments",
    "amount_mismatch_tax",
    "reconciled_timing_difference",
    "reconciled",
]
STATUS_LABELS = {
    "reconciled": "Reconciled",
    "reconciled_timing_difference": "Reconciled, timing difference",
    "amount_mismatch_payments": "Amount mismatch: payments",
    "amount_mismatch_tax": "Amount mismatch: tax",
    "missing_in_processor": "Missing in processor",
    "missing_in_tax_vendor": "Missing in tax vendor",
    "missing_in_marketplace": "Missing in marketplace (orphan)",
    "refund_not_reflected": "Refund not reflected",
    "shipping_change_not_reflected": "Shipping change not reflected",
    "possible_duplicate_charge": "Possible duplicate charge",
    "chargeback": "Chargeback",
    "matched_by_amount_date": "Matched by amount and date: needs review",
    "rounding_within_tolerance": "Rounding within tolerance",
}
RECONCILED_STATUSES = {"reconciled", "reconciled_timing_difference"}
INFO_TYPES = {"rounding_within_tolerance"}

ADJUSTMENT_EVENTS = {"refund", "cancel", "shipping_change"}
PROCESSOR_ADJUSTABLE = {"refund", "processor_adjustment", "charge"}
TAX_ADJUSTABLE = {"tax_return", "tax_adjustment", "tax_invoice"}


def normalize_order_id(raw: str | None) -> str:
    """Trim, uppercase, strip 'ORD-' prefixes and '-R1' style suffixes."""
    s = (raw or "").strip().upper()
    s = _PREFIX.sub("", s)
    s = _SUFFIX.sub("", s)
    return s.strip()


@dataclass(frozen=True)
class EngineSettings:
    tolerance: Decimal = Decimal("0.01")
    refund_window_days: int = 5
    amount_match_window_days: int = 2


@dataclass(frozen=True)
class Event:
    source: str
    record_id: str
    event_type: str
    event_date: date
    amount: Decimal
    tax_amount: Decimal = ZERO
    fee_amount: Decimal = ZERO
    currency: str = "USD"
    raw_event: str = ""
    matched_by: str = "reference"  # reference | amount_and_date


@dataclass
class Finding:
    type: str
    reason_code: str
    explanation: str
    difference: Decimal
    since: date
    detail: str = ""
    pending: bool = False  # the other system has not been imported far enough to be sure yet

    def as_dict(self) -> dict:
        return {"type": self.type, "reason_code": self.reason_code, "explanation": self.explanation,
                "difference": str(self.difference), "since": self.since.isoformat(), "detail": self.detail,
                "pending": self.pending}


@dataclass
class Pair:
    """A marketplace event and the processor / tax records matched to it."""

    mkt: Event
    proc: Event | None
    tax: Event | None


@dataclass
class OrderResult:
    order_id: str
    status: str
    detail: str
    findings: list[Finding]
    currency: str
    first_date: date
    month: str
    mkt_net: Decimal
    mkt_tax: Decimal
    proc_net: Decimal
    proc_fees: Decimal
    tax_net: Decimal
    payment_diff: Decimal
    tax_diff: Decimal
    pairs: list[Pair] = field(default_factory=list)
    unpaired: list[Event] = field(default_factory=list)
    rounding: Finding | None = None

    @property
    def primary(self) -> Finding | None:
        return next((f for f in self.findings if f.type == self.status), None)

    @property
    def pending(self) -> bool:
        """True while the status depends on data that has not been imported yet."""
        return bool(self.primary and self.primary.pending)

    @property
    def is_reconciled(self) -> bool:
        return self.status in RECONCILED_STATUSES


# ---------------------------------------------------------------- helpers

def md(d: date) -> str:
    return d.strftime("%m/%d")


def month_name(d: date) -> str:
    return d.strftime("%B")


def _within(a: Decimal, b: Decimal, tol: Decimal) -> bool:
    return abs(a - b) <= tol


def _best(candidates: list[Event], used: set[str], target_day: date, window: int, key) -> Event | None:
    """Nearest-date unused candidate that satisfies key(), within the window."""
    best = None
    for c in candidates:
        if c.record_id in used or not key(c):
            continue
        gap = abs((c.event_date - target_day).days)
        if gap > window:
            continue
        if best is None or (gap, c.event_date, c.record_id) < (abs((best.event_date - target_day).days),
                                                               best.event_date, best.record_id):
            best = c
    return best


def _describe_mkt_event(e: Event, cur: str) -> str:
    if e.event_type == "shipping_change":
        delta = e.amount - e.tax_amount
        verb = "lowered" if delta < 0 else "raised"
        return f"shipping change on {md(e.event_date)} ({verb} by {fmt(abs(delta), cur)}, {fmt(e.amount, cur, True)} including tax)"
    if e.event_type == "cancel":
        return f"{fmt(abs(e.amount), cur)} cancellation on {md(e.event_date)}"
    kind = "partial refund" if e.raw_event.upper() == "PARTIAL_REFUND" else "refund"
    return f"{fmt(abs(e.amount), cur)} {kind} on {md(e.event_date)}"


# ---------------------------------------------------------------- secondary match

@dataclass(frozen=True)
class UnrefCharge:
    record_id: str
    pseudo_order_id: str
    event_type: str
    amount: Decimal
    currency: str
    event_date: date


@dataclass(frozen=True)
class SaleCandidate:
    order_id: str
    amount: Decimal
    currency: str
    sale_date: date


@dataclass(frozen=True)
class MatchOutcome:
    record_id: str
    order_id: str | None
    candidates: tuple[str, ...]
    waiting: bool = False  # the match window is not yet covered by marketplace data


def secondary_match(unref: list[UnrefCharge], candidates: list[SaleCandidate], window_days: int,
                    marketplace_through: date | None = None) -> dict[str, MatchOutcome]:
    """Match processor charges with no usable merchant_ref to a marketplace sale.

    Same amount, same currency, within `window_days`, and only when exactly one candidate
    order qualifies (and no other unreferenced charge claims the same order).
    `candidates` should be orders that have a marketplace sale and no processor records.
    If `marketplace_through` is given, a charge is only matched once the marketplace exports
    cover its whole window, so a second candidate cannot still turn up.
    """
    proposals: dict[str, tuple[str, ...]] = {}
    waiting: set[str] = set()
    for u in sorted(unref, key=lambda x: x.record_id):
        if marketplace_through is not None and marketplace_through < u.event_date + timedelta(days=window_days):
            waiting.add(u.record_id)
        if u.event_type != "charge":
            proposals[u.record_id] = ()
            continue
        found = tuple(sorted(
            c.order_id for c in candidates
            if c.currency == u.currency and c.amount == u.amount and abs((c.sale_date - u.event_date).days) <= window_days
        ))
        proposals[u.record_id] = found
    claims: dict[str, int] = {}
    for rid, found in proposals.items():
        if len(found) == 1 and rid not in waiting:
            claims[found[0]] = claims.get(found[0], 0) + 1
    out = {}
    for rid, found in proposals.items():
        ok = rid not in waiting and len(found) == 1 and claims[found[0]] == 1
        out[rid] = MatchOutcome(rid, found[0] if ok else None, found, rid in waiting)
    return out


# ---------------------------------------------------------------- main entry point

def reconcile_order(order_id: str, events: list[Event], settings: EngineSettings = EngineSettings(),
                    notes: list[str] | None = None, coverage: dict[str, date] | None = None,
                    awaiting_match: bool = False) -> OrderResult:
    """Reconcile one order.

    `coverage` maps each source to the last date its exports have been imported through. A
    record that is missing from a source whose exports have not yet reached the date it is due
    (event date + 1 day for sales, + the refund window for refunds and shipping changes) is
    marked pending instead of being reported as an exception. Without `coverage`, nothing is pending.
    `awaiting_match` means a processor charge with no merchant_ref may still be matched to this
    order by amount and date once its window is covered, so "missing in processor" is pending too.
    """
    tol = settings.tolerance
    window = settings.refund_window_days
    events = sorted(events, key=lambda e: (e.event_date, e.source, e.record_id))
    mkt = [e for e in events if e.source == MARKETPLACE]
    proc = [e for e in events if e.source == PROCESSOR]
    tax = [e for e in events if e.source == TAX]
    cur = (mkt or proc or tax)[0].currency if events else "USD"
    first_date = events[0].event_date if events else date.min

    mkt_net = sum((e.amount for e in mkt), ZERO)
    mkt_tax = sum((e.tax_amount for e in mkt), ZERO)
    proc_net = sum((e.amount for e in proc), ZERO)
    proc_fees = sum((e.fee_amount for e in proc), ZERO)
    tax_net = sum((e.tax_amount for e in tax), ZERO)
    payment_diff = mkt_net - proc_net
    tax_diff = mkt_tax - tax_net

    sales = [e for e in mkt if e.event_type == "sale"]
    sale = sales[0] if sales else None
    anchor = sale.event_date if sale else first_date
    month = anchor.strftime("%Y-%m")
    findings: list[Finding] = []
    extra = (" " + " ".join(notes)) if notes else ""

    def not_due(source: str, due: date) -> bool:
        return coverage is not None and coverage.get(source, date.min) < due

    def result(pairs=None, unpaired=None, rounding=None) -> OrderResult:
        findings.sort(key=lambda f: STATUS_PRIORITY.index(f.type))
        status = findings[0].type if findings else "reconciled"
        detail = findings[0].detail if findings else ""
        return OrderResult(order_id, status, detail, findings, cur, first_date, month, mkt_net, mkt_tax, proc_net,
                           proc_fees, tax_net, payment_diff, tax_diff, pairs or [], unpaired or [], rounding)

    # --- presence -------------------------------------------------------
    if not mkt:
        if proc:
            p = proc[0]
            what = "with no merchant reference" if order_id.startswith("UNREF-") else f"referencing order {order_id}"
            text = (f"The processor has a {fmt(abs(p.amount), cur)} {p.event_type.replace('_', ' ')} on {md(p.event_date)} "
                    f"{what}, but the marketplace has no matching order.")
            diff = -proc_net
        else:
            t = tax[0]
            text = (f"The tax vendor has a {t.event_type.replace('tax_', '')} for order {order_id} on {md(t.event_date)} "
                    f"with {fmt(t.tax_amount, cur)} tax, but the marketplace has no such order.")
            diff = -tax_net
        grace = settings.amount_match_window_days if order_id.startswith("UNREF-") else 1
        findings.append(Finding("missing_in_marketplace", "ORPHAN", text + extra, diff, first_date,
                                pending=not_due(MARKETPLACE, first_date + timedelta(days=grace))))
        return result(unpaired=events)
    if not proc:
        findings.append(Finding(
            "missing_in_processor", "MISSING_PROCESSOR",
            f"The marketplace shows a {fmt(sale.amount if sale else mkt_net, cur)} sale on {md(anchor)}; "
            f"the processor has no transactions for this order." + extra, mkt_net, anchor,
            pending=awaiting_match or not_due(PROCESSOR, anchor + timedelta(days=1))))
    if not tax and mkt_tax != ZERO:
        findings.append(Finding(
            "missing_in_tax_vendor", "MISSING_TAX",
            f"The marketplace shows {fmt(mkt_tax, cur)} sales tax on this order (sold {md(anchor)}); "
            f"the tax vendor has no documents for it." + extra, mkt_tax, anchor,
            pending=not_due(TAX, anchor + timedelta(days=1))))
    if findings:
        return result(unpaired=proc + tax)

    # --- chargebacks, duplicates, amount-and-date matches ---------------
    chargebacks = [e for e in proc if e.event_type == "chargeback"]
    reversals = [e for e in proc if e.event_type == "chargeback_reversal"]
    if chargebacks:
        cb = chargebacks[0]
        text = f"The processor recorded a {fmt(abs(cb.amount), cur)} chargeback on {md(cb.event_date)}"
        if reversals:
            text += (f" that was reversed on {md(reversals[0].event_date)}. The order nets out, "
                     "but chargebacks are always shown to Finance.")
        else:
            text += f" and it has not been reversed. Marketplace net {fmt(mkt_net, cur)}, processor net {fmt(proc_net, cur)}."
        fees = sum((e.fee_amount for e in chargebacks), ZERO)
        if fees:
            text += f" Chargeback fees: {fmt(fees, cur)}."
        findings.append(Finding("chargeback", "CHARGEBACK_REVERSED" if reversals else "CHARGEBACK", text,
                                payment_diff, cb.event_date, "reversed" if reversals else ""))

    charges = [e for e in proc if e.event_type == "charge"]
    by_amount: dict[Decimal, list[Event]] = {}
    for c in charges:
        by_amount.setdefault(c.amount, []).append(c)
    for amount, group in sorted(by_amount.items()):
        if len(group) >= 2:
            dates = " and ".join(md(g.event_date) for g in group)
            findings.append(Finding(
                "possible_duplicate_charge", "DUPLICATE_CHARGE",
                f"The processor shows {len(group)} charges of {fmt(amount, cur)} (on {dates}) for this order; "
                f"the marketplace sale is {fmt(sale.amount if sale else mkt_net, cur)}.",
                amount * (len(group) - 1), group[1].event_date))
            break

    for p in proc:
        if p.matched_by == "amount_and_date":
            findings.append(Finding(
                "matched_by_amount_date", "AMOUNT_DATE_MATCH",
                f"The processor {p.event_type} {p.record_id} for {fmt(p.amount, cur)} on {md(p.event_date)} had no "
                f"merchant reference. It was matched to this order by amount and date only; please confirm.",
                ZERO, p.event_date))
            break

    # --- pair events ----------------------------------------------------
    used_p: set[str] = set()
    used_t: set[str] = set()
    pairs: list[Pair] = []
    for s in sales:
        ch = _best([c for c in charges], used_p, s.event_date, 3650, lambda c, s=s: _within(c.amount, s.amount, tol)) \
            or _best(charges, used_p, s.event_date, 3650, lambda c: True)
        inv = _best([t for t in tax if t.event_type == "tax_invoice"], used_t, s.event_date, 3650,
                    lambda t, s=s: _within(t.tax_amount, s.tax_amount, tol)) \
            or _best([t for t in tax if t.event_type == "tax_invoice"], used_t, s.event_date, 3650, lambda t: True)
        for x, used in ((ch, used_p), (inv, used_t)):
            if x:
                used.add(x.record_id)
        pairs.append(Pair(s, ch, inv))

    proc_pool = [p for p in proc if p.event_type in PROCESSOR_ADJUSTABLE]
    tax_pool = [t for t in tax if t.event_type in TAX_ADJUSTABLE]
    refund_missing: dict[str, list[Event]] = {PROCESSOR: [], TAX: []}
    ship_missing: dict[str, list[Event]] = {PROCESSOR: [], TAX: []}
    for e in [m for m in mkt if m.event_type in ADJUSTMENT_EVENTS]:
        p = _best(proc_pool, used_p, e.event_date, window, lambda c, e=e: _within(c.amount, e.amount, tol))
        t = None
        if e.tax_amount != ZERO:
            t = _best(tax_pool, used_t, e.event_date, window, lambda c, e=e: _within(c.tax_amount, e.tax_amount, tol))
        if p:
            used_p.add(p.record_id)
        if t:
            used_t.add(t.record_id)
        pairs.append(Pair(e, p, t))
        bucket = ship_missing if e.event_type == "shipping_change" else refund_missing
        if p is None:
            bucket[PROCESSOR].append(e)
        if t is None and e.tax_amount != ZERO:
            bucket[TAX].append(e)
    unpaired = [x for x in proc if x.record_id not in used_p] + [x for x in tax if x.record_id not in used_t]

    for kind, bucket, code in (("refund_not_reflected", refund_missing, "REFUND"),
                               ("shipping_change_not_reflected", ship_missing, "SHIPPING")):
        systems = [s for s in (PROCESSOR, TAX) if bucket[s]]
        if not systems:
            continue
        parts, diff, since = [], ZERO, None
        pending = all(not_due(s, e.event_date + timedelta(days=window)) for s in systems for e in bucket[s])
        for s in systems:
            for e in bucket[s]:
                if s == PROCESSOR:
                    what = "adjustment" if e.event_type == "shipping_change" else "refund"
                    parts.append(f"The marketplace shows a {_describe_mkt_event(e, cur)}; the processor has no matching {what}.")
                    diff += abs(e.amount)
                else:
                    what = "adjustment" if e.event_type == "shipping_change" else "return"
                    parts.append(f"The marketplace shows a {_describe_mkt_event(e, cur)} with {fmt(abs(e.tax_amount), cur)} "
                                 f"tax; the tax vendor has no matching {what}.")
                    diff += abs(e.tax_amount)
                since = e.event_date if since is None else min(since, e.event_date)
        code_suffix = "_".join("PROCESSOR" if s == PROCESSOR else "TAX" for s in systems)
        findings.append(Finding(kind, f"{code}_NOT_IN_{code_suffix}", " ".join(parts), diff, since,
                                ", ".join(DETAIL_NAMES[s] for s in systems), pending))

    # --- totals ---------------------------------------------------------
    if abs(payment_diff) > tol:
        findings.append(Finding(
            "amount_mismatch_payments", "PAY_MISMATCH",
            f"The marketplace says the buyer owes {fmt(mkt_net, cur)} net; the processor collected {fmt(proc_net, cur)} "
            f"net of refunds. Difference: {fmt(payment_diff, cur, True)}.", payment_diff, anchor))
    if abs(tax_diff) > tol:
        findings.append(Finding(
            "amount_mismatch_tax", "TAX_MISMATCH",
            f"The marketplace shows {fmt(mkt_tax, cur)} net sales tax; the tax vendor calculated {fmt(tax_net, cur)}. "
            f"Difference: {fmt(tax_diff, cur, True)}.", tax_diff, anchor))

    # --- timing ---------------------------------------------------------
    off: dict[str, list[str]] = {}
    for pr in pairs:
        m_month = (pr.mkt.event_date.year, pr.mkt.event_date.month)
        for leg, src in ((pr.proc, PROCESSOR), (pr.tax, TAX)):
            if leg and (leg.event_date.year, leg.event_date.month) != m_month:
                label = "sale" if pr.mkt.event_type == "sale" else pr.mkt.event_type.replace("_", " ")
                off.setdefault(src, []).append(
                    f"the {SYSTEM_NAMES[src]} recorded the {label} on {md(leg.event_date)} ({month_name(leg.event_date)}) "
                    f"while the marketplace has it on {md(pr.mkt.event_date)} ({month_name(pr.mkt.event_date)})")
    if off:
        systems = [s for s in (PROCESSOR, TAX) if s in off]
        text = "All three systems agree, but " + "; ".join(x for s in systems for x in off[s]) + "."
        findings.append(Finding("reconciled_timing_difference", "TIMING_" + "_".join(
            "PROCESSOR" if s == PROCESSOR else "TAX" for s in systems), text, ZERO, anchor,
            ", ".join(DETAIL_NAMES[s] for s in systems)))

    rounding = None
    small = [(n, d) for n, d in (("payments", payment_diff), ("tax", tax_diff)) if ZERO < abs(d) <= tol]
    if small:
        text = " ".join(f"The {n} totals differ by {fmt(d, cur, True)}, within the {fmt(tol, cur)} tolerance." for n, d in small)
        rounding = Finding("rounding_within_tolerance", "ROUNDING", text, small[0][1], anchor, small[0][0])
    return result(pairs, unpaired, rounding)
