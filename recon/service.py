"""Glue between the database and the pure engine; exception lifecycle and audit log."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal

from datetime import date

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from recon import engine as eng
from recon.app_settings import load_settings
from recon.models import AuditLog, ImportLog, OrderResult, ReconException, Record, utcnow

SYSTEM_USER = "system"
UNREF_PREFIX = "UNREF-"
EXCEPTION_STATUSES = ("open", "investigating", "resolved", "accepted_variance")
CLOSED_STATUSES = ("resolved", "accepted_variance")
STATUS_LABELS = {"open": "Open", "investigating": "Investigating", "resolved": "Resolved",
                 "accepted_variance": "Accepted variance"}


def engine_settings(session: Session) -> eng.EngineSettings:
    s = load_settings(session)
    return eng.EngineSettings(tolerance=s.tolerance, refund_window_days=s.refund_window_days,
                              amount_match_window_days=s.amount_match_window_days)


def to_event(rec: Record, matched: bool = False) -> eng.Event:
    return eng.Event(source=rec.source, record_id=rec.source_record_id, event_type=rec.event_type,
                     event_date=rec.event_date, amount=rec.amount, tax_amount=rec.tax_amount,
                     fee_amount=rec.fee_amount, currency=rec.currency, raw_event=rec.raw_event,
                     matched_by="amount_and_date" if matched else "reference")


def _chunks(items, n=500):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def order_records(session: Session, order_ids) -> dict[str, list[tuple[Record, bool]]]:
    """Records per order. Processor rows matched by amount and date count for the matched order only."""
    out: dict[str, list[tuple[Record, bool]]] = defaultdict(list)
    for chunk in _chunks(order_ids):
        q = select(Record).where(or_(Record.order_id.in_(chunk), Record.matched_order_id.in_(chunk)))
        for rec in session.scalars(q):
            if rec.matched_order_id and rec.matched_order_id in chunk:
                out[rec.matched_order_id].append((rec, True))
            if rec.order_id in chunk and not (rec.order_id.startswith(UNREF_PREFIX) and rec.matched_order_id):
                out[rec.order_id].append((rec, False))
    return out


# ---------------------------------------------------------------- secondary matching

def rematch_unreferenced(session: Session, settings: eng.EngineSettings) -> tuple[set[str], dict[str, eng.MatchOutcome]]:
    """Re-run amount-and-date matching for every processor row with no usable merchant_ref.

    Returns (orders whose match changed, outcome per pseudo order id)."""
    unref = list(session.scalars(select(Record).where(Record.source == "processor",
                                                      Record.order_id.like(f"{UNREF_PREFIX}%"))))
    if not unref:
        return set(), {}
    with_proc = set(session.scalars(select(Record.order_id).where(
        Record.source == "processor", Record.order_id.not_like(f"{UNREF_PREFIX}%")).distinct()))
    sales: dict[str, Record] = {}
    for rec in session.scalars(select(Record).where(Record.source == "marketplace", Record.event_type == "sale")
                               .order_by(Record.event_date, Record.id)):
        sales.setdefault(rec.order_id, rec)
    candidates = [eng.SaleCandidate(oid, r.amount, r.currency, r.event_date)
                  for oid, r in sales.items() if oid not in with_proc]
    outcomes = eng.secondary_match(
        [eng.UnrefCharge(r.source_record_id, r.order_id, r.event_type, r.amount, r.currency, r.event_date) for r in unref],
        candidates, settings.amount_match_window_days, coverage(session).get("marketplace", date.min))
    changed: set[str] = set()
    by_pseudo = {}
    for rec in unref:
        out = outcomes[rec.source_record_id]
        by_pseudo[rec.order_id] = out
        if rec.matched_order_id != out.order_id:
            changed.update(x for x in (rec.matched_order_id, out.order_id, rec.order_id) if x)
            rec.matched_order_id = out.order_id
    session.flush()
    return changed, by_pseudo


def _awaiting_match(outcomes: dict[str, eng.MatchOutcome]) -> set[str]:
    return {oid for out in outcomes.values() if out.waiting for oid in out.candidates}


def _notes(outcomes: dict[str, eng.MatchOutcome]) -> dict[str, list[str]]:
    notes: dict[str, list[str]] = defaultdict(list)
    for pseudo, out in outcomes.items():
        if out.order_id is None and len(out.candidates) > 1 and not out.waiting:
            names = ", ".join(out.candidates)
            notes[pseudo].append(f"{len(out.candidates)} orders have the same amount, currency and date ({names}), "
                                 "so it was not matched automatically.")
            for oid in out.candidates:
                notes[oid].append(f"A processor charge with no merchant reference ({out.record_id}) has the same amount "
                                  f"and date, but {len(out.candidates)} orders qualify ({names}), so it was not "
                                  "matched automatically.")
    return notes


# ---------------------------------------------------------------- reconciliation

def coverage(session: Session) -> dict[str, date]:
    """Per source, the latest date its exports have been imported through.

    The export date in the file name counts (an empty daily file still says "nothing happened
    that day"); for files without a recognised date, the latest record date is used."""
    out: dict[str, date] = {}
    for source, d in session.execute(select(ImportLog.source, func.max(ImportLog.file_date))
                                     .where(ImportLog.status.in_(("loaded", "duplicate")))
                                     .group_by(ImportLog.source)):
        if source and d:
            out[source] = d
    for source, d in session.execute(select(Record.source, func.max(Record.event_date)).group_by(Record.source)):
        if d and d > out.get(source, date.min):
            out[source] = d
    return out


def reconcile_after_import(session: Session, affected: set[str]) -> set[str]:
    """Re-run the affected orders, plus any whose match changed or that were waiting on data."""
    settings = engine_settings(session)
    changed, outcomes = rematch_unreferenced(session, settings)
    waiting = set(session.scalars(select(OrderResult.order_id).where(OrderResult.pending.is_(True))))
    ids = set(affected) | changed | set(outcomes) | waiting
    reconcile_orders(session, ids, settings, outcomes)
    return ids


def reconcile_all(session: Session) -> int:
    settings = engine_settings(session)
    _, outcomes = rematch_unreferenced(session, settings)
    ids = set(session.scalars(select(Record.order_id).distinct())) | set(session.scalars(select(OrderResult.order_id)))
    ids |= set(session.scalars(select(ReconException.order_id).distinct()))
    reconcile_orders(session, ids, settings, outcomes)
    return session.query(OrderResult).count()


def reconcile_orders(session: Session, ids: set[str], settings: eng.EngineSettings | None = None,
                     outcomes: dict[str, eng.MatchOutcome] | None = None) -> None:
    settings = settings or engine_settings(session)
    if outcomes is None:
        _, outcomes = rematch_unreferenced(session, settings)
    notes = _notes(outcomes)
    awaiting = _awaiting_match(outcomes)
    cov = coverage(session)
    recs = order_records(session, ids)
    for oid in sorted(ids):
        pairs = recs.get(oid, [])
        existing = session.get(OrderResult, oid)
        if not pairs:
            if existing is not None:
                session.delete(existing)
            sync_exceptions(session, oid, None, {})
            continue
        events = [to_event(r, matched) for r, matched in pairs]
        res = eng.reconcile_order(oid, events, settings, notes.get(oid), cov, oid in awaiting)
        mkt = [r for r, _ in pairs if r.source == "marketplace"]
        meta = {
            "marketplace": next((r.marketplace for r in mkt if r.marketplace), None),
            "buyer_id": next((r.buyer_id for r in mkt if r.buyer_id), None),
            "seller_id": next((r.seller_id for r in mkt if r.seller_id), None),
        }
        values = dict(status=res.status, detail=res.detail, month=res.month, first_date=res.first_date,
                      currency=res.currency, mkt_net=res.mkt_net, mkt_tax=res.mkt_tax, proc_net=res.proc_net,
                      proc_fees=res.proc_fees, tax_net=res.tax_net, payment_diff=res.payment_diff,
                      tax_diff=res.tax_diff, explanation=res.primary.explanation if res.primary else "",
                      findings=[f.as_dict() for f in res.findings], pending=res.pending, computed_at=utcnow(),
                      **meta)
        if existing is None:
            session.add(OrderResult(order_id=oid, **values))
        else:
            for k, v in values.items():
                setattr(existing, k, v)
        sync_exceptions(session, oid, res, meta)
    session.flush()


# ---------------------------------------------------------------- exceptions + audit

def audit(session: Session, user: str, entity: str, entity_id, field: str, old, new) -> None:
    session.add(AuditLog(ts=utcnow(), user=user, entity=entity, entity_id=str(entity_id), field=field,
                         old_value=None if old is None else str(old), new_value=None if new is None else str(new)))


def sync_exceptions(session: Session, order_id: str, res: eng.OrderResult | None, meta: dict) -> None:
    desired: dict[str, eng.Finding] = {}
    waiting: set[str] = set()  # findings that depend on data not imported yet: neither raise nor clear
    if res is not None:
        if res.status != "reconciled" and res.primary and res.primary.pending:
            waiting.add(res.status)
        elif res.status != "reconciled" and res.primary:
            desired[res.status] = res.primary
        if res.rounding and res.is_reconciled:
            desired[res.rounding.type] = res.rounding
    existing = {e.type: e for e in session.scalars(select(ReconException).where(ReconException.order_id == order_id))}
    for typ, f in desired.items():
        ex = existing.get(typ)
        if ex is None:
            ex = ReconException(order_id=order_id, type=typ, reason_code=f.reason_code, detail=f.detail,
                                explanation=f.explanation, difference=f.difference, currency=res.currency,
                                marketplace=meta.get("marketplace"), month=res.month, since_date=f.since,
                                status="open", active=True)
            session.add(ex)
            session.flush()
            audit(session, SYSTEM_USER, "exception", ex.id, "created", None, typ)
            continue
        ex.reason_code, ex.detail, ex.explanation, ex.difference = f.reason_code, f.detail, f.explanation, f.difference
        ex.currency, ex.marketplace, ex.month, ex.since_date = res.currency, meta.get("marketplace"), res.month, f.since
        if not ex.active:
            ex.active = True
            if ex.status == "resolved" and ex.resolved_by == SYSTEM_USER:
                audit(session, SYSTEM_USER, "exception", ex.id, "status", ex.status, "open")
                ex.status, ex.resolved_by = "open", None
            ex.updated_at = utcnow()
    for typ, ex in existing.items():
        if typ in desired or typ in waiting or not ex.active:
            continue
        ex.active = False
        ex.updated_at = utcnow()
        if ex.status not in CLOSED_STATUSES:
            audit(session, SYSTEM_USER, "exception", ex.id, "status", ex.status, "resolved")
            note = "Cleared automatically: the latest reconciliation no longer finds this problem."
            audit(session, SYSTEM_USER, "exception", ex.id, "note", ex.note, note)
            ex.status, ex.resolved_by, ex.note = "resolved", SYSTEM_USER, note


class ExceptionUpdateError(ValueError):
    pass


def update_exception(session: Session, ex: ReconException, user: str, status: str | None = None,
                     note: str | None = None, assignee: str | None = None) -> list[str]:
    """Human change to an exception. Every changed field is audited. Returns changed field names."""
    changed = []
    new_status = status or ex.status
    if new_status not in EXCEPTION_STATUSES:
        raise ExceptionUpdateError(f"Unknown status '{new_status}'.")
    note_in = (note or "").strip()
    if new_status in CLOSED_STATUSES and new_status != ex.status and not note_in:
        raise ExceptionUpdateError(f"A note is required to set status '{STATUS_LABELS[new_status]}'.")
    if new_status != ex.status:
        audit(session, user, "exception", ex.id, "status", ex.status, new_status)
        ex.status = new_status
        ex.resolved_by = user if new_status in CLOSED_STATUSES else None
        changed.append("status")
    if note is not None and note_in and note_in != ex.note:
        audit(session, user, "exception", ex.id, "note", ex.note, note_in)
        ex.note = note_in
        changed.append("note")
    if assignee is not None:
        assignee = assignee.strip() or None
        if assignee != ex.assignee:
            audit(session, user, "exception", ex.id, "assignee", ex.assignee, assignee)
            ex.assignee = assignee
            changed.append("assignee")
    if changed:
        ex.updated_at = utcnow()
    session.flush()
    return changed


def bulk_accept_rounding(session: Session, user: str, tolerance: Decimal, month: str | None = None) -> int:
    q = select(ReconException).where(ReconException.type == "rounding_within_tolerance",
                                     ReconException.status.in_(("open", "investigating")))
    if month:
        q = q.where(ReconException.month == month)
    n = 0
    for ex in session.scalars(q):
        if abs(ex.difference) <= tolerance:
            update_exception(session, ex, user, status="accepted_variance",
                             note=f"Bulk-accepted: rounding difference within the {tolerance} tolerance.")
            n += 1
    return n
