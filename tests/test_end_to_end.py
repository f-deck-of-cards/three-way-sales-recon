"""Import every generated file, reconcile, and compare with answer_key.csv.

Reports precision and recall per status; fails unless every one is 100%.
"""

from __future__ import annotations

import csv
import filecmp
import shutil
from collections import Counter
from pathlib import Path

import pytest

from recon.config import SOURCES
from recon.importer import run_drop_folder
from recon.models import AuditLog, ImportLog, OrderResult, ReconException, Record, RecordHistory
from recon.service import reconcile_all

ROOT = Path(__file__).resolve().parent.parent


def load_month(env, generated):
    for s in SOURCES:
        for f in (generated / "data" / s).glob("*.csv"):
            shutil.copy(f, env.paths.inbox / s / f.name)
    return run_drop_folder(env.session, env.paths, user="e2e")


def counts(session):
    return {m.__name__: session.query(m).count()
            for m in (Record, RecordHistory, OrderResult, ReconException, AuditLog)}


def precision_recall(expected: dict[str, str], actual: dict[str, str]):
    labels = sorted(set(expected.values()) | set(actual.values()))
    report = {}
    for lab in labels:
        tp = sum(1 for k in expected if expected[k] == lab and actual.get(k) == lab)
        fp = sum(1 for k in actual if actual[k] == lab and expected.get(k) != lab)
        fn = sum(1 for k in expected if expected[k] == lab and actual.get(k) != lab)
        precision = tp / (tp + fp) if tp + fp else 1.0
        recall = tp / (tp + fn) if tp + fn else 1.0
        report[lab] = (tp, fp, fn, precision, recall)
    return report


@pytest.fixture(scope="module")
def month(tmp_path_factory, generated):
    from types import SimpleNamespace

    from recon.config import get_paths
    from recon.db import init_db, make_engine, make_session_factory

    root = tmp_path_factory.mktemp("e2e")
    (root / "config").mkdir()
    shutil.copy(ROOT / "config" / "sources.yaml", root / "config" / "sources.yaml")
    for s in SOURCES:
        (root / "inbox" / s).mkdir(parents=True)
    engine = make_engine(f"sqlite:///{root / 'data' / 'e2e.db'}")
    init_db(engine)
    env = SimpleNamespace(paths=get_paths(root), session=make_session_factory(engine)(), root=root)
    results = load_month(env, generated)
    yield env, results
    env.session.close()
    engine.dispose()


def test_all_files_import_cleanly(month, generated):
    env, results = month
    assert len(results) == 102
    # Header-only daily files (no activity that day) are byte-identical, so later ones are duplicates.
    seen, expected = set(), []
    for r in results:
        data = (generated / "data" / r.source / r.file_name).read_bytes()
        expected.append("duplicate" if data in seen else "loaded")
        seen.add(data)
    assert [r.status for r in results] == expected
    assert expected.count("duplicate") <= 4
    assert sum(r.rejected for r in results) == 0
    assert sum(r.updated for r in results) > 0  # pending processor rows came back settled
    assert sum(r.unchanged for r in results) > 0  # overlapping daily exports


def test_matches_answer_key(month, generated, capsys):
    env, _ = month
    with open(generated / "answer_key.csv", newline="", encoding="utf-8") as fh:
        key = list(csv.DictReader(fh))
    expected = {r["order_id"]: r["expected_status"] for r in key}
    results = {r.order_id: r for r in env.session.query(OrderResult)}
    actual = {oid: r.status for oid, r in results.items()}

    report = precision_recall(expected, actual)
    with capsys.disabled():
        print("\n\nEnd-to-end reconciliation vs answer_key.csv")
        print(f"{'status':34} {'expected':>8} {'TP':>5} {'FP':>4} {'FN':>4} {'precision':>10} {'recall':>8}")
        exp_counts = Counter(expected.values())
        for lab, (tp, fp, fn, p, r) in report.items():
            print(f"{lab:34} {exp_counts.get(lab, 0):8d} {tp:5d} {fp:4d} {fn:4d} {p:10.1%} {r:8.1%}")
        print(f"orders in answer key: {len(expected)}, orders reconciled by engine: {len(actual)}\n")

    wrong = {k: (expected.get(k), actual.get(k)) for k in set(expected) | set(actual) if expected.get(k) != actual.get(k)}
    assert wrong == {}
    assert all(p == 1.0 and r == 1.0 for (_, _, _, p, r) in report.values())

    # Which system is missing the refund / shipping change, and which leg is late, must match too.
    for row in key:
        if row["expected_detail"]:
            assert results[row["order_id"]].detail == row["expected_detail"], row
    # The 1-cent differences reconcile but are flagged for bulk acceptance.
    rounding = {e.order_id for e in env.session.query(ReconException).filter_by(type="rounding_within_tolerance")}
    assert rounding == {r["order_id"] for r in key if r["rounding_within_tolerance"] == "yes"}


def test_exceptions_match_statuses(month):
    env, _ = month
    # Continuous reconciliation waits for each system's data, so no exception was raised and then
    # cleared again just because one file of the day arrived before another.
    assert env.session.query(ReconException).filter_by(resolved_by="system").count() == 0
    assert env.session.query(OrderResult).filter_by(pending=True).count() == 0
    for res in env.session.query(OrderResult):
        active = {e.type for e in env.session.query(ReconException).filter_by(order_id=res.order_id, active=True)}
        active.discard("rounding_within_tolerance")
        assert active == (set() if res.status == "reconciled" else {res.status})
        if res.status != "reconciled":
            ex = env.session.query(ReconException).filter_by(order_id=res.order_id, type=res.status).one()
            assert ex.explanation and ex.reason_code


def test_incremental_equals_full_rerun(month):
    env, _ = month
    before = {r.order_id: (r.status, r.detail, r.payment_diff, r.tax_diff) for r in env.session.query(OrderResult)}
    reconcile_all(env.session)
    env.session.commit()
    after = {r.order_id: (r.status, r.detail, r.payment_diff, r.tax_diff) for r in env.session.query(OrderResult)}
    assert before == after


def test_import_everything_twice_changes_nothing(month, generated):
    env, _ = month
    before = counts(env.session)
    dup_before = env.session.query(ImportLog).filter_by(status="duplicate").count()
    results = load_month(env, generated)
    assert all(r.status == "duplicate" for r in results)
    assert counts(env.session) == before
    assert env.session.query(ImportLog).filter_by(status="duplicate").count() == dup_before + len(results)


def test_generator_is_reproducible_and_samples_are_current(generated):
    cmp = filecmp.dircmp(generated / "data", ROOT / "samples" / "data", ignore=filecmp.DEFAULT_IGNORES + [".DS_Store"])
    stack = [cmp]
    while stack:
        c = stack.pop()
        assert not c.left_only and not c.right_only and not c.diff_files, (c.left, c.diff_files)
        stack.extend(c.subdirs.values())
    assert filecmp.cmp(generated / "answer_key.csv", ROOT / "samples" / "answer_key.csv", shallow=False)
