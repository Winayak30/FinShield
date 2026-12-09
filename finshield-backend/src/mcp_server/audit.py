"""Append-only tool-call audit log (FR-604): investigation_id, tool, args, result_hash."""

import hashlib
import json
import uuid
from typing import Any

from pydantic import BaseModel

from src.state.db import get_db_session
from src.state.models import SecurityAuditEvent


def compute_result_hash(result: BaseModel) -> str:
    canonical = json.dumps(result.model_dump(mode="json"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


async def record_tool_audit(
    *,
    tool_name: str,
    result: BaseModel,
    investigation_id: str = "mcp-direct",
    evaluation_id: str | None = None,
    args: dict[str, Any] | None = None,
) -> str:
    """Persist an immutable MCP tool-call audit entry and return its call_id."""
    call_id = f"call_{uuid.uuid4().hex[:10]}"
    result_hash = compute_result_hash(result)
    try:
        async with get_db_session() as session:
            session.add(
                SecurityAuditEvent(
                    event_type="MCP_TOOL_CALL",
                    evaluation_id=evaluation_id,
                    actor=investigation_id,
                    detail_json={
                        "call_id": call_id,
                        "tool": tool_name,
                        "args": args or {},
                        "result_hash": result_hash,
                    },
                )
            )
            await session.commit()
    except Exception:
        # Keep tool read-only path resilient if audit DB is temporarily unavailable
        pass
    return call_id
