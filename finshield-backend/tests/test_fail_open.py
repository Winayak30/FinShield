"""Fail-open SLA tests proving <300ms response when Redis or DB stalls/fails."""

import asyncio
import time
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from src.main import app, services
from src.state.db import configure_database, get_db_session, get_engine, reset_db
from src.state.models import SecurityAuditEvent


class SlowAsyncRedis:
    """Simulates a stalled Redis cluster (>300ms per command)."""

    async def ping(self) -> bool:
        await asyncio.sleep(0.5)
        return True

    async def get(self, key: str) -> None:
        await asyncio.sleep(0.5)
        return None

    async def set(self, key: str, value: str, *, ex: int | None = None, nx: bool = False) -> bool:
        await asyncio.sleep(0.5)
        return True

    async def incr(self, key: str) -> int:
        await asyncio.sleep(0.5)
        return 1

    async def expire(self, key: str, ttl: int) -> bool:
        await asyncio.sleep(0.5)
        return True


class DownAsyncRedis:
    """Simulates an unreachable Redis cluster raising ConnectionError."""

    async def ping(self) -> bool:
        raise ConnectionError("Redis unreachable")

    async def get(self, key: str) -> None:
        raise ConnectionError("Redis unreachable")

    async def set(self, key: str, value: str, *, ex: int | None = None, nx: bool = False) -> bool:
        raise ConnectionError("Redis unreachable")

    async def incr(self, key: str) -> int:
        raise ConnectionError("Redis unreachable")

    async def expire(self, key: str, ttl: int) -> bool:
        raise ConnectionError("Redis unreachable")


@pytest_asyncio.fixture
async def fail_open_db(tmp_path):
    db_file = tmp_path / "failopen_test.db"
    configure_database(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    await reset_db()
    yield
    services.attach_redis(None)
    await get_engine().dispose()


@pytest.mark.asyncio
async def test_slow_redis_triggers_fail_open_under_300ms(fail_open_db):
    services.attach_redis(SlowAsyncRedis())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        t0 = time.perf_counter()
        resp = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": "fo-slow-redis-1",
                "payer_vpa": "payer@okaxis",
                "payee_vpa": "payee@okicici",
                "amount_paise": 250_000,
            },
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert resp.status_code == 200
    body = resp.json()
    assert elapsed_ms < 300.0, f"Expected <300ms SLA, got {elapsed_ms:.2f}ms"
    assert body["verdict"] == "ALLOW"
    assert body["fail_open_triggered"] is True
    assert "FAIL_OPEN_TIMEOUT" in body["reasons"]

    # Audit event logged when DB is healthy
    async with get_db_session() as session:
        events = (
            await session.execute(
                select(SecurityAuditEvent).where(
                    SecurityAuditEvent.event_type == "FAIL_OPEN_TRIGGERED"
                )
            )
        ).scalars().all()
        assert len(events) >= 1


@pytest.mark.asyncio
async def test_down_redis_triggers_fail_open_infra_under_300ms(fail_open_db):
    services.attach_redis(DownAsyncRedis())
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        t0 = time.perf_counter()
        resp = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": "fo-down-redis-1",
                "payer_vpa": "payer@okaxis",
                "payee_vpa": "payee@okicici",
                "amount_paise": 250_000,
            },
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert resp.status_code == 200
    body = resp.json()
    assert elapsed_ms < 300.0
    assert body["verdict"] == "ALLOW"
    assert body["fail_open_triggered"] is True
    assert "FAIL_OPEN_INFRA" in body["reasons"]


@pytest.mark.asyncio
async def test_slow_db_triggers_fail_open_under_300ms(fail_open_db, monkeypatch):
    import src.main as main_mod

    @asynccontextmanager
    async def stalled_db_session():
        await asyncio.sleep(0.5)
        yield None  # pragma: no cover

    services.attach_redis(None)
    monkeypatch.setattr(main_mod, "get_db_session", stalled_db_session)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        t0 = time.perf_counter()
        resp = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": "fo-slow-db-1",
                "payer_vpa": "payer@okaxis",
                "payee_vpa": "payee@okicici",
                "amount_paise": 350_000,
            },
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert resp.status_code == 200
    body = resp.json()
    assert elapsed_ms < 300.0, f"Expected <300ms SLA even on stalled DB, got {elapsed_ms:.2f}ms"
    assert body["verdict"] == "ALLOW"
    assert body["fail_open_triggered"] is True
    assert "FAIL_OPEN_TIMEOUT" in body["reasons"]
