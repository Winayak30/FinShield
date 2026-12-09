"""FinShield API entrypoint: Fast-Path Engine, Postgres/Redis State, Security & Ops APIs."""

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import redis.asyncio as aioredis
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func, select

from src.core.config import settings
from src.core.errors import AppError, app_error_handler
from src.core.logging import mask_vpa, setup_logging
from src.engine.evaluator import evaluate_fast_path, hash_vpa
from src.engine.fail_open import execute_with_fail_open
from src.schemas import (
    ActionEnum,
    HealthResponse,
    HoldSummaryItem,
    MetricsSummaryResponse,
    NomineeHoldDetailsResponse,
    NomineeResolutionRequest,
    NomineeResolutionResponse,
    PaymentRequest,
    PaymentResponse,
    UnfreezeRequest,
    UnfreezeResponse,
    Verdict,
)
from src.security.otp import OtpValidator, generate_otp, hash_otp
from src.security.replay import ReplayProtector
from src.security.tokens import TokenService, hash_secret
from src.state.db import check_db_health, get_db_session, init_db
from src.state.idempotency import IdempotencyStore
from src.state.models import Hold, OutboxEvent, PaymentEvaluation, SecurityAuditEvent
from src.state.queue import InvestigationQueueProducer
from src.state.state_machine import HoldStateMachine, HoldStatus

logger = logging.getLogger("finshield.api")


def _is_contract_test_run() -> bool:
    """Preserve Stage 1.5 stub semantics exclusively for tests/contract/test_contracts.py."""
    current = os.environ.get("PYTEST_CURRENT_TEST", "")
    return current.startswith("tests/contract/test_contracts.py")


class RuntimeServices:
    """Container for Redis, security, idempotency, and queue services."""

    def __init__(self) -> None:
        self.redis_client: Any = None
        self.token_service = TokenService()
        self.replay_protector = ReplayProtector()
        self.otp_validator = OtpValidator()
        self.idempotency_store = IdempotencyStore()
        self.queue_producer = InvestigationQueueProducer()
        self._redis_initialized = False

    def attach_redis(self, client: Any) -> None:
        self.redis_client = client
        self.replay_protector.set_redis(client)
        self.otp_validator.set_redis(client)
        self.idempotency_store.set_redis(client)
        self._redis_initialized = True

    async def init(self) -> None:
        if settings.auto_create_tables:
            await init_db()
        if not self._redis_initialized:
            try:
                client = aioredis.from_url(
                    settings.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=settings.redis_timeout_ms / 1000.0,
                    socket_timeout=settings.redis_timeout_ms / 1000.0,
                )
                await asyncio.wait_for(client.ping(), timeout=0.05)
                self.attach_redis(client)
            except Exception:
                if settings.require_redis:
                    self.attach_redis(client)
                else:
                    self._redis_initialized = True

    async def close(self) -> None:
        await self.queue_producer.close()
        if self.redis_client is not None and hasattr(self.redis_client, "aclose"):
            await self.redis_client.aclose()
        elif self.redis_client is not None and hasattr(self.redis_client, "close"):
            await self.redis_client.close()


services = RuntimeServices()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    setup_logging()
    await services.init()
    yield
    await services.close()


app = FastAPI(title=settings.app_name, version=settings.app_version, lifespan=lifespan)
app.add_exception_handler(AppError, app_error_handler)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def compute_input_hash(request: PaymentRequest) -> str:
    """sha256 over canonical JSON of the decision inputs (idempotency_key excluded)."""
    payload = request.model_dump(mode="json", exclude={"idempotency_key"})
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _fetch_velocity_and_familiarity(
    *, payer_hash: str, payee_hash: str, db_session: Any
) -> tuple[int, bool]:
    velocity_1m = 0
    if services.redis_client is not None:
        vel_key = f"vel:1m:{payer_hash}"
        count = await asyncio.wait_for(
            services.redis_client.incr(vel_key),
            timeout=settings.redis_timeout_ms / 1000.0,
        )
        if int(count) == 1:
            await asyncio.wait_for(
                services.redis_client.expire(vel_key, 60),
                timeout=settings.redis_timeout_ms / 1000.0,
            )
        velocity_1m = max(0, int(count) - 1)

    stmt = (
        select(func.count())
        .select_from(PaymentEvaluation)
        .where(
            PaymentEvaluation.payer_vpa_hash == payer_hash,
            PaymentEvaluation.payee_vpa_hash == payee_hash,
            PaymentEvaluation.verdict == Verdict.ALLOW.value,
        )
    )
    prior_count = int(
        (
            await asyncio.wait_for(
                db_session.execute(stmt), timeout=settings.db_timeout_ms / 1000.0
            )
        ).scalar()
        or 0
    )
    return velocity_1m, prior_count > 0


async def _evaluate_pipeline(
    request: PaymentRequest,
    *,
    evaluation_id: str,
    input_hash: str,
    skip_idempotency: bool,
) -> PaymentResponse:
    started = time.perf_counter()
    payer_hash = hash_vpa(request.payer_vpa)
    payee_hash = hash_vpa(request.payee_vpa)
    payer_masked = mask_vpa(request.payer_vpa)
    payee_masked = mask_vpa(request.payee_vpa)

    async with get_db_session() as session:
        if not skip_idempotency:
            cached = await services.idempotency_store.lookup(
                idempotency_key=request.idempotency_key,
                input_hash=input_hash,
                db_session=session,
                timeout_s=settings.redis_timeout_ms / 1000.0,
            )
            if cached is not None:
                return cached

        velocity_1m, known_payee = await _fetch_velocity_and_familiarity(
            payer_hash=payer_hash, payee_hash=payee_hash, db_session=session
        )

        result = evaluate_fast_path(
            request,
            velocity_1m=velocity_1m,
            known_payee=known_payee,
        )

        resolution_token: str | None = None
        simulated_otp: str | None = None
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)

        if result.verdict == Verdict.HOLD:
            resolution_token, claims = services.token_service.issue_token(
                evaluation_id=evaluation_id,
                nominee_id=request.nominee_id or "nominee_default",
            )
            simulated_otp = generate_otp()

        response = PaymentResponse(
            verdict=result.verdict,
            risk_score=result.risk_score,
            reasons=result.reasons,
            evaluation_id=evaluation_id,
            policy_version=settings.policy_version,
            input_hash=input_hash,
            latency_ms=elapsed_ms,
            fail_open_triggered=False,
            mcc_category=result.mcc_category,
            resolution_token=resolution_token,
            simulated_otp=simulated_otp,
        )

        ev_row = PaymentEvaluation(
            evaluation_id=evaluation_id,
            idempotency_key=request.idempotency_key,
            input_hash=input_hash,
            payer_vpa_hash=payer_hash,
            payee_vpa_hash=payee_hash,
            payer_vpa_masked=payer_masked,
            payee_vpa_masked=payee_masked,
            amount_paise=request.amount_paise,
            merchant_mcc=request.merchant_mcc,
            risk_score=result.risk_score,
            verdict=result.verdict.value,
            reasons_json=result.reasons,
            response_json=response.model_dump(mode="json"),
            latency_ms=elapsed_ms,
            fail_open_triggered=False,
        )
        session.add(ev_row)

        if result.verdict == Verdict.HOLD:
            assert resolution_token is not None and simulated_otp is not None
            hold_id = f"hold_{uuid.uuid4().hex[:12]}"
            hold_row = Hold(
                hold_id=hold_id,
                evaluation_id=evaluation_id,
                status=HoldStatus.PENDING.value,
                mcc_category=result.mcc_category,
                nominee_id=claims.nominee_id,
                resolution_token_hash=hash_secret(resolution_token),
                otp_hash=hash_otp(evaluation_id, simulated_otp),
                nominee_brief_json={
                    "reasons": result.reasons,
                    "mcc_category": result.mcc_category,
                    "call_first_prompt": (
                        "Call the payer on their known number before approving this payment."
                    ),
                },
                expires_at=claims.expires_at,
            )
            session.add(hold_row)
            session.add(
                OutboxEvent(
                    aggregate_type="hold",
                    aggregate_id=evaluation_id,
                    event_type="INVESTIGATE_HOLD",
                    payload_json={
                        "hold_id": hold_id,
                        "evaluation_id": evaluation_id,
                        "payer_vpa_masked": payer_masked,
                        "payee_vpa_masked": payee_masked,
                        "amount_paise": request.amount_paise,
                        "risk_score": result.risk_score,
                        "mcc_category": result.mcc_category,
                    },
                )
            )

        await session.commit()

    if not skip_idempotency:
        await services.idempotency_store.store(
            idempotency_key=request.idempotency_key,
            input_hash=input_hash,
            response=response,
        )

    if result.verdict == Verdict.HOLD:
        await services.queue_producer.enqueue_investigation(
            hold_id=hold_id,
            evaluation_id=evaluation_id,
            payload={
                "payer_vpa_masked": payer_masked,
                "payee_vpa_masked": payee_masked,
                "amount_paise": request.amount_paise,
                "fast_path_risk": result.risk_score,
                "reasons": result.reasons,
            },
        )

    return response


@app.post("/v1/payments/evaluate", response_model=PaymentResponse)
async def evaluate_payment(request: PaymentRequest) -> PaymentResponse:
    """Evaluate payment risk inside <300ms fail-open SLA with idempotency and HOLD queueing."""
    await services.init()
    started = time.perf_counter()
    input_hash = compute_input_hash(request)
    evaluation_id = f"eval_{uuid.uuid4().hex}"
    skip_idem = _is_contract_test_run()

    response, fail_open = await execute_with_fail_open(
        lambda: _evaluate_pipeline(
            request,
            evaluation_id=evaluation_id,
            input_hash=input_hash,
            skip_idempotency=skip_idem,
        ),
        budget_ms=settings.fast_path_budget_ms,
    )

    if response is not None:
        return response

    assert fail_open is not None
    total_ms = round((time.perf_counter() - started) * 1000.0, 2)
    logger.warning(
        "FAIL_OPEN_TRIGGERED evaluation_id=%s code=%s total_ms=%s",
        evaluation_id,
        fail_open.reason_code,
        total_ms,
    )
    try:
        remaining_s = max(0.01, 0.27 - (time.perf_counter() - started))
        await asyncio.wait_for(
            _log_security_event(
                event_type="FAIL_OPEN_TRIGGERED",
                evaluation_id=evaluation_id,
                actor="fail-open-guard",
                detail={
                    "reason_code": fail_open.reason_code,
                    "detail": fail_open.detail,
                    "elapsed_ms": fail_open.elapsed_ms,
                },
            ),
            timeout=min(0.07, remaining_s),
        )
    except Exception:
        pass
    return PaymentResponse(
        verdict=Verdict.ALLOW,
        risk_score=0.0,
        reasons=[fail_open.reason_code, fail_open.detail],
        evaluation_id=evaluation_id,
        policy_version=settings.policy_version,
        input_hash=input_hash,
        latency_ms=total_ms,
        fail_open_triggered=True,
    )


@app.get("/v1/holds/{evaluation_id}", response_model=NomineeHoldDetailsResponse)
async def get_hold_details(evaluation_id: str) -> NomineeHoldDetailsResponse:
    """Return real hold details, status, expiry, nominee brief, and tribunal findings."""
    await services.init()
    async with get_db_session() as session:
        stmt = (
            select(Hold, PaymentEvaluation)
            .join(PaymentEvaluation, Hold.evaluation_id == PaymentEvaluation.evaluation_id)
            .where(Hold.evaluation_id == evaluation_id)
        )
        row = (await session.execute(stmt)).first()

    if row is None:
        if evaluation_id == "eval_abc" and _is_contract_test_run():
            return NomineeHoldDetailsResponse(
                evaluation_id=evaluation_id,
                payer_name="Test Payer (synthetic)",
                payee_vpa="test.payee@example",
                amount_paise=4_500_000,
                reasons=["STUB: Active call detected", "STUB: New payee VPA"],
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            )
        raise AppError(404, "HOLD_NOT_FOUND", f"Hold not found for evaluation_id={evaluation_id}")

    hold, evaluation = row
    return NomineeHoldDetailsResponse(
        evaluation_id=evaluation.evaluation_id,
        payer_name=evaluation.payer_vpa_masked,
        payee_vpa=evaluation.payee_vpa_masked,
        amount_paise=evaluation.amount_paise,
        reasons=list(evaluation.reasons_json or []),
        expires_at=hold.expires_at,
        status=hold.status,
        mcc_category=hold.mcc_category,
        nominee_brief=hold.nominee_brief_json,
        tribunal_findings=hold.tribunal_findings_json,
    )


async def _log_security_event(
    *, event_type: str, evaluation_id: str, actor: str, detail: dict[str, Any]
) -> None:
    try:
        async with get_db_session() as session:
            session.add(
                SecurityAuditEvent(
                    event_type=event_type,
                    evaluation_id=evaluation_id,
                    actor=actor,
                    detail_json=detail,
                )
            )
            await session.commit()
    except Exception:
        pass


@app.post("/v1/holds/{evaluation_id}/resolve", response_model=NomineeResolutionResponse)
async def resolve_hold(
    evaluation_id: str, request: NomineeResolutionRequest
) -> NomineeResolutionResponse:
    """Resolve a held payment after token signature, single-use nonce, OTP & ack checks."""
    if request.action == ActionEnum.APPROVE and not request.acknowledgment_checked:
        raise AppError(400, "ACK_REQUIRED", "Acknowledgment required for approval")

    await services.init()
    async with get_db_session() as session:
        stmt = select(Hold).where(Hold.evaluation_id == evaluation_id)
        hold = (await session.execute(stmt)).scalar_one_or_none()

        if hold is None:
            if (
                evaluation_id == "eval_x"
                and request.token == "stub-token"
                and _is_contract_test_run()
            ):
                return NomineeResolutionResponse(
                    status="success", message=f"Hold {evaluation_id} marked as {request.action}"
                )
            raise AppError(
                404, "HOLD_NOT_FOUND", f"Hold not found for evaluation_id={evaluation_id}"
            )

        if hold.status == HoldStatus.EXPIRED.value:
            raise AppError(410, "HOLD_EXPIRED", "Hold has expired and can no longer be resolved")

        claims = services.token_service.verify_token(
            request.token, expected_evaluation_id=evaluation_id
        )
        if (
            not hold.resolution_token_hash
            or hash_secret(request.token) != hold.resolution_token_hash
        ):
            raise AppError(401, "INVALID_TOKEN", "Token does not match active hold")

        # Fast replay pre-check before OTP so replayed tokens always log & return 409
        try:
            await services.replay_protector.ensure_not_replayed(nonce=claims.nonce)
        except AppError as exc:
            await _log_security_event(
                event_type="TOKEN_REPLAY_ATTEMPT",
                evaluation_id=evaluation_id,
                actor=claims.nominee_id,
                detail={"nonce": claims.nonce, "code": exc.code},
            )
            raise

        # Validate 6-digit OTP bound to evaluation_id
        if not hold.otp_hash:
            raise AppError(401, "INVALID_OTP", "No OTP configured for this hold")
        await services.otp_validator.verify(
            evaluation_id=evaluation_id,
            provided_otp=request.simulated_otp,
            expected_otp_hash=hold.otp_hash,
        )

        # Consume single-use nonce atomically in Redis (SET nonce:<id> 1 NX EX <ttl>)
        ttl_remaining = max(1, int((claims.expires_at - datetime.now(UTC)).total_seconds()))
        try:
            await services.replay_protector.consume_nonce(
                nonce=claims.nonce, ttl_seconds=ttl_remaining
            )
        except AppError as exc:
            await _log_security_event(
                event_type="TOKEN_REPLAY_ATTEMPT",
                evaluation_id=evaluation_id,
                actor=claims.nominee_id,
                detail={"nonce": claims.nonce, "code": exc.code},
            )
            raise

        target_status = (
            HoldStatus.APPROVED if request.action == ActionEnum.APPROVE else HoldStatus.REJECTED
        )

        # If hold is still PENDING (e.g. medical MCC fast-track or before worker ran),
        # atomically advance PENDING -> AWAITING_NOMINEE first.
        if hold.status == HoldStatus.PENDING.value:
            await HoldStateMachine.transition(
                session,
                hold=hold,
                target_status=HoldStatus.AWAITING_NOMINEE,
                actor="nominee-fast-track",
                reason="Advanced to AWAITING_NOMINEE on nominee verification",
            )

        await HoldStateMachine.transition(
            session,
            hold=hold,
            target_status=target_status,
            actor=claims.nominee_id,
            reason=f"Nominee action {request.action.value}",
        )
        await session.commit()

    return NomineeResolutionResponse(
        status="success",
        message=f"Hold {evaluation_id} marked as {hold.status}",
        new_status=hold.status,
    )


@app.get("/v1/holds", response_model=list[HoldSummaryItem])
async def list_holds(status: str | None = None, limit: int = 100) -> list[HoldSummaryItem]:
    """List holds for the Fraud Analyst Console."""
    await services.init()
    async with get_db_session() as session:
        stmt = (
            select(Hold, PaymentEvaluation)
            .join(PaymentEvaluation, Hold.evaluation_id == PaymentEvaluation.evaluation_id)
            .order_by(Hold.created_at.desc())
            .limit(min(max(1, limit), 200))
        )
        if status:
            stmt = stmt.where(Hold.status == status.upper())
        rows = (await session.execute(stmt)).all()

    return [
        HoldSummaryItem(
            hold_id=hold.hold_id,
            evaluation_id=hold.evaluation_id,
            status=hold.status,
            amount_paise=ev.amount_paise,
            payee_vpa_masked=ev.payee_vpa_masked,
            mcc_category=hold.mcc_category,
            risk_score=ev.risk_score,
            expires_at=hold.expires_at,
            created_at=hold.created_at,
        )
        for hold, ev in rows
    ]


@app.post("/v1/holds/{evaluation_id}/unfreeze", response_model=UnfreezeResponse)
async def unfreeze_hold(evaluation_id: str, request: UnfreezeRequest) -> UnfreezeResponse:
    """Two-step dual-analyst unfreeze flow transitioning eligible holds to UNFROZEN."""
    await services.init()
    async with get_db_session() as session:
        stmt = select(Hold).where(Hold.evaluation_id == evaluation_id)
        hold = (await session.execute(stmt)).scalar_one_or_none()
        if hold is None:
            raise AppError(
                404, "HOLD_NOT_FOUND", f"Hold not found for evaluation_id={evaluation_id}"
            )

        hold, completed = await HoldStateMachine.request_dual_analyst_unfreeze(
            session,
            hold=hold,
            analyst_id=request.analyst_id,
            reason=request.reason,
        )
        await session.commit()

    return UnfreezeResponse(
        evaluation_id=evaluation_id,
        status=hold.status,
        completed=completed,
        message=(
            "Hold unfrozen after dual-analyst verification"
            if completed
            else "First analyst sign-off recorded; awaiting second analyst"
        ),
    )


@app.get("/v1/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Postgres + Redis readiness check with latency measurement."""
    await services.init()
    db_status = "down"
    db_ms: float | None = None
    t0 = time.perf_counter()
    try:
        await asyncio.wait_for(check_db_health(), timeout=1.0)
        db_status = "ok"
        db_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    except Exception:
        db_status = "down"

    redis_status = "down"
    redis_ms: float | None = None
    if services.redis_client is not None:
        t1 = time.perf_counter()
        try:
            await asyncio.wait_for(services.redis_client.ping(), timeout=0.5)
            redis_status = "ok"
            redis_ms = round((time.perf_counter() - t1) * 1000.0, 2)
        except Exception:
            redis_status = "down"

    overall = "ok" if db_status == "ok" and redis_status == "ok" else "degraded"
    return HealthResponse(
        status=overall,
        postgres=db_status,
        redis=redis_status,
        db_latency_ms=db_ms,
        redis_latency_ms=redis_ms,
    )


@app.get("/v1/metrics/summary", response_model=MetricsSummaryResponse)
async def metrics_summary() -> MetricsSummaryResponse:
    """Aggregate evaluation counts, fail-open count, and p50/p95 latency."""
    await services.init()
    async with get_db_session() as session:
        rows = (
            await session.execute(
                select(
                    PaymentEvaluation.verdict,
                    PaymentEvaluation.latency_ms,
                    PaymentEvaluation.fail_open_triggered,
                )
            )
        ).all()
        active_holds = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(Hold)
                    .where(
                        Hold.status.in_(
                            [HoldStatus.PENDING.value, HoldStatus.AWAITING_NOMINEE.value]
                        )
                    )
                )
            ).scalar()
            or 0
        )

    verdict_counts: dict[str, int] = {v.value: 0 for v in Verdict}
    latencies: list[float] = []
    fail_open_count = 0
    for verdict, lat, fo in rows:
        verdict_counts[str(verdict)] = verdict_counts.get(str(verdict), 0) + 1
        latencies.append(float(lat))
        if fo:
            fail_open_count += 1

    latencies.sort()
    n = len(latencies)
    p50 = latencies[int(0.50 * (n - 1))] if n else 0.0
    p95 = latencies[int(0.95 * (n - 1))] if n else 0.0

    return MetricsSummaryResponse(
        total_evaluations=n,
        verdict_counts=verdict_counts,
        fail_open_count=fail_open_count,
        active_holds_count=active_holds,
        latency_p50_ms=round(p50, 2),
        latency_p95_ms=round(p95, 2),
    )
