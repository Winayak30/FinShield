"""Async SQLAlchemy 2.0 ORM models for FinShield PostgreSQL 16 persistence."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class PaymentEvaluation(Base):
    __tablename__ = "payment_evaluations"

    evaluation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    input_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payer_vpa_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payee_vpa_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payer_vpa_masked: Mapped[str] = mapped_column(String(128), nullable=False)
    payee_vpa_masked: Mapped[str] = mapped_column(String(128), nullable=False)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    merchant_mcc: Mapped[str | None] = mapped_column(String(16), nullable=True)
    risk_score: Mapped[float] = mapped_column(Float, nullable=False)
    verdict: Mapped[str] = mapped_column(String(16), nullable=False)
    reasons_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    response_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    latency_ms: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    fail_open_triggered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    __table_args__ = (
        Index("ix_payment_evaluations_evaluation_id", "evaluation_id"),
        Index("ix_payment_evaluations_idempotency_key", "idempotency_key"),
        Index("ix_payment_evaluations_created_at", "created_at"),
    )


class Hold(Base):
    __tablename__ = "holds"

    hold_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    evaluation_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("payment_evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    mcc_category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    nominee_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    resolution_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    otp_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    nominee_brief_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    tribunal_findings_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    first_unfreeze_analyst_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    second_unfreeze_analyst_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    __table_args__ = (
        Index("ix_holds_evaluation_id", "evaluation_id"),
        Index("ix_holds_status", "status"),
        Index("ix_holds_created_at", "created_at"),
    )


class OutboxEvent(Base):
    __tablename__ = "outbox_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    aggregate_type: Mapped[str] = mapped_column(String(32), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="PENDING")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_outbox_events_aggregate_id", "aggregate_id"),
        Index("ix_outbox_events_status", "status"),
        Index("ix_outbox_events_created_at", "created_at"),
    )


class SecurityAuditEvent(Base):
    __tablename__ = "security_audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    evaluation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    detail_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    __table_args__ = (
        Index("ix_security_audit_events_evaluation_id", "evaluation_id"),
        Index("ix_security_audit_events_event_type", "event_type"),
        Index("ix_security_audit_events_created_at", "created_at"),
    )
