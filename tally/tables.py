"""Persistence schema. The invariants that matter for money are enforced by Postgres, not
only by application code: an item can sit in at most one match per leg, amounts are positive
integers, and the same file can never be ingested twice."""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class SourceFile(Base):
    __tablename__ = "source_files"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(16))
    filename: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    rows: Mapped[int] = mapped_column(Integer)
    new_rows: Mapped[int] = mapped_column(Integer)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ItemRow(Base):
    __tablename__ = "items"
    id: Mapped[str] = mapped_column(String(128), primary_key=True)  # source-scoped natural key
    source: Mapped[str] = mapped_column(String(16))
    file_id: Mapped[int] = mapped_column(ForeignKey("source_files.id"))
    amount: Mapped[int] = mapped_column(BigInteger)
    fee: Mapped[int] = mapped_column(BigInteger, server_default="0")
    currency: Mapped[str] = mapped_column(String(3))
    direction: Mapped[str] = mapped_column(String(4))
    value_date: Mapped[date] = mapped_column(Date)
    reference: Mapped[str | None] = mapped_column(String(128))
    narration: Mapped[str] = mapped_column(Text, server_default="")
    group_key: Mapped[str | None] = mapped_column(String(128))
    channel: Mapped[str] = mapped_column(String(8))
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("fee >= 0", name="fee_non_negative"),
        CheckConstraint("direction IN ('CRDT', 'DBIT')", name="direction_valid"),
        Index("ix_items_source_date", "source", "value_date"),
    )


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(primary_key=True)
    as_of: Mapped[date] = mapped_column(Date)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    stats: Mapped[dict] = mapped_column(JSONB, server_default="{}")


class MatchRow(Base):
    __tablename__ = "matches"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"))
    leg: Mapped[str] = mapped_column(String(16))
    rule: Mapped[str] = mapped_column(String(32))
    score: Mapped[float] = mapped_column(Float)
    explanation: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    created_by: Mapped[str] = mapped_column(String(64), server_default="engine")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MatchItem(Base):
    __tablename__ = "match_items"
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), primary_key=True)
    leg: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(5))
    # The core invariant: no item is ever counted as reconciled twice on the same leg.
    __table_args__ = (UniqueConstraint("item_id", "leg", name="uq_item_matched_once_per_leg"),)


class BreakRow(Base):
    __tablename__ = "breaks"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id"))
    kind: Mapped[str] = mapped_column(String(32))
    fingerprint: Mapped[str] = mapped_column(String(64))  # kind + sorted item ids, stable across runs
    status: Mapped[str] = mapped_column(String(16), server_default="open")
    amount: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    detail: Mapped[dict] = mapped_column(JSONB, server_default="{}")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution: Mapped[str | None] = mapped_column(String(32))
    resolved_by: Mapped[str | None] = mapped_column(String(64))
    requested_by: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(Text)
    __table_args__ = (
        CheckConstraint("status IN ('open', 'pending_approval', 'resolved')", name="status_valid"),
        # One open break per problem: re-running reconciliation must not duplicate the queue.
        Index("uq_open_break", "fingerprint", unique=True, postgresql_where=text("status <> 'resolved'")),
        Index("ix_breaks_status_kind", "status", "kind"),
    )


class BreakItem(Base):
    __tablename__ = "break_items"
    break_id: Mapped[int] = mapped_column(ForeignKey("breaks.id", ondelete="CASCADE"), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), primary_key=True, index=True)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(32))
    entity: Mapped[str] = mapped_column(String(16))
    entity_id: Mapped[str] = mapped_column(String(64))
    detail: Mapped[dict] = mapped_column(JSONB, server_default="{}")
