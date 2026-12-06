"""Finalize node: persists investigation and performs atomic PENDING -> AWAITING_NOMINEE."""

from src.tribunal.protocols import HoldServicePort, InvestigationRecord, InvestigationRepository
from src.tribunal.state import InvestigationState


async def finalize_node(
    state: InvestigationState,
    *,
    hold_service: HoldServicePort | None = None,
    repo: InvestigationRepository | None = None,
    token_usage: dict[str, int] | None = None,
    cost_usd: float = 0.0,
    duration_ms: float = 0.0,
) -> dict[str, object]:
    """Persist investigation and apply conditional hold transition as 'tribunal-worker'.

    - If status == 'ESCALATED': creates analyst escalation task while hold stays in place,
      and notifies nominee with deterministic brief marked independently_reviewed=False.
    - Otherwise: transitions PENDING -> AWAITING_NOMINEE atomically; if refused (e.g.
      already cancelled/expired), discards notification/SSE side effects.
    """
    final_risk = state.final_risk if state.final_risk is not None else state.fast_path.risk_score
    status = "COMPLETED" if state.status == "RUNNING" else state.status

    if repo is not None:
        record = InvestigationRecord(
            investigation_id=state.investigation_id,
            hold_id=state.hold_id,
            evaluation_id=state.evaluation_id,
            status=status,
            final_risk=final_risk,
            state_snapshot=state.model_dump(mode="json"),
            token_usage=token_usage or {},
            cost_usd=cost_usd,
            duration_ms=duration_ms,
        )
        await repo.save_investigation(record)

    if hold_service is not None and state.brief is not None:
        if status == "ESCALATED":
            await hold_service.create_analyst_escalation_task(
                hold_id=state.hold_id,
                investigation_id=state.investigation_id,
                reason="Specialist review retries exhausted",
                final_risk=final_risk,
            )
            await hold_service.notify_nominee_and_emit_sse(
                hold_id=state.hold_id,
                evaluation_id=state.evaluation_id,
                brief=state.brief,
            )
        else:
            transition = await hold_service.transition_to_awaiting_nominee(
                hold_id=state.hold_id,
                actor="tribunal-worker",
                brief=state.brief,
                final_risk=final_risk,
            )
            if transition.applied:
                await hold_service.notify_nominee_and_emit_sse(
                    hold_id=state.hold_id,
                    evaluation_id=state.evaluation_id,
                    brief=state.brief,
                )

    return {"status": status, "final_risk": final_risk}
