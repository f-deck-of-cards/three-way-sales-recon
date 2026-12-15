"""ORM tables."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from recon.db import Base, Money


def utcnow() -> datetime:
    from datetime import UTC

    return datetime.now(UTC).replace(tzinfo=None)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))  # finance | support
    password_hash: Mapped[str] = mapped_column(String(200))
    salt: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ImportLog(Base):
    __tablename__ = "imports"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_name: Mapped[str] = mapped_column(String(300))
    source: Mapped[str | None] = mapped_column(String(20))
    file_date: Mapped[date | None] = mapped_column(Date)  # export date from the file name
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(20))  # loaded | duplicate | failed
    rows_read: Mapped[int] = mapped_column(Integer, default=0)
    rows_loaded: Mapped[int] = mapped_column(Integer, default=0)
    rows_updated: Mapped[int] = mapped_column(Integer, default=0)
    rows_unchanged: Mapped[int] = mapped_column(Integer, default=0)
    rows_rejected: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    user: Mapped[str] = mapped_column(String(200))
    via: Mapped[str] = mapped_column(String(20), default="upload")  # upload | drop_folder | test
    message: Mapped[str] = mapped_column(Text, default="")
    errors: Mapped[list] = mapped_column(JSON, default=list)  # first 50 row errors
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    notes: Mapped[list] = mapped_column(JSON, default=list)
    stored_path: Mapped[str | None] = mapped_column(String(500))
    orders_affected: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Record(Base):
    """One row from one source file, normalized to the canonical schema."""

    __tablename__ = "records"
    __table_args__ = (UniqueConstraint("source", "source_record_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str] = mapped_column(String(80), index=True)
    source: Mapped[str] = mapped_column(String(20))
    source_record_id: Mapped[str] = mapped_column(String(300))
    raw_ref: Mapped[str] = mapped_column(String(120), default="")
    event_type: Mapped[str] = mapped_column(String(40))
    raw_event: Mapped[str] = mapped_column(String(40))
    event_date: Mapped[date] = mapped_column(Date, index=True)
    amount: Mapped[Decimal] = mapped_column(Money)
    tax_amount: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    fee_amount: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    currency: Mapped[str] = mapped_column(String(3))
    marketplace: Mapped[str | None] = mapped_column(String(80))
    buyer_id: Mapped[str | None] = mapped_column(String(80), index=True)
    seller_id: Mapped[str | None] = mapped_column(String(80), index=True)
    matched_order_id: Mapped[str | None] = mapped_column(String(80), index=True)
    import_id: Mapped[int] = mapped_column(ForeignKey("imports.id"))
    source_fields: Mapped[dict] = mapped_column(JSON)
    content_hash: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RecordHistory(Base):
    """Previous versions of a record, kept when a later file changes it."""

    __tablename__ = "record_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    record_id: Mapped[int] = mapped_column(ForeignKey("records.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    import_id: Mapped[int] = mapped_column(Integer)
    event_date: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Money)
    tax_amount: Mapped[Decimal] = mapped_column(Money)
    fee_amount: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(String(3))
    source_fields: Mapped[dict] = mapped_column(JSON)
    replaced_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    replaced_by_import_id: Mapped[int] = mapped_column(Integer)


class OrderResult(Base):
    """Latest reconciliation result per order."""

    __tablename__ = "order_results"
    order_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    status: Mapped[str] = mapped_column(String(40), index=True)
    detail: Mapped[str] = mapped_column(String(80), default="")
    month: Mapped[str] = mapped_column(String(7), index=True)
    first_date: Mapped[date] = mapped_column(Date)
    marketplace: Mapped[str | None] = mapped_column(String(80))
    currency: Mapped[str] = mapped_column(String(3))
    buyer_id: Mapped[str | None] = mapped_column(String(80), index=True)
    seller_id: Mapped[str | None] = mapped_column(String(80), index=True)
    mkt_net: Mapped[Decimal] = mapped_column(Money)
    mkt_tax: Mapped[Decimal] = mapped_column(Money)
    proc_net: Mapped[Decimal] = mapped_column(Money)
    proc_fees: Mapped[Decimal] = mapped_column(Money)
    tax_net: Mapped[Decimal] = mapped_column(Money)
    payment_diff: Mapped[Decimal] = mapped_column(Money)
    tax_diff: Mapped[Decimal] = mapped_column(Money)
    explanation: Mapped[str] = mapped_column(Text, default="")
    findings: Mapped[list] = mapped_column(JSON, default=list)
    pending: Mapped[bool] = mapped_column(Boolean, default=False, index=True)  # awaiting another source's data
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ReconException(Base):
    __tablename__ = "exceptions"
    __table_args__ = (UniqueConstraint("order_id", "type"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str] = mapped_column(String(80), index=True)
    type: Mapped[str] = mapped_column(String(40), index=True)
    reason_code: Mapped[str] = mapped_column(String(40))
    detail: Mapped[str] = mapped_column(String(80), default="")
    explanation: Mapped[str] = mapped_column(Text)
    difference: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(String(3))
    marketplace: Mapped[str | None] = mapped_column(String(80))
    month: Mapped[str] = mapped_column(String(7), index=True)
    since_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="open")
    assignee: Mapped[str | None] = mapped_column(String(200))
    note: Mapped[str] = mapped_column(Text, default="")
    resolved_by: Mapped[str | None] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, default=True)  # engine still sees it
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    user: Mapped[str] = mapped_column(String(200))
    entity: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[str] = mapped_column(String(80), index=True)
    field: Mapped[str] = mapped_column(String(40))
    old_value: Mapped[str | None] = mapped_column(Text)
    new_value: Mapped[str | None] = mapped_column(Text)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))
