"""Security & token replay protection tests (PASETO/HMAC tokens, Redis NX nonce, OTP)."""

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from src.core.logging import mask_pii
from src.main import app, services
from src.state.db import configure_database, get_db_session, get_engine, reset_db
from src.state.models import Hold, SecurityAuditEvent


class FakeAsyncRedis:
    """In-process async Redis mock supporting SET NX EX, GET, INCR, EXPIRE, DELETE, PING."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.set_calls: list[tuple[str, str, int | None, bool]] = []

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def set(
        self, key: str, value: str, *, ex: int | None = None, nx: bool = False
    ) -> bool | None:
        self.set_calls.append((key, str(value), ex, nx))
        if nx and key in self.kv:
            return None
        self.kv[key] = str(value)
        return True

    async def incr(self, key: str) -> int:
        val = int(self.kv.get(key, "0")) + 1
        self.kv[key] = str(val)
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        return key in self.kv

    async def delete(self, key: str) -> int:
        return 1 if self.kv.pop(key, None) is not None else 0


@pytest_asyncio.fixture
async def isolated_env(tmp_path):
    db_file = tmp_path / "sec_test.db"
    configure_database(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    await reset_db()
    fake_redis = FakeAsyncRedis()
    services.attach_redis(fake_redis)
    yield fake_redis
    services.attach_redis(None)
    await get_engine().dispose()


@pytest.mark.asyncio
async def test_valid_token_passes_once_and_replay_is_blocked_and_logged(isolated_env):
    fake_redis = isolated_env
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        eval_resp = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": "sec-replay-1",
                "payer_vpa": "diya.sharma@okaxis",
                "payee_vpa": "apollo.hospital@okicici",
                "amount_paise": 5_500_000,
                "merchant_mcc": "8062",
                "device_signals": {
                    "remote_access_tool_detected": True,
                    "remote_access_tool_name": "AnyDesk",
                    "call_in_progress": True,
                },
            },
        )
        assert eval_resp.status_code == 200
        data = eval_resp.json()
        assert data["verdict"] == "HOLD"
        eval_id = data["evaluation_id"]
        token = data["resolution_token"]
        otp = data["simulated_otp"]
        assert token and otp

        # Verify raw token & raw OTP are never persisted in DB
        async with get_db_session() as session:
            hold = (
                await session.execute(select(Hold).where(Hold.evaluation_id == eval_id))
            ).scalar_one()
            assert hold.resolution_token_hash != token
            assert hold.otp_hash != otp

        # First resolution succeeds
        r1 = await client.post(
            f"/v1/holds/{eval_id}/resolve",
            json={
                "token": token,
                "action": "APPROVE",
                "simulated_otp": otp,
                "acknowledgment_checked": True,
            },
        )
        assert r1.status_code == 200
        assert r1.json()["new_status"] == "APPROVED"
        assert any(k.startswith("nonce:") and nx for k, _, _, nx in fake_redis.set_calls)

        # Replay of exact same token/nonce is blocked with 409 TOKEN_REPLAY_ATTEMPT
        r2 = await client.post(
            f"/v1/holds/{eval_id}/resolve",
            json={
                "token": token,
                "action": "APPROVE",
                "simulated_otp": otp,
                "acknowledgment_checked": True,
            },
        )
        assert r2.status_code == 409
        assert r2.json()["code"] == "TOKEN_REPLAY_ATTEMPT"

    # Security audit event must be logged
    async with get_db_session() as session:
        events = (
            await session.execute(
                select(SecurityAuditEvent).where(
                    SecurityAuditEvent.event_type == "TOKEN_REPLAY_ATTEMPT",
                    SecurityAuditEvent.evaluation_id == eval_id,
                )
            )
        ).scalars().all()
        assert len(events) >= 1


@pytest.mark.asyncio
async def test_tampered_expired_and_otp_lockout(isolated_env):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        eval_resp = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": "sec-otp-lock-1",
                "payer_vpa": "diya.sharma@okaxis",
                "payee_vpa": "medplus@okicici",
                "amount_paise": 3_000_000,
                "merchant_mcc": "5912",
                "memo": "urgent payment",
                "device_signals": {"call_in_progress": True},
            },
        )
        data = eval_resp.json()
        assert data["verdict"] == "HOLD"
        eval_id = data["evaluation_id"]
        token = data["resolution_token"]
        correct_otp = data["simulated_otp"]
        wrong_otp = "000000" if correct_otp != "000000" else "999999"

        # Tampered token rejected
        bad_tok = token[:-4] + "XXXX"
        r_bad = await client.post(
            f"/v1/holds/{eval_id}/resolve",
            json={
                "token": bad_tok,
                "action": "APPROVE",
                "simulated_otp": correct_otp,
                "acknowledgment_checked": True,
            },
        )
        assert r_bad.status_code == 401

        # Wrong OTP attempts lock after 3 failures
        for expected_code in (401, 401, 423):
            r_otp = await client.post(
                f"/v1/holds/{eval_id}/resolve",
                json={
                    "token": token,
                    "action": "APPROVE",
                    "simulated_otp": wrong_otp,
                    "acknowledgment_checked": True,
                },
            )
            assert r_otp.status_code == expected_code

        # Expired token rejected with 410
        expired_tok, _ = services.token_service.issue_token(
            evaluation_id=eval_id, ttl_seconds=-10
        )
        r_exp = await client.post(
            f"/v1/holds/{eval_id}/resolve",
            json={
                "token": expired_tok,
                "action": "APPROVE",
                "simulated_otp": correct_otp,
                "acknowledgment_checked": True,
            },
        )
        assert r_exp.status_code == 410
        assert r_exp.json()["code"] == "TOKEN_EXPIRED"

        # Force hold expiry in DB -> 410 HOLD_EXPIRED
        async with get_db_session() as session:
            hold = (
                await session.execute(select(Hold).where(Hold.evaluation_id == eval_id))
            ).scalar_one()
            hold.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            await session.commit()

        # Re-issue matching valid token for expired hold check
        fresh_tok, _ = services.token_service.issue_token(evaluation_id=eval_id)
        async with get_db_session() as session:
            hold = (
                await session.execute(select(Hold).where(Hold.evaluation_id == eval_id))
            ).scalar_one()
            from src.security.tokens import hash_secret

            hold.resolution_token_hash = hash_secret(fresh_tok)
            await session.commit()

        await services.otp_validator._clear_attempts(eval_id)
        r_hold_exp = await client.post(
            f"/v1/holds/{eval_id}/resolve",
            json={
                "token": fresh_tok,
                "action": "APPROVE",
                "simulated_otp": correct_otp,
                "acknowledgment_checked": True,
            },
        )
        assert r_hold_exp.status_code == 410
        assert r_hold_exp.json()["code"] == "HOLD_EXPIRED"


def test_pii_masking_covers_new_security_fields():
    msg = (
        "resolution_token=v4.finshield.abc.def simulated_otp=654321 "
        "nonce='n_12345' payer=alice@okaxis phone=+91 9876543210 pan=ABCDE1234F"
    )
    masked = mask_pii(msg)
    assert "v4.finshield.abc.def" not in masked
    assert "654321" not in masked
    assert "n_12345" not in masked
    assert "alice@okaxis" not in masked
    assert "9876543210" not in masked
    assert "ABCDE1234F" not in masked
