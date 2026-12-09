"""Engine, Medical MCC tiered grace fallback, state machine, idempotency & MCP tool tests."""

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from src.main import app, services
from src.mcp_server.tools.baseline_summary import fetch_baseline_summary
from src.mcp_server.tools.device_telemetry import fetch_device_telemetry
from src.mcp_server.tools.payee_profile import fetch_payee_profile
from src.mcp_server.tools.payment_history import fetch_payment_history_summary
from src.state.db import configure_database, get_db_session, get_engine, reset_db
from src.state.models import Hold, OutboxEvent, SecurityAuditEvent
from src.state.state_machine import HoldStateMachine, HoldStatus
from tests.test_security_replay import FakeAsyncRedis


@pytest_asyncio.fixture
async def engine_env(tmp_path):
    db_file = tmp_path / "engine_test.db"
    configure_database(f"sqlite+aiosqlite:///{db_file.as_posix()}")
    await reset_db()
    fake_redis = FakeAsyncRedis()
    services.attach_redis(fake_redis)
    yield fake_redis
    services.attach_redis(None)
    await get_engine().dispose()


@pytest.mark.asyncio
async def test_normal_allow_and_compromise_block(engine_env):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Normal low-risk transaction -> ALLOW
        r_allow = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": "eng-allow-1",
                "payer_vpa": "rohan@okaxis",
                "payee_vpa": "grocer@ybl",
                "amount_paise": 50_000,
                "memo": "Weekly vegetables",
            },
        )
        assert r_allow.status_code == 200
        assert r_allow.json()["verdict"] == "ALLOW"
        assert r_allow.json()["risk_score"] < 0.30

        # Compromise (RAT + active call) on non-medical payee -> BLOCK
        r_block = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": "eng-block-1",
                "payer_vpa": "rohan@okaxis",
                "payee_vpa": "unknown.collector@okicici",
                "amount_paise": 4_500_000,
                "device_signals": {
                    "remote_access_tool_detected": True,
                    "remote_access_tool_name": "AnyDesk",
                    "call_in_progress": True,
                },
            },
        )
        assert r_block.status_code == 200
        assert r_block.json()["verdict"] == "BLOCK"
        assert r_block.json()["risk_score"] >= 0.92


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mcc", "expected_cat"),
    [("8062", "Hospitals"), ("5912", "Pharmacies & Drug Stores")],
)
async def test_medical_mcc_routes_high_risk_to_hold_and_nominee_approval(
    engine_env, mcc, expected_cat
):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # Even with confirmed compromise signals, Medical MCC routes to tiered HOLD instead of BLOCK
        r_eval = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": f"eng-med-{mcc}",
                "payer_vpa": "anita@okaxis",
                "payee_vpa": "citycare@okhdfcbank",
                "amount_paise": 6_000_000,
                "merchant_mcc": mcc,
                "device_signals": {
                    "remote_access_tool_detected": True,
                    "remote_access_tool_name": "TeamViewer",
                    "call_in_progress": True,
                },
            },
        )
        assert r_eval.status_code == 200
        body = r_eval.json()
        assert body["verdict"] == "HOLD"
        assert body["mcc_category"] == expected_cat
        assert any("MEDICAL_MCC_GRACE" in r for r in body["reasons"])

        eval_id = body["evaluation_id"]
        token = body["resolution_token"]
        otp = body["simulated_otp"]

        # GET /v1/holds/{id} returns real DB details
        r_hold = await client.get(f"/v1/holds/{eval_id}")
        assert r_hold.status_code == 200
        assert r_hold.json()["status"] == "PENDING"
        assert r_hold.json()["mcc_category"] == expected_cat

        # Nominee approves -> transitions PENDING -> AWAITING_NOMINEE -> APPROVED
        r_res = await client.post(
            f"/v1/holds/{eval_id}/resolve",
            json={
                "token": token,
                "action": "APPROVE",
                "simulated_otp": otp,
                "acknowledgment_checked": True,
            },
        )
        assert r_res.status_code == 200
        assert r_res.json()["new_status"] == "APPROVED"

        # Invalid state transition on already APPROVED hold with fresh valid token -> 409
        fresh_tok, _ = services.token_service.issue_token(evaluation_id=eval_id)
        async with get_db_session() as session:
            hold = (
                await session.execute(select(Hold).where(Hold.evaluation_id == eval_id))
            ).scalar_one()
            from src.security.tokens import hash_secret

            hold.resolution_token_hash = hash_secret(fresh_tok)
            await session.commit()

        r_invalid = await client.post(
            f"/v1/holds/{eval_id}/resolve",
            json={
                "token": fresh_tok,
                "action": "REJECT",
                "simulated_otp": otp,
                "acknowledgment_checked": False,
            },
        )
        assert r_invalid.status_code == 409
        assert r_invalid.json()["code"] == "INVALID_STATE_TRANSITION"

    # Outbox should contain both INVESTIGATE_HOLD and RELEASE_PAYMENT
    async with get_db_session() as session:
        events = (
            await session.execute(
                select(OutboxEvent.event_type).where(OutboxEvent.aggregate_id == eval_id)
            )
        ).scalars().all()
        assert "INVESTIGATE_HOLD" in events
        assert "RELEASE_PAYMENT" in events


@pytest.mark.asyncio
async def test_state_machine_direct_invalid_transition_and_dual_unfreeze(engine_env):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r_eval = await client.post(
            "/v1/payments/evaluate",
            json={
                "idempotency_key": "eng-sm-1",
                "payer_vpa": "meera@okaxis",
                "payee_vpa": "unknown@okicici",
                "amount_paise": 5_000_000,
                "merchant_mcc": "8062",
                "device_signals": {"remote_access_tool_detected": True},
            },
        )
        eval_id = r_eval.json()["evaluation_id"]

        # Direct PENDING -> APPROVED via state machine must raise 409
        async with get_db_session() as session:
            hold = (
                await session.execute(select(Hold).where(Hold.evaluation_id == eval_id))
            ).scalar_one()
            with pytest.raises(Exception) as exc_info:
                await HoldStateMachine.transition(
                    session,
                    hold=hold,
                    target_status=HoldStatus.APPROVED,
                    actor="test",
                )
            assert exc_info.value.status_code == 409

        # Dual-analyst unfreeze flow
        u1 = await client.post(
            f"/v1/holds/{eval_id}/unfreeze",
            json={"analyst_id": "analyst_1", "reason": "Verified hospital billing desk"},
        )
        assert u1.status_code == 200
        assert u1.json()["completed"] is False

        # Same analyst cannot do second approval
        u_same = await client.post(
            f"/v1/holds/{eval_id}/unfreeze",
            json={"analyst_id": "analyst_1", "reason": "Self second check"},
        )
        assert u_same.status_code == 409
        assert u_same.json()["code"] == "SECOND_ANALYST_REQUIRED"

        # Different second analyst completes unfreeze
        u2 = await client.post(
            f"/v1/holds/{eval_id}/unfreeze",
            json={"analyst_id": "analyst_2", "reason": "Second signoff confirmed"},
        )
        assert u2.status_code == 200
        assert u2.json()["completed"] is True
        assert u2.json()["status"] == "UNFROZEN"


@pytest.mark.asyncio
async def test_idempotency_returns_cached_and_rejects_mismatch_409(engine_env):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        payload = {
            "idempotency_key": "idem-strict-1",
            "payer_vpa": "vijay@okaxis",
            "payee_vpa": "shop@ybl",
            "amount_paise": 100_000,
        }
        r1 = await client.post("/v1/payments/evaluate", json=payload)
        r2 = await client.post("/v1/payments/evaluate", json=payload)
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["evaluation_id"] == r2.json()["evaluation_id"]

        # Same idempotency_key, different input -> 409 Conflict
        r3 = await client.post(
            "/v1/payments/evaluate",
            json={**payload, "amount_paise": 200_000},
        )
        assert r3.status_code == 409
        assert r3.json()["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_mcp_tools_query_db_and_record_audit(engine_env):
    base = await fetch_baseline_summary("newuser@okaxis")
    prof = await fetch_payee_profile("newuser@okaxis", "scammer-ops@okaxis")
    hist = await fetch_payment_history_summary("newuser@okaxis")
    tel = await fetch_device_telemetry(compromised=True)

    assert base.sample_count > 0
    assert prof.blacklisted is True
    assert hist.total_tx_30d > 0
    assert tel.remote_access_tool_detected is True

    async with get_db_session() as session:
        audit_count = (
            await session.execute(
                select(SecurityAuditEvent).where(SecurityAuditEvent.event_type == "MCP_TOOL_CALL")
            )
        ).scalars().all()
        assert len(audit_count) >= 4
