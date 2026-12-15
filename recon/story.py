"""Merged timeline and the plain-English 'transaction story'. Templates only, no LLM."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from recon import engine as eng
from recon.models import Record
from recon.money import ZERO, fmt

SOURCE_LABELS = {"marketplace": "Marketplace", "processor": "Processor", "tax": "Tax vendor"}
EVENT_LABELS = {
    "sale": "Sale", "shipping_change": "Shipping change", "refund": "Refund", "cancel": "Cancellation",
    "charge": "Charge", "chargeback": "Chargeback", "chargeback_reversal": "Chargeback reversal",
    "processor_adjustment": "Adjustment", "tax_invoice": "Sales invoice", "tax_return": "Return invoice",
    "tax_adjustment": "Tax adjustment",
}
SOURCE_ORDER = {"marketplace": 0, "processor": 1, "tax": 2}


def day(d: date) -> str:
    return f"{d:%b} {d.day}"


@dataclass
class TimelineRow:
    event_date: date
    source: str
    source_label: str
    event: str
    amount: Decimal
    tax_amount: Decimal
    fee_amount: Decimal
    currency: str
    reference: str
    note: str
    record: Record


def timeline(records: list[tuple[Record, bool]]) -> list[TimelineRow]:
    rows = []
    for rec, matched in records:
        f = rec.source_fields or {}
        if rec.source == "marketplace":
            label = "Partial refund" if rec.raw_event == "PARTIAL_REFUND" else EVENT_LABELS[rec.event_type]
            ref, note = rec.order_id, f.get("Lot Title", "")
        elif rec.source == "processor":
            label = EVENT_LABELS[rec.event_type]
            ref = f.get("txn_id", "")
            bits = []
            if f.get("settled_on"):
                bits.append(f"settled {f['settled_on']}")
            elif rec.event_type in ("charge", "refund"):
                bits.append("not settled yet")
            if f.get("card_last4"):
                bits.append(f"card ending {f['card_last4']}")
            if matched:
                bits.append("matched by amount and date (no merchant_ref)")
            note = ", ".join(bits)
        else:
            label = EVENT_LABELS[rec.event_type]
            ref, note = f.get("Document Code", ""), f.get("Jurisdiction", "")
        rows.append(TimelineRow(rec.event_date, rec.source, SOURCE_LABELS[rec.source], label, rec.amount,
                                rec.tax_amount, rec.fee_amount, rec.currency, ref, note, rec))
    rows.sort(key=lambda r: (r.event_date, SOURCE_ORDER[r.source], r.reference))
    return rows


def _legs(pair: eng.Pair, proc_phrase: str, tax_phrase: str, cur: str) -> str:
    """'The processor refunded the buyer on Nov 6, and the tax vendor recorded the matching return on Nov 7.'"""
    done, missing = [], []
    if pair.proc:
        done.append(proc_phrase.format(d=day(pair.proc.event_date), amt=fmt(abs(pair.proc.amount), cur)))
    else:
        missing.append("the processor has no matching record")
    if pair.tax:
        done.append(f"the tax vendor recorded the matching {tax_phrase} on {day(pair.tax.event_date)}")
    elif pair.mkt.tax_amount != ZERO:
        missing.append(f"the tax vendor has no matching {tax_phrase}")
    sentences = []
    if done:
        sentences.append(_cap(", and ".join(done)) + ".")
    if missing:
        sentences.append(("But " if done else "") + (" and ".join(missing) if done else _cap(" and ".join(missing))) + ".")
    return " ".join(sentences)


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def story(result: eng.OrderResult, marketplace: str | None = None) -> list[str]:
    cur = result.currency
    out: list[str] = []
    if result.status == "missing_in_marketplace":
        out.append("There is no marketplace order with this ID.")
        out.append(result.primary.explanation)
        return out

    for pair in result.pairs:
        e = pair.mkt
        if e.event_type == "sale":
            where = f" on {marketplace}" if marketplace else ""
            out.append(f"Sold{where} on {day(e.event_date)} for {fmt(e.amount, cur)}, including {fmt(e.tax_amount, cur)} tax.")
            if pair.proc and pair.proc.event_date != e.event_date:
                out.append(f"The processor charged the buyer {fmt(pair.proc.amount, cur)} on {day(pair.proc.event_date)}.")
            if pair.tax and pair.tax.event_date != e.event_date:
                out.append(f"The tax vendor recorded the invoice on {day(pair.tax.event_date)}.")
        elif e.event_type == "shipping_change":
            delta = e.amount - e.tax_amount
            verb = "lowered" if delta < 0 else "raised"
            out.append(f"Shipping was {verb} by {fmt(abs(delta), cur)} on {day(e.event_date)}.")
            proc = "the buyer was refunded {amt} on {d}" if e.amount < 0 else "the buyer was charged an extra {amt} on {d}"
            out.append(_legs(pair, proc, "adjustment", cur))
        elif e.event_type == "cancel":
            out.append(f"The order was cancelled on {day(e.event_date)}; {fmt(abs(e.amount), cur)} was due back to the buyer.")
            out.append(_legs(pair, "the processor refunded {amt} on {d}", "return", cur))
        else:
            kind = "A partial refund" if e.raw_event.upper() == "PARTIAL_REFUND" else "A refund"
            out.append(f"{kind} of {fmt(abs(e.amount), cur)} was issued on {day(e.event_date)}.")
            out.append(_legs(pair, "the processor refunded the buyer on {d}", "return", cur))

    proc_events = [x for x in result.unpaired if x.source == "processor"]
    chargebacks = [x for x in proc_events if x.event_type == "chargeback"]
    reversals = [x for x in proc_events if x.event_type == "chargeback_reversal"]
    for cb in chargebacks:
        text = f"The buyer disputed the payment: the processor recorded a {fmt(abs(cb.amount), cur)} chargeback on {day(cb.event_date)}"
        text += f", which was reversed on {day(reversals[0].event_date)}." if reversals else "."
        out.append(text)
    extra_charges = [x for x in proc_events if x.event_type == "charge"]
    if extra_charges and result.status == "possible_duplicate_charge":
        out.append(f"The processor charged the buyer a second time for {fmt(extra_charges[0].amount, cur)} "
                   f"on {day(extra_charges[0].event_date)}.")

    if result.status == "reconciled":
        out.append("All three systems agree.")
    elif result.status == "chargeback" and result.detail == "reversed" and result.payment_diff == ZERO \
            and result.tax_diff == ZERO:
        out.append("All three systems agree on the amounts. Because there was a chargeback, Finance still reviews this order.")
    elif result.status == "matched_by_amount_date":
        out.append("All three systems agree on the amounts, but the processor charge had no order reference and was "
                   "matched by amount and date, so Finance will confirm it.")
    elif result.status == "reconciled_timing_difference":
        out.append("All three systems agree on the amounts. " + result.primary.explanation.replace(
            "All three systems agree, but ", "Note: ").rstrip(".") + ", so it falls in a different month.")
    else:
        label = eng.STATUS_LABELS[result.status]
        out.append(f"The systems do not fully agree yet ({label}). {result.primary.explanation}")
    return [s for s in out if s]
