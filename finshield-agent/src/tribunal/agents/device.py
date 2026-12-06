"""DeviceCompromiseAnalyst agent (LLM + MCP read-only tools)."""

import json

from src.mcp.server import InvestigationMCPSession
from src.tribunal.context import build_agent_context
from src.tribunal.harness import LLMHarness, ModelTier
from src.tribunal.prompts.system_prompts import DEVICE_COMPROMISE_SYSTEM_PROMPT
from src.tribunal.state import AnalystFinding, InvestigationState, ReviewIssue


async def run_device_compromise_analyst(
    state: InvestigationState,
    *,
    harness: LLMHarness,
    mcp_session: InvestigationMCPSession,
    critique: list[ReviewIssue] | None = None,
    model_tier: ModelTier = "light",
) -> AnalystFinding:
    """Gather MCP device telemetry + baseline and invoke DeviceCompromiseAnalyst LLM."""
    telemetry, telemetry_ref = await mcp_session.call_tool(
        agent="device_compromise", tool_name="get_device_telemetry"
    )
    baseline, baseline_ref = await mcp_session.call_tool(
        agent="device_compromise", tool_name="get_baseline_summary"
    )

    tool_refs = [telemetry_ref, baseline_ref]
    extra_rows = [
        ("device_telemetry", json.dumps(telemetry.model_dump(mode="json"))),
        ("baseline", json.dumps(baseline.model_dump(mode="json"))),
        ("compromise_rationale", "; ".join(state.fast_path.compromise_rationale)),
        ("tool_refs", json.dumps([r.model_dump(mode="json") for r in tool_refs])),
    ]
    if critique:
        extra_rows.append(
            ("reviewer_critique", "; ".join(f"{i.kind}: {i.detail}" for i in critique))
        )

    ctx = build_agent_context(state, extra_rows=extra_rows)
    user_prompt = f"{ctx.table_summary}\n\n{ctx.delimited_memo}"

    finding = await harness.invoke(
        agent_name="device_compromise_analyst",
        system_prompt=DEVICE_COMPROMISE_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        response_schema=AnalystFinding,
        model_tier=model_tier,
        cache_key="device_compromise_v1",
    )
    if finding.agent != "device_compromise":
        raise ValueError(f"DeviceCompromiseAnalyst returned wrong agent id: {finding.agent}")
    return finding
