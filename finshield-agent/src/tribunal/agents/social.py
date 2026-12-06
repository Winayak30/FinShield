"""SocialEngineeringAnalyst agent (LLM + MCP read-only tools)."""

import json

from src.mcp.server import InvestigationMCPSession
from src.tribunal.context import build_agent_context
from src.tribunal.harness import LLMHarness, ModelTier
from src.tribunal.prompts.system_prompts import SOCIAL_ENGINEERING_SYSTEM_PROMPT
from src.tribunal.state import AnalystFinding, InvestigationState, ReviewIssue


async def run_social_engineering_analyst(
    state: InvestigationState,
    *,
    harness: LLMHarness,
    mcp_session: InvestigationMCPSession,
    critique: list[ReviewIssue] | None = None,
    model_tier: ModelTier = "light",
) -> AnalystFinding:
    """Gather MCP context and invoke the SocialEngineeringAnalyst LLM."""
    history, history_ref = await mcp_session.call_tool(
        agent="social_engineering", tool_name="get_payment_history_summary"
    )
    baseline, baseline_ref = await mcp_session.call_tool(
        agent="social_engineering", tool_name="get_baseline_summary"
    )
    payee, payee_ref = await mcp_session.call_tool(
        agent="social_engineering", tool_name="get_payee_profile"
    )

    tool_refs = [history_ref, baseline_ref, payee_ref]
    extra_rows = [
        ("payment_history", json.dumps(history.model_dump(mode="json"))),
        ("baseline", json.dumps(baseline.model_dump(mode="json"))),
        ("payee_profile", json.dumps(payee.model_dump(mode="json"))),
        ("tool_refs", json.dumps([r.model_dump(mode="json") for r in tool_refs])),
    ]
    if critique:
        extra_rows.append(
            ("reviewer_critique", "; ".join(f"{i.kind}: {i.detail}" for i in critique))
        )

    ctx = build_agent_context(state, extra_rows=extra_rows)
    user_prompt = f"{ctx.table_summary}\n\n{ctx.delimited_memo}"

    finding = await harness.invoke(
        agent_name="social_engineering_analyst",
        system_prompt=SOCIAL_ENGINEERING_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        response_schema=AnalystFinding,
        model_tier=model_tier,
        cache_key="social_engineering_v1",
    )
    if finding.agent != "social_engineering":
        raise ValueError(f"SocialEngineeringAnalyst returned wrong agent id: {finding.agent}")
    return finding
