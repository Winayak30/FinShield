"""Atomic Hold State Machine enforcing valid transitions and audit logging."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.errors import AppError
from src.state.models import Hold, OutboxEvent, SecurityAuditEvent


class HoldStatus(StrEnum):
    PENDING = "PENDING"
    AWAITING_NOMINEE = "AWAITING_NOMINEE"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    UNFROZEN = "UNFROZEN"


VALID_TRANSITIONS: dict[HoldStatus, frozenset[HoldStatus]] = {
    HoldStatus.PENDING: frozenset(
        {HoldStatus.AWAITING_NOMINEE, HoldStatus.EXPIRED, HoldStatus.UNFROZEN}
    ),
    HoldStatus.AWAITING_NOMINEE: frozenset(
        {HoldStatus.APPROVED, HoldStatus.REJECTED, HoldStatus.EXPIRED, HoldStatus.UNFROZEN}
    ),
    HoldStatus.APPROVED: frozenset(),
    HoldStatus.REJECTED: frozenset({HoldStatus.UNFROZEN}),
    HoldStatus.EXPIRED: frozenset({HoldStatus.UNFROZEN}),
    HoldStatus.UNFROZEN: frozenset(),
}

TERMINAL_STATUSES: frozenset[HoldStatus] = frozenset({HoldStatus.APPROVED, HoldStatus.UNFROZEN})


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class HoldStateMachine:
    """Deterministic atomic conditional transitions for Hold records."""

    @staticmethod
    def validate_transition(current: HoldStatus, target: HoldStatus) -> None:
        if current == HoldStatus.EXPIRED and target != HoldStatus.UNFROZEN:
            raise AppError(410, "HOLD_EXPIRED", "Hold has expired and can no longer be resolved")
        allowed = VALID_TRANSITIONS.get(current, frozenset())
        if target not in allowed:
            raise AppError(
                409,
                "INVALID_STATE_TRANSITION",
                f"Cannot transition hold from {current.value} to {target.value}",
            )

    @classmethod
    async def transition(
        cls,
        session: AsyncSession,
        *,
        hold: Hold,
        target_status: HoldStatus,
        actor: str,
        reason: str = "",
        extra_detail: dict[str, Any] | None = None,
    ) -> Hold:
        """Perform an atomic conditional transition (`WHERE status = current`) and append audit."""
        current_status = HoldStatus(hold.status)
        now = datetime.now(UTC)

        # Fail closed if hold deadline has passed when resolving to APPROVED/REJECTED
        if (
            target_status in {HoldStatus.APPROVED, HoldStatus.REJECTED, HoldStatus.AWAITING_NOMINEE}
            and _as_utc(hold.expires_at) <= now
        ):
            await session.execute(
                update(Hold)
                .where(Hold.hold_id == hold.hold_id, Hold.status == hold.status)
                .values(status=HoldStatus.EXPIRED.value, resolved_at=now)
            )
            session.add(
                SecurityAuditEvent(
                    event_type="STATE_TRANSITION",
                    evaluation_id=hold.evaluation_id,
                    actor="expiry-guard",
                    detail_json={
                        "from_status": current_status.value,
                        "to_status": HoldStatus.EXPIRED.value,
                        "reason": "Hold expiry deadline elapsed",
                    },
                )
            )
            await session.commit()
            raise AppError(410, "HOLD_EXPIRED", "Hold has expired and cannot be resolved")

        cls.validate_transition(current_status, target_status)

        values: dict[str, Any] = {"status": target_status.value}
        if target_status in {
            HoldStatus.APPROVED,
            HoldStatus.REJECTED,
            HoldStatus.EXPIRED,
            HoldStatus.UNFROZEN,
        }:
            values["resolved_at"] = now

        result = await session.execute(
            update(Hold)
            .where(Hold.hold_id == hold.hold_id, Hold.status == current_status.value)
            .values(**values)
        )
        if result.rowcount == 0:
            raise AppError(
                409,
                "CONCURRENT_STATE_CONFLICT",
                f"Hold {hold.evaluation_id} changed state concurrently",
            )

        audit_detail = {
            "from_status": current_status.value,
            "to_status": target_status.value,
            "reason": reason,
            **(extra_detail or {}),
        }
        session.add(
            SecurityAuditEvent(
                event_type="STATE_TRANSITION",
                evaluation_id=hold.evaluation_id,
                actor=actor,
                detail_json=audit_detail,
            )
        )
        if target_status == HoldStatus.APPROVED:
            session.add(
                OutboxEvent(
                    aggregate_type="hold",
                    aggregate_id=hold.evaluation_id,
                    event_type="RELEASE_PAYMENT",
                    payload_json={
                        "hold_id": hold.hold_id,
                        "evaluation_id": hold.evaluation_id,
                        "actor": actor,
                    },
                )
            )
        await session.flush()
        hold.status = target_status.value
        if "resolved_at" in values:
            hold.resolved_at = values["resolved_at"]
        return hold

    @classmethod
    async def request_dual_analyst_unfreeze(
        cls,
        session: AsyncSession,
        *,
        hold: Hold,
        analyst_id: str,
        reason: str,
    ) -> tuple[Hold, bool]:
        """Two-step dual-analyst approval to transition a hold to UNFROZEN.

        Returns `(hold, completed)`.
        """
        current = HoldStatus(hold.status)
        cls.validate_transition(current, HoldStatus.UNFROZEN)

        if not hold.first_unfreeze_analyst_id:
            hold.first_unfreeze_analyst_id = analyst_id
            session.add(
                SecurityAuditEvent(
                    event_type="DUAL_ANALYST_UNFREEZE_FIRST",
                    evaluation_id=hold.evaluation_id,
                    actor=analyst_id,
                    detail_json={"reason": reason, "status": current.value},
                )
            )
            await session.flush()
            return hold, False

        if hold.first_unfreeze_analyst_id == analyst_id:
            raise AppError(
                409,
                "SECOND_ANALYST_REQUIRED",
                "Dual-analyst unfreeze requires a different second analyst",
            )

        hold.second_unfreeze_analyst_id = analyst_id
        await cls.transition(
            session,
            hold=hold,
            target_status=HoldStatus.UNFROZEN,
            actor=f"{hold.first_unfreeze_analyst_id}+{analyst_id}",
            reason=reason,
            extra_detail={
                "first_analyst_id": hold.first_unfreeze_analyst_id,
                "second_analyst_id": analyst_id,
            },
        )
        return hold, True
