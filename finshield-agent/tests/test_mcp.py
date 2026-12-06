"""Tests for read-only MCP tool layer: identity binding, budget, and call log (FR-601..605)."""

import asyncio

import pytest

from src.mcp.server import (
    InMemoryMCPDataSource,
    InvestigationIdentity,
    InvestigationMCPSession,
    MCPBudgetExceededError,
    MCPSecurityError,
)


def _session(
    max_calls: int = 5, data_source: InMemoryMCPDataSource | None = None
) -> InvestigationMCPSession:
    return InvestigationMCPSession(
        identity=InvestigationIdentity(
            investigation_id="inv_mcp_1",
            hold_id="hold_mcp_1",
            user_id="usr_1",
            payee_vpa="new.payee@okicici",
        ),
        data_source=data_source if data_source is not None else InMemoryMCPDataSource(),
        max_calls=max_calls,
    )


def test_mcp_rejects_identity_arguments():
    session = _session()
    with pytest.raises(MCPSecurityError):
        asyncio.run(
            session.call_tool(
                agent="social_engineering",
                tool_name="get_payee_profile",
                args={"user_id": "other_user"},
            )
        )
    with pytest.raises(MCPSecurityError):
        asyncio.run(
            session.call_tool(
                agent="device_compromise",
                tool_name="get_device_telemetry",
                args={"session_id": "sess_999"},
            )
        )


def test_mcp_enforces_role_allowlist_budget_and_immutable_log():
    session = _session(max_calls=2)

    with pytest.raises(MCPSecurityError):
        asyncio.run(
            session.call_tool(agent="device_compromise", tool_name="get_payee_profile")
        )

    res1, ref1 = asyncio.run(
        session.call_tool(
            agent="social_engineering", tool_name="get_payee_profile", args={"labels": ["original"]}
        )
    )
    res2, ref2 = asyncio.run(
        session.call_tool(agent="device_compromise", tool_name="get_device_telemetry")
    )
    assert res1.known_to_payer is False
    assert res2.remote_access_tool_detected is False
    assert session.has_logged_ref(ref1)
    assert session.has_logged_ref(ref1, agent="social_engineering")
    assert not session.has_logged_ref(ref1, agent="device_compromise")
    assert session.has_logged_ref(ref2)
    assert len(session.call_log) == 2
    session.call_log[0].args["labels"].append("changed")
    assert session.call_log[0].args == {"labels": ["original"]}

    with pytest.raises(MCPBudgetExceededError):
        asyncio.run(
            session.call_tool(agent="social_engineering", tool_name="get_baseline_summary")
        )


def test_mcp_reserves_budget_before_awaiting_the_data_source():
    class YieldingDataSource(InMemoryMCPDataSource):
        async def fetch_baseline_summary(self, *, user_id: str):
            await asyncio.sleep(0)
            return await super().fetch_baseline_summary(user_id=user_id)

    async def call_in_parallel():
        session = _session(max_calls=1, data_source=YieldingDataSource())
        results = await asyncio.gather(
            session.call_tool(agent="social_engineering", tool_name="get_baseline_summary"),
            session.call_tool(agent="device_compromise", tool_name="get_baseline_summary"),
            return_exceptions=True,
        )
        assert sum(isinstance(result, MCPBudgetExceededError) for result in results) == 1
        assert len(session.call_log) == 1

    asyncio.run(call_in_parallel())
