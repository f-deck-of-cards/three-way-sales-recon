from __future__ import annotations

import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from recon.config import SOURCES, get_paths, load_sources  # noqa: E402
from recon.db import init_db, make_engine, make_session_factory  # noqa: E402

MKT_HEADER = ("Order ID,Event,Event Date,Marketplace,Lot Title,Buyer ID,Seller ID,Hammer Price,Buyer Premium,"
              "Shipping,Sales Tax,Total,Currency")
PROC_HEADER = "txn_id,merchant_ref,type,created_at,settled_on,amount_cents,fee_cents,net_cents,currency,card_last4,payout_id"
TAX_HEADER = "Document Code,Doc Type,Doc Date,Jurisdiction,Taxable Amount,Tax Calculated,Tax Withheld,Currency"


def csv_bytes(header: str, *rows: str, bom: bool = False) -> bytes:
    text = "\r\n".join([header, *rows]) + "\r\n"
    return (b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8")


@pytest.fixture
def cfg():
    return load_sources(ROOT / "config" / "sources.yaml")


@pytest.fixture
def env(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copy(ROOT / "config" / "sources.yaml", tmp_path / "config" / "sources.yaml")
    for s in SOURCES:
        (tmp_path / "inbox" / s).mkdir(parents=True)
    paths = get_paths(tmp_path)
    engine = make_engine(f"sqlite:///{tmp_path / 'data' / 'test.db'}")
    init_db(engine)
    session = make_session_factory(engine)()
    yield SimpleNamespace(paths=paths, session=session, engine=engine, root=tmp_path)
    session.close()
    engine.dispose()


@pytest.fixture(scope="session")
def generated(tmp_path_factory):
    """Generate the synthetic month once per test session into a temp folder."""
    from generate_data import generate

    out = tmp_path_factory.mktemp("generated")
    generate(out)
    return out
