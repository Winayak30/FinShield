"""Initial FinShield PostgreSQL schema.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "payment_evaluations",
        sa.Column("evaluation_id", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=False),
        sa.Column("input_hash", sa.String(length=64), nullable=False),
        sa.Column("payer_vpa_hash", sa.String(length=64), nullable=False),
        sa.Column("payee_vpa_hash", sa.String(length=64), nullable=False),
        sa.Column("payer_vpa_masked", sa.String(length=128), nullable=False),
        sa.Column("payee_vpa_masked", sa.String(length=128), nullable=False),
        sa.Column("amount_paise", sa.BigInteger(), nullable=False),
        sa.Column("merchant_mcc", sa.String(length=16), nullable=True),
        sa.Column("risk_score", sa.Float(), nullable=False),
        sa.Column("verdict", sa.String(length=16), nullable=False),
        sa.Column("reasons_json", sa.JSON(), nullable=False),
        sa.Column("response_json", sa.JSON(), nullable=True),
        sa.Column("latency_ms", sa.Float(), nullable=False),
        sa.Column("fail_open_triggered", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("evaluation_id"),
    )
    op.create_index(
        "ix_payment_evaluations_evaluation_id", "payment_evaluations", ["evaluation_id"]
    )
    op.create_index(
        "ix_payment_evaluations_idempotency_key", "payment_evaluations", ["idempotency_key"]
    )
    op.create_index("ix_payment_evaluations_created_at", "payment_evaluations", ["created_at"])

    op.create_table(
        "holds",
        sa.Column("hold_id", sa.String(length=64), nullable=False),
        sa.Column("evaluation_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("mcc_category", sa.String(length=64), nullable=True),
        sa.Column("nominee_id", sa.String(length=64), nullable=True),
        sa.Column("resolution_token_hash", sa.String(length=64), nullable=True),
        sa.Column("otp_hash", sa.String(length=64), nullable=True),
        sa.Column("nominee_brief_json", sa.JSON(), nullable=True),
        sa.Column("tribunal_findings_json", sa.JSON(), nullable=True),
        sa.Column("first_unfreeze_analyst_id", sa.String(length=64), nullable=True),
        sa.Column("second_unfreeze_analyst_id", sa.String(length=64), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["evaluation_id"], ["payment_evaluations.evaluation_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("hold_id"),
        sa.UniqueConstraint("evaluation_id"),
    )
    op.create_index("ix_holds_evaluation_id", "holds", ["evaluation_id"])
    op.create_index("ix_holds_status", "holds", ["status"])
    op.create_index("ix_holds_created_at", "holds", ["created_at"])

    op.create_table(
        "outbox_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("aggregate_type", sa.String(length=32), nullable=False),
        sa.Column("aggregate_id", sa.String(length=64), nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_outbox_events_aggregate_id", "outbox_events", ["aggregate_id"])
    op.create_index("ix_outbox_events_status", "outbox_events", ["status"])
    op.create_index("ix_outbox_events_created_at", "outbox_events", ["created_at"])

    op.create_table(
        "security_audit_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("evaluation_id", sa.String(length=64), nullable=True),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("detail_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_security_audit_events_evaluation_id", "security_audit_events", ["evaluation_id"]
    )
    op.create_index("ix_security_audit_events_event_type", "security_audit_events", ["event_type"])
    op.create_index("ix_security_audit_events_created_at", "security_audit_events", ["created_at"])


def downgrade() -> None:
    op.drop_table("security_audit_events")
    op.drop_table("outbox_events")
    op.drop_table("holds")
    op.drop_table("payment_evaluations")
