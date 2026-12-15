from decimal import Decimal

import pytest
from conftest import MKT_HEADER, PROC_HEADER, TAX_HEADER, csv_bytes

from recon.importer import import_bytes
from recon.models import AuditLog, OrderResult, ReconException
from recon.service import ExceptionUpdateError, bulk_accept_rounding, update_exception

SALE = "10001,SALE,10/03/2026,Marketplace A,x,B-1,S-1,$1000.00,$0,$0,$80.00,\"$1,080.00\",USD"
INV = "10001,SalesInvoice,03/10/2026,NY,1000.00,80.00,80.00,USD"


def imp(env, header, *rows, name):
    return import_bytes(env.session, csv_bytes(header, *rows), name, "tester", paths=env.paths)


def test_missing_record_waits_for_coverage_then_raises_then_clears(env):
    imp(env, MKT_HEADER, SALE, name="marketplace_orders_2026-10-03.csv")
    imp(env, TAX_HEADER, INV, name="tax_vendor_export_2026-10-03.csv")
    res = env.session.get(OrderResult, "10001")
    assert res.status == "missing_in_processor" and res.pending  # processor not imported through 10/04 yet
    assert env.session.query(ReconException).count() == 0
    imp(env, PROC_HEADER, name="processor_settlement_20261004.csv")  # an empty export still advances coverage
    ex = env.session.query(ReconException).one()
    assert ex.type == "missing_in_processor" and ex.status == "open"
    assert not env.session.get(OrderResult, "10001").pending
    imp(env, PROC_HEADER, "t1,ORD-10001,charge,2026-10-03T15:00:00Z,,108000,3162,104838,USD,4242,",
        name="processor_settlement_20261005.csv")
    env.session.refresh(ex)
    assert ex.status == "resolved" and ex.resolved_by == "system" and not ex.active
    assert env.session.get(OrderResult, "10001").status == "reconciled"
    fields = [a.field for a in env.session.query(AuditLog).filter_by(entity_id=str(ex.id))]
    assert fields == ["created", "status", "note"]


def test_human_updates_are_audited_and_need_notes(env):
    imp(env, MKT_HEADER, SALE, name="marketplace_orders_2026-10-03.csv")
    imp(env, TAX_HEADER, INV, name="tax_vendor_export_2026-10-03.csv")
    imp(env, PROC_HEADER, name="processor_settlement_20261010.csv")
    ex = env.session.query(ReconException).filter_by(type="missing_in_processor").one()
    with pytest.raises(ExceptionUpdateError, match="note is required"):
        update_exception(env.session, ex, "fran@x", status="resolved")
    assert update_exception(env.session, ex, "fran@x", status="investigating", assignee="sam@x") == ["status", "assignee"]
    update_exception(env.session, ex, "fran@x", status="accepted_variance", note="Known gap")
    rows = env.session.query(AuditLog).filter_by(user="fran@x").all()
    assert [(r.field, r.old_value, r.new_value) for r in rows] == [
        ("status", "open", "investigating"), ("assignee", None, "sam@x"),
        ("status", "investigating", "accepted_variance"), ("note", "", "Known gap")]
    assert all(r.ts is not None for r in rows)


def test_bulk_accept_rounding(env):
    imp(env, MKT_HEADER, SALE, name="marketplace_orders_2026-10-03.csv")
    imp(env, TAX_HEADER, INV, name="tax_vendor_export_2026-10-03.csv")
    imp(env, PROC_HEADER, "t1,10001,charge,2026-10-03T15:00:00Z,,108001,3162,104839,USD,4242,",
        name="processor_settlement_20261003.csv")
    assert env.session.get(OrderResult, "10001").status == "reconciled"
    ex = env.session.query(ReconException).filter_by(type="rounding_within_tolerance").one()
    assert bulk_accept_rounding(env.session, "fran@x", Decimal("0.01")) == 1
    assert ex.status == "accepted_variance" and "Bulk-accepted" in ex.note
