from datetime import date
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from conftest import MKT_HEADER, PROC_HEADER, TAX_HEADER, csv_bytes

from recon.engine import normalize_order_id
from recon.money import MoneyError, parse_cents, parse_dollars
from recon.parsing import (
    FileRejected,
    detect_source,
    looks_like_card_number,
    parse_file,
    parse_timestamp_local,
)

D = Decimal


@pytest.mark.parametrize("text,expected", [
    ("$1,234.50", "1234.50"), ("-$45.00", "-45.00"), ("$-45.00", "-45.00"), ("(45.00)", "-45.00"),
    ("($1,045.00)", "-1045.00"), ("£1,200.00", "1200.00"), ("€950.5", "950.50"), ("1,000", "1000.00"),
    ("45.00-", "-45.00"), ("  $7.06 ", "7.06"), ("+12.00", "12.00"), ("0", "0.00"), ("USD 10.00", "10.00"),
])
def test_parse_dollars(text, expected):
    assert parse_dollars(text) == D(expected)
    assert isinstance(parse_dollars(text), Decimal)


@pytest.mark.parametrize("text", ["", "abc", "1.234", "$", "12..5", "--5"])
def test_parse_dollars_rejects(text):
    with pytest.raises(MoneyError):
        parse_dollars(text)


def test_parse_cents():
    assert parse_cents("12345") == D("123.45")
    assert parse_cents("-500") == D("-5.00")
    assert parse_cents("0") == D("0.00")
    with pytest.raises(MoneyError):
        parse_cents("12.5")
    with pytest.raises(MoneyError):
        parse_cents("")


@pytest.mark.parametrize("raw,expected", [
    ("10482", "10482"), ("ORD-10482", "10482"), (" 10482 ", "10482"), ("10482-R1", "10482"),
    ("ord-10482-a2", "10482"), ("10482-R12", "10482"), ("", ""), (None, ""),
])
def test_normalize_order_id(raw, expected):
    assert normalize_order_id(raw) == expected


def test_detect_source(cfg):
    assert detect_source("marketplace_orders_2026-10-07.csv", cfg) == ("marketplace", date(2026, 10, 7))
    assert detect_source("processor_settlement_20261015.csv", cfg) == ("processor", date(2026, 10, 15))
    assert detect_source("tax_vendor_export_2026-11-01.csv", cfg) == ("tax", date(2026, 11, 1))
    assert detect_source("random.csv", cfg) is None


def test_utc_timestamp_to_local_date():
    tz = ZoneInfo("America/New_York")
    assert parse_timestamp_local("2026-11-01T02:30:00Z", tz)[1] == date(2026, 10, 31)
    assert parse_timestamp_local("2026-10-15T12:00:00+00:00", tz)[1] == date(2026, 10, 15)
    assert parse_timestamp_local("2026-10-15T03:00:00", tz)[1] == date(2026, 10, 14)  # naive = UTC


def test_marketplace_messy_row(cfg):
    data = csv_bytes(
        MKT_HEADER,
        '10001,SALE,10/03/2026,Marketplace A,"Victorian ""Rose"" teapot, porcelain, c. 1890",B-1,S-1,'
        '"$1,000.00",$150.00,$20.00,$90.00,"$1,260.00",USD',
        '10001,PARTIAL_REFUND,10/05/2026,Marketplace A,"Victorian ""Rose"" teapot, porcelain, c. 1890",B-1,S-1,'
        "(40.00),(0.00),(0.00),(5.00),(45.00),USD",
        "10001,REFUND,10/06/2026,Marketplace A,x,B-1,S-1,$10.00,$0.00,$0.00,$1.00,$11.00,USD",
        bom=True,
    )
    res = parse_file(data, "marketplace", cfg)
    assert res.errors == []
    sale, partial, refund = res.rows
    assert sale.source_fields["Lot Title"] == 'Victorian "Rose" teapot, porcelain, c. 1890'
    assert sale.amount == D("1260.00") and sale.tax_amount == D("90.00") and sale.event_type == "sale"
    assert partial.amount == D("-45.00") and partial.tax_amount == D("-5.00") and partial.event_type == "refund"
    # A refund written as a positive number is still a negative event.
    assert refund.amount == D("-11.00") and refund.tax_amount == D("-1.00")
    assert sale.event_date == date(2026, 10, 3)
    assert any("BOM" in n for n in res.notes)


def test_bom_header_is_recognised(cfg):
    data = csv_bytes(MKT_HEADER, "10001,SALE,10/03/2026,Marketplace A,x,B,S,$1.00,$0,$0,$0,$1.00,USD", bom=True)
    res = parse_file(data, "marketplace", cfg)
    assert "Order ID" in res.columns_found and res.rows[0].order_id == "10001"


def test_three_date_formats(cfg):
    tax = parse_file(csv_bytes(TAX_HEADER, "10001,SalesInvoice,03/11/2026,NY,100.00,8.00,8.00,USD"), "tax", cfg)
    mkt = parse_file(csv_bytes(MKT_HEADER, "10001,SALE,03/11/2026,M,x,B,S,$1,$0,$0,$0,$1.00,USD"), "marketplace", cfg)
    proc = parse_file(csv_bytes(PROC_HEADER, "t1,10001,charge,2026-03-11T15:00:00Z,2026-03-12,100,3,97,USD,4242,po"),
                      "processor", cfg)
    assert tax.rows[0].event_date == date(2026, 11, 3)  # DD/MM/YYYY
    assert mkt.rows[0].event_date == date(2026, 3, 11)  # MM/DD/YYYY
    assert proc.rows[0].event_date == date(2026, 3, 11)  # ISO timestamp, local date


def test_processor_cents_signs_and_refs(cfg):
    data = csv_bytes(
        PROC_HEADER,
        "t1,ORD-10482,charge,2026-10-03T14:00:00Z,2026-10-04,123450,3610,119840,USD,4242,po_1",
        "t2,10482,refund,2026-10-05T14:00:00Z,2026-10-06,4500,0,4500,USD,4242,po_2",
        "t3,,charge,2026-10-05T14:00:00Z,,1000,59,941,USD,4242,",
        "t4,10482,chargeback,2026-10-09T14:00:00Z,2026-10-10,-123450,1500,-124950,USD,4242,po_3",
        "t5,10482,adjustment,2026-10-09T14:00:00Z,2026-10-10,-250,0,-250,USD,4242,po_3",
    )
    rows = parse_file(data, "processor", cfg).rows
    assert [r.amount for r in rows] == [D("1234.50"), D("-45.00"), D("10.00"), D("-1234.50"), D("-2.50")]
    assert rows[0].order_id == "10482" and rows[0].fee_amount == D("36.10")
    assert rows[2].order_id == "UNREF-T3"
    assert rows[0].source_record_id == "t1"


def test_tax_return_suffix_and_sign(cfg):
    data = csv_bytes(TAX_HEADER, "10482-R1,ReturnInvoice,05/10/2026,NY,40.00,3.20,3.20,USD",
                     "10482-A1,Adjustment,06/10/2026,NY,-15.00,-1.20,-1.20,USD")
    ret, adj = parse_file(data, "tax", cfg).rows
    assert ret.order_id == "10482" and ret.tax_amount == D("-3.20") and ret.event_type == "tax_return"
    assert adj.tax_amount == D("-1.20") and adj.event_type == "tax_adjustment"
    assert ret.source_record_id == "10482-R1|ReturnInvoice"


def test_blank_lines_and_totals_row(cfg):
    data = csv_bytes(
        PROC_HEADER,
        "t1,10001,charge,2026-10-03T14:00:00Z,2026-10-04,1000,59,941,USD,4242,po_1",
        "",
        ",,,,,,,,,,",
        "t2,10002,charge,2026-10-03T14:00:00Z,2026-10-04,bad,59,941,USD,4242,po_1",
        "TOTAL,,,,,2000,118,1882,,,",
    )
    res = parse_file(data, "processor", cfg)
    assert len(res.rows) == 1 and res.rows_read == 2
    assert [e.row for e in res.errors] == [5]  # line numbers stay true across blank lines
    assert "amount_cents" in res.errors[0].reason
    assert any("totals row" in n for n in res.notes)
    assert any("blank line" in n for n in res.notes)


def test_missing_columns_fails_whole_file(cfg):
    header = PROC_HEADER.replace("amount_cents,", "")
    with pytest.raises(FileRejected) as exc:
        parse_file(csv_bytes(header, "t1,1,charge,2026-10-03T14:00:00Z,,59,941,USD,4242,po"), "processor", cfg)
    msg = str(exc.value)
    assert "Missing required column: amount_cents" in msg
    assert "Columns found: txn_id, merchant_ref, type" in msg


def test_bad_rows_reported_good_rows_kept(cfg):
    data = csv_bytes(TAX_HEADER, "10001,SalesInvoice,31/02/2026,NY,100.00,8.00,8.00,USD",
                     "10002,SalesInvoice,01/10/2026,NY,100.00,8.00,8.00,USD",
                     "10003,Bogus,01/10/2026,NY,abc,8.00,8.00,US")
    res = parse_file(data, "tax", cfg)
    assert len(res.rows) == 1
    assert res.errors[0].row == 2 and "bad Doc Date '31/02/2026' (expected DD/MM/YYYY)" in res.errors[0].reason
    assert res.errors[1].row == 4
    assert "unknown Doc Type 'Bogus'" in res.errors[1].reason and "Taxable Amount" in res.errors[1].reason


def test_luhn_detection():
    assert looks_like_card_number("4111111111111111")
    assert looks_like_card_number("4111 1111 1111 1111")
    assert not looks_like_card_number("4111111111111112")  # fails Luhn
    assert not looks_like_card_number("4242")
    assert not looks_like_card_number("123450")


def test_card_number_column_dropped(cfg):
    header = PROC_HEADER + ",card_number"
    data = csv_bytes(header, "t1,10001,charge,2026-10-03T14:00:00Z,2026-10-04,1000,59,941,USD,1111,po,4111111111111111",
                     "t2,10002,charge,2026-10-03T14:00:00Z,2026-10-04,1000,59,941,USD,55554444,po,")
    res = parse_file(data, "processor", cfg)
    assert res.dropped_columns == ["card_number"]
    assert all("card_number" not in r.source_fields for r in res.rows)
    assert res.rows[1].source_fields["card_last4"] == "4444"  # masked to last 4
    assert b"4111111111111111" not in res.cleaned_csv
    assert any("card numbers" in n for n in res.notes)


def test_card_numbers_in_required_column_reject_file(cfg):
    data = csv_bytes(PROC_HEADER, "4111111111111111,10001,charge,2026-10-03T14:00:00Z,,1000,59,941,USD,1111,po")
    with pytest.raises(FileRejected, match="txn_id"):
        parse_file(data, "processor", cfg)


def test_generated_messy_files_parse(generated, cfg):
    bom = (generated / "data/marketplace/marketplace_orders_2026-10-07.csv").read_bytes()
    assert bom.startswith(b"\xef\xbb\xbf")
    assert parse_file(bom, "marketplace", cfg).errors == []
    totals = parse_file((generated / "data/processor/processor_settlement_20261015.csv").read_bytes(), "processor", cfg)
    assert totals.errors == [] and any("totals row" in n for n in totals.notes)
    blanks = parse_file((generated / "data/tax/tax_vendor_export_2026-10-12.csv").read_bytes(), "tax", cfg)
    assert blanks.errors == [] and any("blank line" in n for n in blanks.notes)


def test_generated_broken_files(generated, cfg):
    with pytest.raises(FileRejected, match="amount_cents"):
        parse_file((generated / "broken/processor_settlement_20261016.csv").read_bytes(), "processor", cfg)
    res = parse_file((generated / "broken/tax_vendor_export_2026-10-18.csv").read_bytes(), "tax", cfg)
    assert len(res.errors) == 3 and len(res.rows) == res.rows_read - 3
