from conftest import MKT_HEADER, PROC_HEADER, TAX_HEADER, csv_bytes

from recon.importer import import_bytes, run_drop_folder
from recon.models import ImportLog, Record, RecordHistory

ROW1 = "t1,10001,charge,2026-10-03T14:00:00Z,,1000,59,941,USD,4242,"
ROW1_SETTLED = "t1,10001,charge,2026-10-03T14:00:00Z,2026-10-04,1000,59,941,USD,4242,po_20261004"
ROW2 = "t2,10002,charge,2026-10-04T14:00:00Z,2026-10-05,2000,88,1912,USD,4242,po_20261005"


def imp(env, data, name, **kw):
    return import_bytes(env.session, data, name, "tester", paths=env.paths, reconcile=False, **kw)


def test_same_file_twice_does_nothing(env):
    data = csv_bytes(PROC_HEADER, ROW1, ROW2)
    first = imp(env, data, "processor_settlement_20261004.csv")
    assert first.status == "loaded" and first.loaded == 2
    second = imp(env, data, "processor_settlement_20261004.csv")
    assert second.status == "duplicate" and "This file was already imported as import #" in second.message
    assert env.session.query(Record).count() == 2


def test_overlapping_rows_and_versions(env):
    imp(env, csv_bytes(PROC_HEADER, ROW1), "processor_settlement_20261003.csv")
    res = imp(env, csv_bytes(PROC_HEADER, ROW1_SETTLED, ROW2), "processor_settlement_20261004.csv")
    assert (res.loaded, res.updated, res.unchanged) == (1, 1, 0)
    rec = env.session.query(Record).filter_by(source_record_id="t1").one()
    assert rec.version == 2 and rec.source_fields["payout_id"] == "po_20261004"
    hist = env.session.query(RecordHistory).filter_by(record_id=rec.id).one()
    assert hist.version == 1 and hist.source_fields["payout_id"] == ""
    res3 = imp(env, csv_bytes(PROC_HEADER, ROW2, "", ROW1_SETTLED), "processor_settlement_20261005.csv")
    assert (res3.loaded, res3.updated, res3.unchanged) == (0, 0, 2)
    assert env.session.query(Record).count() == 2


def test_marketplace_natural_key_ignores_number_format(env):
    a = csv_bytes(MKT_HEADER, "10001,REFUND,10/05/2026,M,x,B,S,(40.00),(0),(0),(5.00),(45.00),USD")
    b = csv_bytes(MKT_HEADER, "10001,REFUND,10/05/2026,M,x,B,S,-$40.00,$0,$0,-$5.00,-$45.00,USD")
    imp(env, a, "marketplace_orders_2026-10-05.csv")
    imp(env, b, "marketplace_orders_2026-10-06.csv")
    assert env.session.query(Record).filter_by(source="marketplace").count() == 1


def test_import_log_entry(env):
    res = imp(env, csv_bytes(TAX_HEADER, "10001,SalesInvoice,01/10/2026,NY,100.00,8.00,8.00,USD",
                             "10002,SalesInvoice,bad,NY,100.00,8.00,8.00,USD"), "tax_vendor_export_2026-10-01.csv")
    log = env.session.get(ImportLog, res.import_id)
    assert (log.source, log.rows_read, log.rows_loaded, log.rows_rejected, log.user) == ("tax", 2, 1, 1, "tester")
    assert len(log.sha256) == 64 and log.duration_ms >= 0
    assert log.errors == [{"row": 3, "reason": "bad Doc Date 'bad' (expected DD/MM/YYYY)"}]
    assert (env.root / log.stored_path).exists()


def test_row_errors_capped_at_50(env):
    rows = [f"1{i:04d},SalesInvoice,99/99/2026,NY,1.00,0.08,0.08,USD" for i in range(73)]
    res = imp(env, csv_bytes(TAX_HEADER, *rows), "tax_vendor_export_2026-10-01.csv")
    assert len(res.errors) == 50 and res.error_count == 73
    assert "... and 23 more row errors" in res.error_report()


def test_unknown_name_needs_override(env):
    data = csv_bytes(TAX_HEADER, "10001,SalesInvoice,01/10/2026,NY,100.00,8.00,8.00,USD")
    res = imp(env, data, "export.csv")
    assert res.status == "failed" and "Could not tell the source" in res.message
    res = imp(env, data, "export.csv", source="tax")
    assert res.status == "loaded" and res.loaded == 1


def test_drop_folder_archive_and_failed(env):
    inbox = env.paths.inbox
    (inbox / "processor" / "processor_settlement_20261004.csv").write_bytes(csv_bytes(PROC_HEADER, ROW1_SETTLED))
    (inbox / "processor" / "processor_settlement_20261005.csv").write_bytes(
        csv_bytes(PROC_HEADER.replace("amount_cents,", ""), "t9,1,charge,2026-10-03T14:00:00Z,,59,941,USD,4242,po"))
    (inbox / "tax" / "processor_settlement_20261006.csv").write_bytes(csv_bytes(PROC_HEADER, ROW2))
    (inbox / "tax" / "tax_vendor_export_2026-10-06.csv").write_bytes(
        csv_bytes(TAX_HEADER, "10001,SalesInvoice,06/10/2026,NY,100.00,8.00,8.00,USD"))
    results = run_drop_folder(env.session, env.paths, user="cron", reconcile=False)
    assert [r.status for r in results] == ["loaded", "failed", "failed", "loaded"]
    assert (env.paths.archive / "processor" / "processor_settlement_20261004.csv").exists()
    assert (env.paths.archive / "tax" / "tax_vendor_export_2026-10-06.csv").exists()
    err = (env.paths.failed / "processor" / "processor_settlement_20261005.csv.error.txt").read_text()
    assert "Missing required column: amount_cents" in err
    wrong = (env.paths.failed / "tax" / "processor_settlement_20261006.csv.error.txt").read_text()
    assert "Move it to inbox/processor/" in wrong
    assert [p for s in ("marketplace", "processor", "tax") for p in (inbox / s).iterdir()] == []
    assert env.session.query(ImportLog).count() == 4


def test_drop_folder_never_archives_card_numbers(env):
    data = csv_bytes(PROC_HEADER + ",pan", ROW2 + ",4111111111111111")
    (env.paths.inbox / "processor" / "processor_settlement_20261004.csv").write_bytes(data)
    run_drop_folder(env.session, env.paths, reconcile=False)
    archived = (env.paths.archive / "processor" / "processor_settlement_20261004.csv").read_bytes()
    assert b"4111111111111111" not in archived
    stored = env.session.query(ImportLog).one().stored_path
    assert b"4111111111111111" not in (env.root / stored).read_bytes()
