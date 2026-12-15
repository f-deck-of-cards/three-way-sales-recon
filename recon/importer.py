"""Import one file (upload or drop folder): validate, upsert by natural key, log, reconcile."""

from __future__ import annotations

import hashlib
import shutil
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from recon.config import SOURCES, Paths, get_paths, load_sources
from recon.models import ImportLog, Record, RecordHistory, utcnow
from recon.parsing import MAX_REPORTED_ERRORS, FileRejected, detect_source, parse_file


@dataclass
class ImportResult:
    import_id: int
    file_name: str
    source: str | None
    status: str  # loaded | duplicate | failed
    message: str
    rows_read: int = 0
    loaded: int = 0
    updated: int = 0
    unchanged: int = 0
    rejected: int = 0
    errors: list = field(default_factory=list)
    error_count: int = 0
    notes: list = field(default_factory=list)
    duration_ms: int = 0
    affected_orders: set = field(default_factory=set)
    cleaned_bytes: bytes | None = None

    def summary_line(self) -> str:
        if self.status == "loaded":
            return (f"[{self.source}] {self.file_name}: read {self.rows_read}, new {self.loaded}, "
                    f"updated {self.updated}, unchanged {self.unchanged}, rejected {self.rejected} "
                    f"({self.duration_ms} ms)")
        return f"[{self.source or '?'}] {self.file_name}: {self.status.upper()} - {self.message}"

    def error_report(self) -> str:
        lines = [f"File: {self.file_name}", f"Status: {self.status}", self.message, ""]
        for e in self.errors:
            lines.append(f"Row {e['row']}: {e['reason']}")
        if self.error_count > len(self.errors):
            lines.append(f"... and {self.error_count - len(self.errors)} more row errors")
        return "\n".join(lines) + "\n"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _store(paths: Paths, digest: str, file_name: str, data: bytes) -> str:
    paths.stored_files.mkdir(parents=True, exist_ok=True)
    target = paths.stored_files / f"{digest[:16]}_{Path(file_name).name}"
    if not target.exists():
        target.write_bytes(data)
    return str(target.relative_to(paths.root))


def import_bytes(session: Session, data: bytes, file_name: str, user: str, source: str | None = None,
                 via: str = "upload", paths: Paths | None = None, reconcile: bool = True,
                 sources_cfg: dict | None = None) -> ImportResult:
    """Import one file's bytes. Commits on success; always writes an import log entry."""
    paths = paths or get_paths()
    sources_cfg = sources_cfg or load_sources(paths.sources_yaml)
    started = time.perf_counter()
    digest = sha256(data)
    file_name = Path(file_name).name

    def finish(status: str, message: str, **kw) -> ImportResult:
        res = ImportResult(import_id=0, file_name=file_name, source=source, status=status, message=message, **kw)
        res.duration_ms = int((time.perf_counter() - started) * 1000)
        return res

    detected = detect_source(file_name, sources_cfg)
    if source is None:
        if detected is None:
            patterns = "; ".join(f"{k}: {v['file_pattern']}" for k, v in sources_cfg["sources"].items())
            res = finish("failed", f"Could not tell the source from the file name '{file_name}'. "
                                   f"Expected one of these name patterns ({patterns}), or pick the source manually.")
            return _log(session, res, digest, user, via, _store(paths, digest, file_name, data))
        source = detected[0]
    elif source not in SOURCES:
        res = finish("failed", f"Unknown source '{source}'.")
        return _log(session, res, digest, user, via, None)

    previous = session.scalars(
        select(ImportLog).where(ImportLog.sha256 == digest, ImportLog.status == "loaded").order_by(ImportLog.id)
    ).first()
    if previous is not None:
        same = "This file was" if previous.file_name == file_name else "A file with identical contents was"
        res = finish("duplicate", f"{same} already imported as import #{previous.id} ({previous.file_name}, "
                                  f"{previous.started_at:%Y-%m-%d %H:%M} UTC). Nothing was changed.")
        return _log(session, res, digest, user, via, previous.stored_path)

    try:
        parsed = parse_file(data, source, sources_cfg)
    except FileRejected as exc:
        res = finish("failed", str(exc))
        return _log(session, res, digest, user, via, _store(paths, digest, file_name, data))

    stored = _store(paths, digest, file_name, parsed.cleaned_csv or data)
    log = ImportLog(file_name=file_name, source=source, sha256=digest, status="loaded", user=user, via=via,
                    stored_path=stored, file_date=_file_date(file_name, source, sources_cfg))
    session.add(log)
    session.flush()

    loaded = updated = unchanged = 0
    affected: set[str] = set()
    keys = [r.source_record_id for r in parsed.rows]
    existing: dict[str, Record] = {}
    for chunk_start in range(0, len(keys), 500):
        chunk = keys[chunk_start:chunk_start + 500]
        for rec in session.scalars(select(Record).where(Record.source == source, Record.source_record_id.in_(chunk))):
            existing[rec.source_record_id] = rec

    for row in parsed.rows:
        h = row.content_hash()
        rec = existing.get(row.source_record_id)
        if rec is None:
            rec = Record(
                order_id=row.order_id, source=source, source_record_id=row.source_record_id, raw_ref=row.raw_ref,
                event_type=row.event_type, raw_event=row.raw_event, event_date=row.event_date, amount=row.amount,
                tax_amount=row.tax_amount, fee_amount=row.fee_amount, currency=row.currency,
                marketplace=row.marketplace, buyer_id=row.buyer_id, seller_id=row.seller_id, import_id=log.id,
                source_fields=row.source_fields, content_hash=h, version=1,
            )
            session.add(rec)
            existing[row.source_record_id] = rec
            loaded += 1
            affected.add(row.order_id)
        elif rec.content_hash == h:
            unchanged += 1
        else:
            if rec.id is None:
                session.flush()
            session.add(RecordHistory(
                record_id=rec.id, version=rec.version, import_id=rec.import_id, event_date=rec.event_date,
                amount=rec.amount, tax_amount=rec.tax_amount, fee_amount=rec.fee_amount, currency=rec.currency,
                source_fields=rec.source_fields, replaced_by_import_id=log.id,
            ))
            affected.update({rec.order_id, row.order_id})
            rec.order_id, rec.raw_ref, rec.event_type, rec.raw_event = row.order_id, row.raw_ref, row.event_type, row.raw_event
            rec.event_date, rec.amount, rec.tax_amount, rec.fee_amount = row.event_date, row.amount, row.tax_amount, row.fee_amount
            rec.currency, rec.marketplace, rec.buyer_id, rec.seller_id = row.currency, row.marketplace, row.buyer_id, row.seller_id
            rec.source_fields, rec.content_hash, rec.import_id = row.source_fields, h, log.id
            rec.version += 1
            rec.updated_at = utcnow()
            updated += 1
    session.flush()

    errors = [e.as_dict() for e in parsed.errors[:MAX_REPORTED_ERRORS]]
    res = finish("loaded", "", rows_read=parsed.rows_read, loaded=loaded, updated=updated, unchanged=unchanged,
                 rejected=parsed.rejected, errors=errors, error_count=parsed.rejected, notes=parsed.notes,
                 affected_orders=affected, cleaned_bytes=parsed.cleaned_csv)
    parts = [f"Loaded {loaded} new, {updated} updated, {unchanged} unchanged"]
    if parsed.rejected:
        parts.append(f"{parsed.rejected} row{'s' if parsed.rejected > 1 else ''} rejected")
    res.message = "; ".join(parts) + "."

    if reconcile:
        from recon.service import reconcile_after_import

        res.affected_orders = reconcile_after_import(session, affected)
    res.duration_ms = int((time.perf_counter() - started) * 1000)
    log.rows_read, log.rows_loaded, log.rows_updated = res.rows_read, loaded, updated
    log.rows_unchanged, log.rows_rejected, log.errors, log.error_count = unchanged, parsed.rejected, errors, parsed.rejected
    log.notes, log.message, log.duration_ms = parsed.notes, res.message, res.duration_ms
    log.orders_affected = len(res.affected_orders)
    session.commit()
    res.import_id = log.id
    return res


def _file_date(file_name: str, source: str | None, sources_cfg: dict | None = None) -> date | None:
    det = detect_source(file_name, sources_cfg or load_sources())
    return det[1] if det and det[0] == source else None


def _log(session: Session, res: ImportResult, digest: str, user: str, via: str, stored: str | None) -> ImportResult:
    log = ImportLog(file_name=res.file_name, source=res.source, sha256=digest, status=res.status, user=user, via=via,
                    file_date=_file_date(res.file_name, res.source) if res.status == "duplicate" else None,
                    message=res.message, duration_ms=res.duration_ms, stored_path=stored,
                    errors=res.errors, error_count=res.error_count, notes=res.notes)
    session.add(log)
    session.commit()
    res.import_id = log.id
    return res


# ---------------------------------------------------------------- drop folder

def _file_sort_key(path: Path, sources_cfg: dict):
    det = detect_source(path.name, sources_cfg)
    day = det[1] if det and det[1] else date.max
    return (day, SOURCES.index(path.parent.name) if path.parent.name in SOURCES else 9, path.name)


def _unique_target(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    n = 1
    while target.exists():
        target = folder / f"{Path(name).stem}.{n}{Path(name).suffix}"
        n += 1
    return target


def run_drop_folder(session: Session, paths: Paths | None = None, user: str = "drop-folder",
                    reconcile: bool = True) -> list[ImportResult]:
    """Process inbox/<source>/*: success -> archive/<source>/, failure -> failed/<source>/ + .error.txt."""
    paths = paths or get_paths()
    sources_cfg = load_sources(paths.sources_yaml)
    files = [p for s in SOURCES for p in (paths.inbox / s).glob("*")
             if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".error.txt")]
    files.sort(key=lambda p: _file_sort_key(p, sources_cfg))
    results = []
    for path in files:
        folder_source = path.parent.name
        data = path.read_bytes()
        detected = detect_source(path.name, sources_cfg)
        if detected and detected[0] != folder_source:
            res = ImportResult(0, path.name, folder_source, "failed",
                               f"The file name looks like a {detected[0]} export but it is in inbox/{folder_source}/. "
                               f"Move it to inbox/{detected[0]}/.")
            _log(session, res, sha256(data), user, "drop_folder", _store(paths, sha256(data), path.name, data))
        else:
            res = import_bytes(session, data, path.name, user, source=folder_source, via="drop_folder",
                               paths=paths, reconcile=reconcile, sources_cfg=sources_cfg)
        if res.status == "failed":
            target = _unique_target(paths.failed / folder_source, path.name)
            shutil.move(str(path), target)
            target.with_name(target.name + ".error.txt").write_text(res.error_report(), encoding="utf-8")
        else:
            target = _unique_target(paths.archive / folder_source, path.name)
            if res.cleaned_bytes is not None:  # never archive card numbers
                target.write_bytes(res.cleaned_bytes)
                path.unlink()
            else:
                shutil.move(str(path), target)
        results.append(res)
    return results
