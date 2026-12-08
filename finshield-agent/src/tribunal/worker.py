"""Async investigation worker with idempotency and MCP session lifecycle (FR-501, FR-602)."""

import uuid

from src.mcp.server import InvestigationIdentity, InvestigationMCPSession
from src.mcp.tools import MCPDataSource
from src.tribunal.graph import DEFAULT_DEADLINE_SECONDS, run_tribunal_graph
from src.tribunal.harness import LLMHarness
from src.tribunal.protocols import HoldContextLoader, HoldServicePort, InvestigationRepository
from src.tribunal.state import FastPathSnapshot, InvestigationState

DEFAULT_MAX_TOOL_CALLS = 15  # Five calls initially and five for each of two full retries.


async def run_investigation_job(
    *,
    hold_id: str,
    evaluation_id: str,
    user_id: str,
    fast_path: FastPathSnapshot,
    harness: LLMHarness,
    data_source: MCPDataSource,
    repo: InvestigationRepository | None = None,
    hold_service: HoldServicePort | None = None,
    context_loader: HoldContextLoader | None = None,
    deadline_seconds: float = DEFAULT_DEADLINE_SECONDS,
    max_tool_calls: int = DEFAULT_MAX_TOOL_CALLS,
) -> InvestigationState | None:
    """Idempotent worker entrypoint (ARQ-compatible) for an outbox INVESTIGATE job.

    Returns None when a duplicate delivery for hold_id is detected in `repo` (FR-501).
    """
    if repo is not None:
        existing = await repo.get_by_hold_id(hold_id)
        if existing is not None:
            return None

    if context_loader is not None:
        evaluation_id, fast_path = await context_loader.load_hold_context(hold_id)

    investigation_id = f"inv_{uuid.uuid4().hex[:12]}"
    identity = InvestigationIdentity(
        investigation_id=investigation_id,
        hold_id=hold_id,
        user_id=user_id,
        payee_vpa=fast_path.payee_vpa,
    )
    mcp_session = InvestigationMCPSession(
        identity=identity,
        data_source=data_source,
        max_calls=max_tool_calls,
    )

    initial_state = InvestigationState(
        investigation_id=investigation_id,
        hold_id=hold_id,
        evaluation_id=evaluation_id,
        fast_path=fast_path,
    )

    return await run_tribunal_graph(
        initial_state,
        harness=harness,
        mcp_session=mcp_session,
        hold_service=hold_service,
        repo=repo,
        deadline_seconds=deadline_seconds,
    )
