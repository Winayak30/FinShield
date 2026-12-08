"""ARQ worker and PostgreSQL outbox relay for committed HOLD events."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import asyncpg
from arq import Retry, cron
from arq.connections import RedisSettings

from src.mcp.server import InvestigationIdentity, InvestigationMCPSession
from src.mcp.tools import MCPDataSource
from src.tribunal.graph import run_tribunal_graph
from src.tribunal.harness import LLMHarness
from src.tribunal.postgres import persist_result
from src.tribunal.state import FastPathSnapshot, InvestigationState
from src.tribunal.worker import DEFAULT_MAX_TOOL_CALLS

type DataSourceFactory = Callable[[str], AbstractAsyncContextManager[MCPDataSource]]


async def relay_investigations(ctx: dict[str, Any]) -> None:
    """Enqueue unfinished holds, including jobs lost after an earlier enqueue."""
    async with ctx["pool"].acquire() as connection, connection.transaction():
        rows = await connection.fetch(
            """
            SELECT o.hold_id
            FROM tribunal_outbox o JOIN tribunal_holds h USING (hold_id)
            WHERE o.event_type = 'INVESTIGATE' AND h.state = 'PENDING'
              AND NOT EXISTS (SELECT 1 FROM tribunal_investigations i WHERE i.hold_id = o.hold_id)
              AND (o.dispatched_at IS NULL OR o.dispatched_at < now() - interval '5 minutes')
            ORDER BY o.created_at, o.hold_id
            LIMIT 100 FOR UPDATE OF o SKIP LOCKED
            """
        )
        for row in rows:
            hold_id = row["hold_id"]
            await ctx["redis"].enqueue_job(
                "investigate_hold", hold_id, _job_id=f"tribunal:{hold_id}"
            )
            await connection.execute(
                """
                UPDATE tribunal_outbox SET dispatched_at = now()
                WHERE hold_id = $1 AND event_type = 'INVESTIGATE'
                """,
                hold_id,
            )


async def investigate_hold(ctx: dict[str, Any], hold_id: str) -> None:
    """Resolve identity from PostgreSQL and commit the outcome once per pending hold."""
    async with ctx["pool"].acquire() as connection, connection.transaction():
        acquired = await connection.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtextextended($1::text, 0))", f"tribunal:{hold_id}"
        )
        if not acquired:
            raise Retry(defer=5)

        hold = await connection.fetchrow(
            """
            SELECT h.evaluation_id, h.user_id, h.fast_path
            FROM tribunal_holds h
            WHERE h.hold_id = $1 AND h.state = 'PENDING'
              AND NOT EXISTS (SELECT 1 FROM tribunal_investigations i WHERE i.hold_id = h.hold_id)
            """,
            hold_id,
        )
        if hold is None:
            return

        fast_path = FastPathSnapshot.model_validate_json(hold["fast_path"])
        investigation_id = f"inv_{uuid.uuid4().hex}"
        identity = InvestigationIdentity(
            investigation_id=investigation_id,
            hold_id=hold_id,
            user_id=hold["user_id"],
            payee_vpa=fast_path.payee_vpa,
        )
        async with ctx["data_source_factory"](hold_id) as data_source:
            session = InvestigationMCPSession(
                identity=identity, data_source=data_source, max_calls=DEFAULT_MAX_TOOL_CALLS
            )
            result = await run_tribunal_graph(
                InvestigationState(
                    investigation_id=investigation_id,
                    hold_id=hold_id,
                    evaluation_id=hold["evaluation_id"],
                    fast_path=fast_path,
                ),
                harness=ctx["harness_factory"](),
                mcp_session=session,
            )
        await persist_result(connection, result, session.call_log)


def build_worker_settings(
    *,
    postgres_dsn: str,
    redis_dsn: str,
    harness_factory: Callable[[], LLMHarness],
    data_source_factory: DataSourceFactory,
) -> type:
    """Build ARQ settings from service-owned configuration and a hold-scoped data source."""

    async def startup(ctx: dict[str, Any]) -> None:
        ctx["pool"] = await asyncpg.create_pool(postgres_dsn, min_size=1, max_size=5)
        ctx["harness_factory"] = harness_factory
        ctx["data_source_factory"] = data_source_factory

    async def shutdown(ctx: dict[str, Any]) -> None:
        await ctx["pool"].close()

    class WorkerSettings:
        functions = [investigate_hold]
        cron_jobs = [cron(relay_investigations, second={0, 15, 30, 45}, run_at_startup=True)]
        redis_settings = RedisSettings.from_dsn(redis_dsn)
        on_startup = startup
        on_shutdown = shutdown
        keep_result = 0
        max_jobs = 4
        job_timeout = 60

    return WorkerSettings
