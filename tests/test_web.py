import csv
import io
import re
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from recon.auth import hash_password
from recon.config import SOURCES, get_paths
from recon.db import init_db, make_engine, make_session_factory
from recon.importer import run_drop_folder
from recon.models import AuditLog, ReconException, User
from recon.web.app import create_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def site(tmp_path_factory, generated):
    root = tmp_path_factory.mktemp("web")
    (root / "config").mkdir()
    shutil.copy(ROOT / "config" / "sources.yaml", root / "config" / "sources.yaml")
    for s in SOURCES:
        (root / "inbox" / s).mkdir(parents=True)
        for f in (generated / "data" / s).glob("*.csv"):
            shutil.copy(f, root / "inbox" / s / f.name)
    engine = make_engine(f"sqlite:///{root / 'data' / 'web.db'}")
    init_db(engine)
    factory = make_session_factory(engine)
    s = factory()
    for email, role in (("finance@recon.local", "finance"), ("support@recon.local", "support")):
        h, salt = hash_password("pw-" + role)
        s.add(User(email=email, name=role, role=role, password_hash=h, salt=salt))
    s.commit()
    run_drop_folder(s, get_paths(root))
    s.close()
    app = create_app(factory, get_paths(root))
    yield app, factory, generated
    engine.dispose()


def client(site, role):
    c = TestClient(site[0])
    r = c.post("/login", data={"email": f"{role}@recon.local", "password": "pw-" + role}, follow_redirects=False)
    assert r.status_code == 303
    return c


def csrf_of(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def test_login_required_and_bad_password(site):
    c = TestClient(site[0])
    r = c.get("/dashboard", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    r = c.post("/login", data={"email": "finance@recon.local", "password": "nope"})
    assert r.status_code == 401 and "Wrong email or password" in r.text


def test_passwords_are_not_stored_in_plain_text(site):
    s = site[1]()
    u = s.query(User).filter_by(role="finance").one()
    assert "pw-finance" not in u.password_hash and len(u.password_hash) == 128


def test_finance_pages(site):
    c = client(site, "finance")
    for url in ("/dashboard", "/exceptions", "/lookup", "/imports", "/close", "/settings", "/audit",
                "/exceptions?type=chargeback&status=", "/dashboard?month=2026-10", "/close?month=2026-10"):
        assert c.get(url).status_code == 200, url
    dash = c.get("/dashboard").text
    assert "October 2026" in dash and "Estimated Finance hours saved" in dash and "Estimate only" in dash
    ex_id = site[1]().query(ReconException).filter_by(type="chargeback").first().id
    detail = c.get(f"/exceptions/{ex_id}").text
    assert "All three systems, side by side" in detail and "Payment processor" in detail


def test_support_is_read_only(site):
    c = client(site, "support")
    assert c.get("/dashboard").status_code == 200
    assert c.get("/lookup?q=B-38871").status_code == 200
    for url in ("/exceptions", "/imports", "/close", "/settings", "/audit", "/close/export.csv?month=2026-10"):
        assert c.get(url).status_code == 403, url
    html = c.get("/dashboard").text
    assert 'href="/exceptions"' not in html
    r = c.post("/exceptions/1", data={"csrf": csrf_of(html), "status": "resolved", "note": "x"})
    assert r.status_code == 403


def test_csrf_required(site):
    c = client(site, "finance")
    r = c.post("/exceptions/1", data={"csrf": "wrong", "status": "investigating"})
    assert r.status_code == 403


def test_exception_workflow_via_web(site):
    c = client(site, "finance")
    s = site[1]()
    ex = s.query(ReconException).filter_by(type="amount_mismatch_tax").first()
    token = csrf_of(c.get(f"/exceptions/{ex.id}").text)
    r = c.post(f"/exceptions/{ex.id}", data={"csrf": token, "status": "resolved", "note": ""})
    assert "A note is required" in r.text
    r = c.post(f"/exceptions/{ex.id}", data={"csrf": token, "status": "resolved", "note": "Vendor rate fixed",
                                             "assignee": "support@recon.local"})
    assert "Saved" in r.text
    s.expire_all()
    rows = s.query(AuditLog).filter_by(entity_id=str(ex.id), user="finance@recon.local").all()
    assert {r.field for r in rows} == {"status", "note", "assignee"}


def test_bulk_accept_rounding(site):
    c = client(site, "finance")
    html = c.get("/exceptions").text
    assert "Bulk-accept 5 rounding differences" in html
    r = c.post("/exceptions-bulk/accept-rounding", data={"csrf": csrf_of(html)})
    assert "Accepted 5 rounding differences" in r.text


def test_lookup_and_story(site):
    c = client(site, "support")
    key = list(csv.DictReader(open(site[2] / "answer_key.csv", encoding="utf-8")))
    refund = next(r["order_id"] for r in key if r["planted_case"] == "partial_refund_reflected")
    r = c.get(f"/lookup?q=ORD-{refund}")
    assert str(r.url).endswith(f"/orders/{refund}")
    assert "A partial refund of" in r.text and "the tax vendor recorded the matching return" in r.text
    assert "All three systems agree." in r.text
    missing = next(r["order_id"] for r in key if r["planted_case"] == "refund_missing_in_processor")
    page = c.get(f"/orders/{missing}").text
    assert "the processor has no matching record" in page and "Refund not reflected" in page
    ship = next(r["order_id"] for r in key if r["planted_case"] == "shipping_decrease_reflected")
    page = c.get(f"/orders/{ship}").text
    assert "Shipping was lowered by" in page and "The buyer was refunded" in page
    cb = next(r["order_id"] for r in key if r["planted_case"] == "chargeback_reversed")
    page = c.get(f"/orders/{cb}").text
    assert "which was reversed on" in page and "All three systems agree on the amounts" in page
    buyer = c.get(f"/orders/{refund}").text
    buyer_id = re.search(r'href="/lookup\?q=(B-\d+)"', buyer).group(1)
    assert refund in c.get(f"/lookup?q={buyer_id}").text


def test_upload_broken_files(site):
    c = client(site, "finance")
    token = csrf_of(c.get("/imports").text)
    broken = site[2] / "broken"
    r = c.post("/imports", data={"csrf": token, "source": ""},
               files=[("files", (p.name, p.read_bytes(), "text/csv")) for p in sorted(broken.glob("*.csv"))])
    assert "Missing required column: amount_cents" in r.text
    assert "Columns found: txn_id, merchant_ref" in r.text
    assert "3 rows rejected" in r.text and "bad Doc Date &#39;31/02/2026&#39;" in r.text


def test_exports(site):
    from openpyxl import load_workbook

    c = client(site, "finance")
    r = c.get("/close/export.csv?month=2026-10&part=orders")
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0][0] == "order_id" and len(rows) > 590
    r = c.get("/close/export.xlsx?month=2026-10")
    wb = load_workbook(io.BytesIO(r.content))
    assert wb.sheetnames == ["Summary", "Orders", "Exceptions"]
    summary = c.get("/close/export.csv?month=2026-10&part=summary").text
    assert "USD" in summary and "GBP" in summary and "EUR" in summary


def test_import_download(site):
    c = client(site, "finance")
    r = c.get("/imports/1/download")
    assert r.status_code == 200 and r.text.startswith("Order ID") or r.text.startswith("﻿Order ID")
