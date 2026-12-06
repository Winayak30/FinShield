"""Boundary protocols connecting the Tribunal to HoldService, Persistence, and Telemetry."""

from dataclasses import dataclass
from typing import Any, Protocol

from src.tribunal.state import FastPathSnapshot, InvestigationState, NomineeBrief


@dataclass(frozen=True)
class HoldTransitionResult:
    """Result of an atomic conditional hold state transition."""

    applied: bool
    current_state: str
    reason: str = ""


@dataclass(frozen=True)
class InvestigationRecord:
    """Persisted investigation metadata for idempotency and observability."""

    investigation_id: str
    hold_id: str
    evaluation_id: str
    status: str
    final_risk: float | None
    state_snapshot: dict[str, Any]
    token_usage: dict[str, int]
    cost_usd: float
    duration_ms: float


class HoldContextLoader(Protocol):
    """Reads fast-path evaluation + hold context for load_context node."""

    async def load_hold_context(self, hold_id: str) -> tuple[str, FastPathSnapshot]:
        """Return (evaluation_id, FastPathSnapshot) for the given hold_id."""
        ...


class HoldServicePort(Protocol):
    """Hold state machine port (Section 8). Tribunal acts only as 'tribunal-worker'."""

    async def transition_to_awaiting_nominee(
        self,
        *,
        hold_id: str,
        actor: str,
        brief: NomineeBrief,
        final_risk: float,
    ) -> HoldTransitionResult:
        """Atomically transition PENDING -> AWAITING_NOMINEE (WHERE state = 'PENDING')."""
        ...

    async def create_analyst_escalation_task(
        self,
        *,
        hold_id: str,
        investigation_id: str,
        reason: str,
        final_risk: float,
    ) -> None:
        """Flag an escalated investigation in the analyst console while hold stays in place."""
        ...

    async def notify_nominee_and_emit_sse(
        self,
        *,
        hold_id: str,
        evaluation_id: str,
        brief: NomineeBrief,
    ) -> None:
        """Send nominee notification and emit SSE event."""
        ...


class InvestigationRepository(Protocol):
    """Persistence port for investigations(hold_id) idempotency and audit snapshots."""

    async def get_by_hold_id(self, hold_id: str) -> InvestigationRecord | None: ...

    async def save_investigation(self, record: InvestigationRecord) -> None: ...
