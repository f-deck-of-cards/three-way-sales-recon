import random
from datetime import date
from decimal import Decimal

from recon.engine import (
    EngineSettings,
    Event,
    SaleCandidate,
    UnrefCharge,
    reconcile_order,
    secondary_match,
)

D = Decimal


def m(kind, day, amount, tax, raw=None, rid=None, cur="USD"):
    raw = raw or {"sale": "SALE", "refund": "REFUND", "cancel": "CANCEL", "shipping_change": "SHIPPING_ADJ"}[kind]
    return Event("marketplace", rid or f"m-{kind}-{day}-{amount}", kind, day, D(amount), D(tax), D("0"), cur, raw)


def p(kind, day, amount, rid=None, fee="0", by="reference", cur="USD"):
    return Event("processor", rid or f"p-{kind}-{day}-{amount}", kind, day, D(amount), D("0"), D(fee), cur, kind, by)


def t(kind, day, tax, rid=None, cur="USD"):
    return Event("tax", rid or f"t-{kind}-{day}-{tax}", kind, day, D("0"), D(tax), D("0"), cur, kind)


OCT = lambda d: date(2026, 10, d)  # noqa: E731
NOV = lambda d: date(2026, 11, d)  # noqa: E731


def clean(day=OCT(3)):
    return [m("sale", day, "1080.00", "80.00"), p("charge", day, "1080.00", fee="31.62"), t("tax_invoice", day, "80.00")]


def run(events, **kw):
    return reconcile_order("10001", events, **kw)


def test_reconciled():
    r = run(clean())
    assert r.status == "reconciled" and r.findings == [] and r.rounding is None
    assert (r.mkt_net, r.proc_net, r.mkt_tax, r.tax_net, r.proc_fees) == (D("1080.00"), D("1080.00"), D("80.00"),
                                                                           D("80.00"), D("31.62"))
    assert r.month == "2026-10"


def test_rounding_within_tolerance_reconciles():
    ev = clean()
    ev[1] = p("charge", OCT(3), "1080.01")
    r = run(ev)
    assert r.status == "reconciled"
    assert r.rounding.type == "rounding_within_tolerance" and r.rounding.difference == D("-0.01")
    ev[2] = t("tax_invoice", OCT(3), "79.99")
    assert run(ev).status == "reconciled"


def test_tolerance_is_configurable():
    ev = clean()
    ev[1] = p("charge", OCT(3), "1080.05")
    assert run(ev).status == "amount_mismatch_payments"
    assert run(ev, settings=EngineSettings(tolerance=D("0.05"))).status == "reconciled"


def test_payment_mismatch():
    ev = clean()
    ev[1] = p("charge", OCT(3), "1075.00")
    r = run(ev)
    assert r.status == "amount_mismatch_payments" and r.primary.difference == D("5.00")
    assert "Difference: +$5.00" in r.primary.explanation


def test_tax_mismatch():
    ev = clean()
    ev[2] = t("tax_invoice", OCT(3), "81.25")
    r = run(ev)
    assert r.status == "amount_mismatch_tax" and r.primary.difference == D("-1.25")


def test_missing_in_processor():
    r = run([m("sale", OCT(3), "1080.00", "80.00"), t("tax_invoice", OCT(3), "80.00")])
    assert r.status == "missing_in_processor" and r.primary.difference == D("1080.00")
    assert "the processor has no transactions" in r.primary.explanation


def test_missing_in_tax_vendor():
    r = run([m("sale", OCT(3), "1080.00", "80.00"), p("charge", OCT(3), "1080.00")])
    assert r.status == "missing_in_tax_vendor" and r.primary.difference == D("80.00")


def test_orphans():
    r = reconcile_order("10901", [p("charge", OCT(14), "312.40")])
    assert r.status == "missing_in_marketplace" and "referencing order 10901" in r.primary.explanation
    r = reconcile_order("10903", [t("tax_invoice", OCT(22), "19.97")])
    assert r.status == "missing_in_marketplace" and "tax vendor" in r.primary.explanation
    r = reconcile_order("UNREF-TXN_1", [p("charge", OCT(9), "250.00")], notes=["Two orders qualify."])
    assert "no merchant reference" in r.primary.explanation and r.primary.explanation.endswith("Two orders qualify.")


def test_refund_reflected_everywhere():
    ev = clean() + [m("refund", OCT(12), "-45.00", "-5.00", raw="PARTIAL_REFUND"),
                    p("refund", OCT(13), "-45.00"), t("tax_return", OCT(14), "-5.00")]
    r = run(ev)
    assert r.status == "reconciled"
    refund_pair = r.pairs[1]
    assert refund_pair.proc.event_date == OCT(13) and refund_pair.tax.event_date == OCT(14)


def test_refund_missing_in_processor():
    ev = clean() + [m("refund", NOV(12), "-45.00", "-5.00", raw="PARTIAL_REFUND"), t("tax_return", NOV(12), "-5.00")]
    r = run(ev)
    assert r.status == "refund_not_reflected" and r.detail == "processor"
    assert ("The marketplace shows a $45.00 partial refund on 11/12; the processor has no matching refund."
            in r.primary.explanation)
    # The payment mismatch is still listed as a secondary finding.
    assert [f.type for f in r.findings] == ["refund_not_reflected", "amount_mismatch_payments"]


def test_refund_missing_in_tax_vendor():
    ev = clean() + [m("refund", OCT(12), "-1080.00", "-80.00"), p("refund", OCT(12), "-1080.00")]
    r = run(ev)
    assert r.status == "refund_not_reflected" and r.detail == "tax_vendor" and r.primary.difference == D("80.00")


def test_refund_outside_window_is_not_reflected():
    ev = clean() + [m("refund", OCT(10), "-45.00", "-5.00"), p("refund", OCT(16), "-45.00"),
                    t("tax_return", OCT(10), "-5.00")]
    assert run(ev).status == "refund_not_reflected"
    assert run(ev, settings=EngineSettings(refund_window_days=6)).status == "reconciled"


def test_each_processor_refund_used_once():
    ev = clean() + [m("refund", OCT(10), "-45.00", "-5.00", rid="r1"), m("refund", OCT(11), "-45.00", "-5.00", rid="r2"),
                    p("refund", OCT(10), "-45.00"), t("tax_return", OCT(10), "-5.00", rid="tr1"),
                    t("tax_return", OCT(11), "-5.00", rid="tr2")]
    r = run(ev)
    assert r.status == "refund_not_reflected" and r.detail == "processor"


def test_cancel_reflected():
    ev = clean() + [m("cancel", OCT(4), "-1080.00", "-80.00"), p("refund", OCT(4), "-1080.00"),
                    t("tax_return", OCT(5), "-80.00")]
    assert run(ev).status == "reconciled"


def test_shipping_change_reflected_and_not():
    ship = m("shipping_change", OCT(5), "-16.20", "-1.20")
    ok = clean() + [ship, p("refund", OCT(6), "-16.20"), t("tax_adjustment", OCT(7), "-1.20")]
    assert run(ok).status == "reconciled"
    no_proc = clean() + [ship, t("tax_adjustment", OCT(7), "-1.20")]
    r = run(no_proc)
    assert r.status == "shipping_change_not_reflected" and r.detail == "processor"
    assert "lowered by $15.00" in r.primary.explanation
    up = m("shipping_change", OCT(5), "10.80", "0.80")
    no_tax = clean() + [up, p("processor_adjustment", OCT(5), "10.80")]
    r = run(no_tax)
    assert r.status == "shipping_change_not_reflected" and r.detail == "tax_vendor"


def test_possible_duplicate_charge():
    ev = clean() + [p("charge", OCT(4), "1080.00", rid="dup")]
    r = run(ev)
    assert r.status == "possible_duplicate_charge" and r.primary.difference == D("1080.00")
    assert "2 charges of $1,080.00" in r.primary.explanation


def test_chargeback_and_reversal():
    cb = clean() + [p("chargeback", OCT(12), "-1080.00", fee="15.00")]
    r = run(cb)
    assert r.status == "chargeback" and r.detail == "" and r.primary.difference == D("1080.00")
    rev = cb + [p("chargeback_reversal", OCT(16), "1080.00")]
    r = run(rev)
    assert r.status == "chargeback" and r.detail == "reversed" and r.payment_diff == D("0.00")
    assert "always shown to Finance" in r.primary.explanation


def test_matched_by_amount_and_date_needs_review():
    ev = [m("sale", OCT(3), "1080.00", "80.00"), p("charge", OCT(4), "1080.00", by="amount_and_date"),
          t("tax_invoice", OCT(3), "80.00")]
    r = run(ev)
    assert r.status == "matched_by_amount_date"


def test_timing_difference_processor_and_tax():
    ev = [m("sale", OCT(31), "1080.00", "80.00"), p("charge", NOV(1), "1080.00"), t("tax_invoice", OCT(31), "80.00")]
    r = run(ev)
    assert r.status == "reconciled_timing_difference" and r.detail == "processor"
    assert "(November)" in r.primary.explanation and r.is_reconciled
    ev = [m("sale", OCT(31), "1080.00", "80.00"), p("charge", OCT(31), "1080.00"), t("tax_invoice", NOV(1), "80.00")]
    r = run(ev)
    assert r.status == "reconciled_timing_difference" and r.detail == "tax_vendor"


def test_priority_and_determinism():
    ev = clean() + [p("chargeback", OCT(12), "-1080.00"), p("charge", OCT(4), "1080.00", rid="dup")]
    r = run(ev)
    assert r.status == "chargeback"
    assert {f.type for f in r.findings} >= {"chargeback", "possible_duplicate_charge"}
    shuffled = ev[:]
    random.Random(1).shuffle(shuffled)
    assert run(shuffled).findings == r.findings


def test_gbp_order():
    ev = [m("sale", OCT(3), "1200.00", "200.00", cur="GBP"), p("charge", OCT(3), "1200.00", cur="GBP"),
          t("tax_invoice", OCT(3), "200.00", cur="GBP")]
    r = run(ev)
    assert r.status == "reconciled" and r.currency == "GBP"
    ev[1] = p("charge", OCT(3), "1190.00", cur="GBP")
    assert "£" in run(ev).primary.explanation


def test_pending_until_other_system_is_imported_far_enough():
    sale_only = [m("sale", OCT(3), "1080.00", "80.00"), t("tax_invoice", OCT(3), "80.00")]
    cov = {"marketplace": OCT(3), "processor": OCT(3), "tax": OCT(3)}
    r = run(sale_only, coverage=cov)
    assert r.status == "missing_in_processor" and r.pending
    r = run(sale_only, coverage={**cov, "processor": OCT(4)})
    assert r.status == "missing_in_processor" and not r.pending
    refund = clean() + [m("refund", OCT(10), "-45.00", "-5.00"), t("tax_return", OCT(10), "-5.00")]
    assert run(refund, coverage={**cov, "processor": OCT(14)}).pending  # still inside the 5-day window
    assert not run(refund, coverage={**cov, "processor": OCT(15)}).pending
    assert not run(sale_only).pending  # no coverage given: nothing is pending


# ---------------------------------------------------------------- secondary match

def u(rid, amount, day, cur="USD", kind="charge"):
    return UnrefCharge(rid, f"UNREF-{rid.upper()}", kind, D(amount), cur, day)


def c(oid, amount, day, cur="USD"):
    return SaleCandidate(oid, D(amount), cur, day)


def test_secondary_match_unique():
    out = secondary_match([u("t1", "250.00", OCT(9))], [c("A", "250.00", OCT(8)), c("B", "251.00", OCT(9))], 2)
    assert out["t1"].order_id == "A"


def test_secondary_match_ambiguous_or_none():
    cands = [c("A", "250.00", OCT(8)), c("B", "250.00", OCT(10))]
    assert secondary_match([u("t1", "250.00", OCT(9))], cands, 2)["t1"].order_id is None
    assert secondary_match([u("t1", "250.00", OCT(9))], cands, 2)["t1"].candidates == ("A", "B")
    assert secondary_match([u("t1", "250.00", OCT(1))], cands, 2)["t1"].order_id is None  # outside window
    assert secondary_match([u("t1", "250.00", OCT(8), cur="EUR")], cands, 2)["t1"].order_id is None
    assert secondary_match([u("t1", "-250.00", OCT(8), kind="refund")], cands, 2)["t1"].order_id is None


def test_secondary_match_waits_for_marketplace_window():
    cands = [c("A", "250.00", OCT(8))]
    assert secondary_match([u("t1", "250.00", OCT(9))], cands, 2, marketplace_through=OCT(10))["t1"].order_id is None
    assert secondary_match([u("t1", "250.00", OCT(9))], cands, 2, marketplace_through=OCT(11))["t1"].order_id == "A"


def test_secondary_match_two_charges_same_order_match_neither():
    out = secondary_match([u("t1", "99.00", OCT(9)), u("t2", "99.00", OCT(9))], [c("A", "99.00", OCT(9))], 2)
    assert out["t1"].order_id is None and out["t2"].order_id is None
