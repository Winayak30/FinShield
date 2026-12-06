"""ReviewerAgent: validates specialist findings, tool-call grounding, and role boundaries."""

import json

from src.mcp.server import InvestigationMCPSession
from src.tribunal.harness import LLMHarness, ModelTier
from src.tribunal.prompts.system_prompts import REVIEWER_SYSTEM_PROMPT
from src.tribunal.state import AnalystFinding, InvestigationState, ReviewIssue, ReviewVerdict


def _deterministic_grounding_issues(
    social: AnalystFinding | None,
    device: AnalystFinding | None,
    mcp_session: InvestigationMCPSession,
) -> list[ReviewIssue]:
    """Verify every ToolCallRef in specialist findings exists in the immutable tool_call_log."""
    issues: list[ReviewIssue] = []
    pairs: list[tuple[str, AnalystFinding | None]] = [
        ("social_engineering", social),
        ("device_compromise", device),
    ]
    for expected_agent, finding in pairs:
        if finding is None:
            issues.append(
                ReviewIssue(
                    target_agent=expected_agent,  # type: ignore[arg-type]
                    kind="SCHEMA",
                    detail="Missing specialist finding.",
                )
            )
            continue
        if finding.agent != expected_agent:
            issues.append(
                ReviewIssue(
                    target_agent=expected_agent,  # type: ignore[arg-type]
                    kind="ROLE_VIOLATION",
                    detail=f"Expected agent '{expected_agent}', got '{finding.agent}'.",
                )
            )
        for ref in finding.evidence:
            if not mcp_session.has_logged_ref(ref, agent=expected_agent):
                issues.append(
                    ReviewIssue(
                        target_agent=expected_agent,  # type: ignore[arg-type]
                        kind="UNGROUNDED_CLAIM",
                        detail=(
                            f"ToolCallRef {ref.call_id} ({ref.tool}) was not logged "
                            f"for {expected_agent}."
                        ),
                    )
                )
    return issues


async def run_reviewer_agent(
    state: InvestigationState,
    *,
    harness: LLMHarness,
    mcp_session: InvestigationMCPSession,
) -> ReviewVerdict:
    """Validate specialist findings deterministically and via ReviewerAgent LLM (no tools)."""
    grounding_issues = _deterministic_grounding_issues(state.social, state.device, mcp_session)
    if grounding_issues:
        targets = sorted({i.target_agent for i in grounding_issues})
        return ReviewVerdict(
            passed=False,
            issues=grounding_issues,
            retry_targets=targets,  # type: ignore[arg-type]
        )

    is_retry = any(v > 0 for v in state.attempts.values())
    model_tier: ModelTier = "strong" if is_retry else "light"

    payload = {
        "fast_path_risk": state.fast_path.risk_score,
        "injection_flagged": state.injection_flagged,
        "social": state.social.model_dump(mode="json") if state.social else None,
        "device": state.device.model_dump(mode="json") if state.device else None,
        "logged_call_ids": [entry.call_id for entry in mcp_session.call_log],
    }

    return await harness.invoke(
        agent_name="reviewer_agent",
        system_prompt=REVIEWER_SYSTEM_PROMPT,
        user_prompt=json.dumps(payload, sort_keys=True),
        response_schema=ReviewVerdict,
        model_tier=model_tier,
        cache_key="reviewer_v1",
    )
