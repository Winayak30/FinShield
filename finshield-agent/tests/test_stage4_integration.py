"""Verify the PostgreSQL and Redis investigation hand-off against disposable services."""

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from src.mcp.server import InMemoryMCPDataSource
from src.server import _DemoLLMProvider
from src.tribunal.harness import LLMHarness
from src.tribunal.postgres import record_pending_hold
from src.tribunal.state import FastPathSnapshot, Verdict


@pytest.mark.parametrize("cancel_during_investigation", [False, True])
def test_durable_investigation(cancel_during_investigation: bool):
    postgres_dsn = os.getenv("STAGE4_TEST_POSTGRES_DSN")
    redis_dsn = os.getenv("STAGE4_TEST_REDIS_DSN")
    if not postgres_dsn or not redis_dsn:
        pytest.skip("Stage 4 integration requires disposable PostgreSQL and Redis")

    import asyncpg
    from arq.connections import RedisSettings, create_pool

    from src.tribunal.arq_worker import investigate_hold, relay_investigations

    async def run():
        schema = f"test_tribunal_{uuid.uuid4().hex}"
        admin = await asyncpg.connect(postgres_dsn)
        redis = await create_pool(RedisSettings.from_dsn(redis_dsn))
        hold_id = uuid.uuid4().hex
        try:
            await admin.execute(f'CREATE SCHEMA "{schema}"')
            async with asyncpg.create_pool(
                postgres_dsn, min_size=1, max_size=3, server_settings={"search_path": schema}
            ) as pool:
                migration = Path(__file__).resolve().parents[1] / "migrations"
                await pool.execute((migration / "001_tribunal_integration.sql").read_text())

                @asynccontextmanager
                async def tools(current_hold_id):
                    assert current_hold_id == hold_id
                    yield InMemoryMCPDataSource()
                    if cancel_during_investigation:
                        await pool.execute(
                            "UPDATE tribunal_holds SET state='CANCELLED_BY_PAYER' WHERE hold_id=$1",
                            hold_id,
                        )

                ctx = {
                    "pool": pool,
                    "redis": redis,
                    "data_source_factory": tools,
                    "harness_factory": lambda: LLMHarness(
                        _DemoLLMProvider(has_rat=False, has_call=False, memo="urgent customs fee")
                    ),
                }
                snapshot = FastPathSnapshot(
                    verdict=Verdict.HOLD,
                    risk_score=0.9,
                    input_hash="synthetic",
                    policy_version="test",
                    payer_vpa="payer@example",
                    payee_vpa="payee@example",
                    amount_paise=1000,
                )
                async with pool.acquire() as connection, connection.transaction():
                    await record_pending_hold(
                        connection,
                        hold_id=hold_id,
                        evaluation_id="eval_test",
                        user_id="test_user",
                        fast_path=snapshot,
                    )
                    assert not await pool.fetchval("SELECT count(*) FROM tribunal_outbox")

                await relay_investigations(ctx)
                await relay_investigations(ctx)
                jobs = await redis.queued_jobs()
                assert [job.args for job in jobs if job.job_id == f"tribunal:{hold_id}"] == [
                    (hold_id,)
                ]
                await investigate_hold(ctx, hold_id)
                await investigate_hold(ctx, hold_id)

                hold_state = await pool.fetchval("SELECT state FROM tribunal_holds")
                assert hold_state == (
                    "CANCELLED_BY_PAYER" if cancel_during_investigation else "AWAITING_NOMINEE"
                )
                expected = 0 if cancel_during_investigation else 1
                assert (
                    await pool.fetchval("SELECT count(*) FROM tribunal_investigations") == expected
                )
                assert (
                    await pool.fetchval("SELECT count(*) FROM tribunal_tool_calls") == 5 * expected
                )
                assert (
                    await pool.fetchval(
                        "SELECT count(*) FROM tribunal_outbox WHERE event_type='NOTIFY_NOMINEE'"
                    )
                    == expected
                )
        finally:
            await redis.aclose()
            await admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await admin.close()

    asyncio.run(run())
