"""PostgreSQL hand-off and durable results for the tribunal worker."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from src.mcp.server import ToolCallLogEntry
from src.tribunal.state import FastPathSnapshot, InvestigationState, Verdict

if TYPE_CHECKING:
    from asyncpg import Connection


async def record_pending_hold(
    connection: Connection,
    *,
    hold_id: str,
    evaluation_id: str,
    user_id: str,
    fast_path: FastPathSnapshot,
) -> None:
    """Record the hand-off within the backend transaction that owns the fund lock."""
    if not connection.is_in_transaction():
        raise RuntimeError("Record the hold and outbox event in the caller's transaction")
    if fast_path.verdict != Verdict.HOLD:
        raise ValueError("Tribunal jobs require a HOLD verdict")

    await connection.execute(
        """
        INSERT INTO tribunal_holds (hold_id, evaluation_id, user_id, fast_path)
        VALUES ($1, $2, $3, $4::jsonb)
        """,
        hold_id,
        evaluation_id,
        user_id,
        fast_path.model_dump_json(),
    )
    await connection.execute(
        """
        INSERT INTO tribunal_outbox (hold_id, event_type, payload)
        VALUES ($1, 'INVESTIGATE', '{}'::jsonb)
        """,
        hold_id,
    )


async def persist_result(
    connection: Connection,
    state: InvestigationState,
    calls: tuple[ToolCallLogEntry, ...],
) -> bool:
    """Store the result and follow-up events only while the hold is pending."""
    if not connection.is_in_transaction():
        raise RuntimeError("Finalize the hold and its events in a single transaction")
    if state.brief is None or state.final_risk is None:
        raise ValueError("The tribunal must produce a brief and final risk")

    escalated = state.status == "ESCALATED"
    updated = await connection.fetchval(
        """
        UPDATE tribunal_holds SET state = $2
        WHERE hold_id = $1 AND state = 'PENDING'
        RETURNING hold_id
        """,
        state.hold_id,
        "PENDING" if escalated else "AWAITING_NOMINEE",
    )
    if updated is None:
        return False

    result = state.model_dump_json(exclude={"fast_path"})
    await connection.execute(
        """
        INSERT INTO tribunal_investigations (hold_id, investigation_id, status, final_risk, result)
        VALUES ($1, $2, $3, $4, $5::jsonb)
        """,
        state.hold_id,
        state.investigation_id,
        state.status,
        state.final_risk,
        result,
    )
    if calls:
        await connection.executemany(
            """
            INSERT INTO tribunal_tool_calls (call_id, investigation_id, agent, tool, result_hash)
            VALUES ($1, $2, $3, $4, $5)
            """,
            [(c.call_id, c.investigation_id, c.agent, c.tool, c.result_hash) for c in calls],
        )
    payload = json.dumps(
        {
            "evaluation_id": state.evaluation_id,
            "investigation_id": state.investigation_id,
        }
    )
    events = ["NOTIFY_NOMINEE", "ESCALATE"] if escalated else ["NOTIFY_NOMINEE"]
    await connection.executemany(
        """
        INSERT INTO tribunal_outbox (hold_id, event_type, payload) VALUES ($1, $2, $3::jsonb)
        """,
        [(state.hold_id, event, payload) for event in events],
    )
    return True
