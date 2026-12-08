"""Verdict merger node: enforces final_risk >= fast_path_risk (P3, FR-409, FR-1505)."""

from src.tribunal.state import InvestigationState


def verdict_merger_node(state: InvestigationState) -> dict[str, object]:
    """Compute final_risk = max(fast_path_risk, social_risk, device_risk, injection_floor).

    Risk can only go up; agents can never lower the deterministic fast-path risk.
    """
    candidates = [state.fast_path.risk_score]
    if state.social is not None:
        candidates.append(state.social.risk)
    if state.device is not None:
        candidates.append(state.device.risk)
    if state.injection_flagged:
        candidates.append(0.85)

    final_risk = min(1.0, max(candidates))
    return {"final_risk": final_risk}
