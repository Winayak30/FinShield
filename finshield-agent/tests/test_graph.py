"""End-to-end Tribunal graph, retry, deadline, escalation, and worker tests."""

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

import pytest
from pydantic import BaseModel

from src.mcp.server import InMemoryMCPDataSource, InvestigationIdentity, InvestigationMCPSession
from src.tribunal import graph
from src.tribunal.graph import run_tribunal_graph
from src.tribunal.harness import CircuitBreaker, LLMHarness, ModelTier
from src.tribunal.protocols import HoldTransitionResult, InvestigationRecord
from src.tribunal.state import (
    AnalystFinding,
    FastPathSnapshot,
    Flag,
    InvestigationState,
    NomineeBrief,
    ReviewIssue,
    ReviewVerdict,
    ToolCallRef,
    Verdict,
)
from src.tribunal.worker import run_investigation_job

TModel = TypeVar("TModel", bound=BaseModel)


class FakeLLMProvider:
    """Deterministic fake LLM provider for testing Tribunal graph mechanics."""

    def __init__(
        self,
        handler: Callable[[str, str, type[Any], ModelTier], BaseModel],
        *,
        delay_s: float = 0.0,
    ) -> None:
        self._handler = handler
        self._delay_s = delay_s
        self.calls: list[tuple[type[Any], ModelTier]] = []

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: type[TModel],
        model_tier: ModelTier,
        cache_key: str | None = None,
    ) -> tuple[TModel, int, int, int]:
        if self._delay_s > 0:
            await asyncio.sleep(self._delay_s)
        self.calls.append((response_schema, model_tier))
        model = self._handler(system_prompt, user_prompt, response_schema, model_tier)
        return model, 200, 100, 80  # type: ignore[return-value]


class InMemoryHoldService:
    def __init__(self, *, initial_state: str = "PENDING") -> None:
        self.state = initial_state
        self.notifications: list[NomineeBrief] = []
        self.escalations: list[str] = []

    async def transition_to_awaiting_nominee(
        self,
        *,
        hold_id: str,
        actor: str,
        brief: NomineeBrief,
        final_risk: float,
    ) -> HoldTransitionResult:
        assert actor == "tribunal-worker"
        if self.state != "PENDING":
            return HoldTransitionResult(
                applied=False, current_state=self.state, reason="Hold not PENDING"
            )
        self.state = "AWAITING_NOMINEE"
        return HoldTransitionResult(applied=True, current_state=self.state)

    async def create_analyst_escalation_task(
        self,
        *,
        hold_id: str,
        investigation_id: str,
        reason: str,
        final_risk: float,
    ) -> None:
        self.escalations.append(investigation_id)

    async def notify_nominee_and_emit_sse(
        self,
        *,
        hold_id: str,
        evaluation_id: str,
        brief: NomineeBrief,
    ) -> None:
        self.notifications.append(brief)


class InMemoryInvestigationRepo:
    def __init__(self) -> None:
        self.records: dict[str, InvestigationRecord] = {}

    async def get_by_hold_id(self, hold_id: str) -> InvestigationRecord | None:
        return self.records.get(hold_id)

    async def save_investigation(self, record: InvestigationRecord) -> None:
        self.records[record.hold_id] = record


def _snapshot(risk: float = 0.80, memo: str = "urgent customs fee") -> FastPathSnapshot:
    return FastPathSnapshot(
        verdict=Verdict.HOLD,
        risk_score=risk,
        reasons=["Active call detected", "New payee VPA"],
        compromise_classification="SUSPECTED",
        compromise_rationale=["Active call"],
        input_hash="c" * 64,
        policy_version="v1",
        payer_vpa="payer@okaxis",
        payee_vpa="scam@okicici",
        amount_paise=4_500_000,
        raw_memo=memo,
        device_signals={"call_in_progress": True, "remote_access_tool_detected": True},
    )


def _new_session() -> InvestigationMCPSession:
    return InvestigationMCPSession(
        identity=InvestigationIdentity(
            investigation_id="inv_test",
            hold_id="hold_test",
            user_id="usr_test",
            payee_vpa="scam@okicici",
        ),
        data_source=InMemoryMCPDataSource(
            device_signals={"call_in_progress": True, "remote_access_tool_detected": True}
        ),
    )


def test_normal_completion_raises_risk_and_notifies_nominee():
    session = _new_session()

    def handler(sys_p: str, user_p: str, schema: type[Any], tier: ModelTier) -> BaseModel:
        if schema is AnalystFinding:
            is_social = "SocialEngineeringAnalyst" in sys_p
            agent = "social_engineering" if is_social else "device_compromise"
            entry = next(entry for entry in session.call_log if entry.agent == agent)
            ref = ToolCallRef(
                call_id=entry.call_id,
                tool=entry.tool,
                result_hash=entry.result_hash,
            )
            return AnalystFinding(
                agent=agent,
                risk=0.92 if is_social else 0.70,
                confidence=0.95,
                flags=[Flag.URGENCY] if is_social else [Flag.REMOTE_TOOL],
                reasoning="Coercive language and remote tool.",
                evidence=[ref],
            )
        if schema is ReviewVerdict:
            return ReviewVerdict(passed=True)
        return NomineeBrief(
            reasons=["Urgent transfer under active call"],
            summary={"en": "Hold for nominee check.", "hi": "जांच के लिए रोका गया।"},
            call_first_prompt="Call the payer first.",
        )

    harness = LLMHarness(FakeLLMProvider(handler))
    hold_svc = InMemoryHoldService()
    repo = InMemoryInvestigationRepo()

    state = asyncio.run(
        run_tribunal_graph(
            InvestigationState(
                investigation_id="inv_1",
                hold_id="hold_1",
                evaluation_id="eval_1",
                fast_path=_snapshot(risk=0.80),
            ),
            harness=harness,
            mcp_session=session,
            hold_service=hold_svc,
            repo=repo,
        )
    )
    assert state.status == "COMPLETED"
    assert state.final_risk == 0.92  # max(0.80, 0.92, 0.70)
    assert hold_svc.state == "AWAITING_NOMINEE"
    assert len(hold_svc.notifications) == 1
    assert "hold_1" in repo.records


def test_targeted_retry_cap_exhausted_escalates_and_keeps_hold():
    session = _new_session()

    def handler(sys_p: str, user_p: str, schema: type[Any], tier: ModelTier) -> BaseModel:
        if schema is AnalystFinding:
            is_social = "SocialEngineeringAnalyst" in sys_p
            if is_social:
                # Hallucinate an ungrounded ToolCallRef every time
                return AnalystFinding(
                    agent="social_engineering",
                    risk=0.90,
                    confidence=0.90,
                    flags=[Flag.URGENCY],
                    reasoning="Ungrounded claim.",
                    evidence=[
                        ToolCallRef(call_id="fake", tool="get_payee_profile", result_hash="bad")
                    ],
                )
            return AnalystFinding(
                agent="device_compromise",
                risk=0.60,
                confidence=0.90,
                flags=[],
                reasoning="Grounded.",
                evidence=[],
            )
        return ReviewVerdict(passed=True)

    harness = LLMHarness(FakeLLMProvider(handler))
    hold_svc = InMemoryHoldService()

    state = asyncio.run(
        run_tribunal_graph(
            InvestigationState(
                investigation_id="inv_esc",
                hold_id="hold_esc",
                evaluation_id="eval_esc",
                fast_path=_snapshot(risk=0.75),
            ),
            harness=harness,
            mcp_session=session,
            hold_service=hold_svc,
        )
    )
    assert state.status == "ESCALATED"
    assert state.attempts == {"social_engineering": 2}
    assert hold_svc.state == "PENDING"
    assert hold_svc.escalations == ["inv_esc"]
    assert state.brief is not None and state.brief.independently_reviewed is False


def test_worker_deduplicates_retry_targets_and_budgets_both_specialists():
    def handler(sys_p: str, user_p: str, schema: type[Any], tier: ModelTier) -> BaseModel:
        if schema is AnalystFinding:
            is_social = "SocialEngineeringAnalyst" in sys_p
            return AnalystFinding(
                agent="social_engineering" if is_social else "device_compromise",
                risk=0.85,
                confidence=0.9,
                flags=[],
                reasoning="Needs review.",
                evidence=[],
            )
        return ReviewVerdict(
            passed=False,
            issues=[
                ReviewIssue(target_agent="social_engineering", kind="OTHER", detail="Retry."),
                ReviewIssue(target_agent="device_compromise", kind="OTHER", detail="Retry."),
            ],
            retry_targets=["social_engineering", "device_compromise", "social_engineering"],
        )

    provider = FakeLLMProvider(handler)
    state = asyncio.run(
        run_investigation_job(
            hold_id="hold_both",
            evaluation_id="eval_both",
            user_id="usr_1",
            fast_path=_snapshot(),
            harness=LLMHarness(provider),
            data_source=InMemoryMCPDataSource(),
        )
    )

    assert state is not None and state.status == "ESCALATED"
    assert state.attempts == {"social_engineering": 2, "device_compromise": 2}
    assert provider.calls.count((AnalystFinding, "strong")) == 4


def test_deadline_timeout_and_cancelled_hold_refusal():
    session = _new_session()

    def handler(sys_p: str, user_p: str, schema: type[Any], tier: ModelTier) -> BaseModel:
        return ReviewVerdict(passed=True)

    harness = LLMHarness(FakeLLMProvider(handler, delay_s=0.5))
    hold_svc = InMemoryHoldService(initial_state="CANCELLED_BY_PAYER")

    state = asyncio.run(
        run_tribunal_graph(
            InvestigationState(
                investigation_id="inv_to",
                hold_id="hold_to",
                evaluation_id="eval_to",
                fast_path=_snapshot(risk=0.78),
            ),
            harness=harness,
            mcp_session=session,
            hold_service=hold_svc,
            deadline_seconds=0.05,
        )
    )
    assert state.status == "FALLBACK"
    assert hold_svc.state == "CANCELLED_BY_PAYER"
    assert hold_svc.notifications == []


def test_specialist_failure_cancels_sibling_before_fallback(monkeypatch: pytest.MonkeyPatch):
    async def run():
        device_started = asyncio.Event()
        device_stopped = asyncio.Event()

        async def fail_social(*args, **kwargs):
            await device_started.wait()
            raise RuntimeError("Provider unavailable")

        async def wait_for_device(*args, **kwargs):
            device_started.set()
            try:
                await asyncio.Future()
            finally:
                device_stopped.set()

        monkeypatch.setattr(graph, "run_social_engineering_analyst", fail_social)
        monkeypatch.setattr(graph, "run_device_compromise_analyst", wait_for_device)

        state = await run_tribunal_graph(
            InvestigationState(
                investigation_id="inv_error",
                hold_id="hold_error",
                evaluation_id="eval_error",
                fast_path=_snapshot(),
            ),
            harness=LLMHarness(FakeLLMProvider(lambda *_: ReviewVerdict(passed=True))),
            mcp_session=_new_session(),
            deadline_seconds=1,
        )

        assert state.status == "FALLBACK"
        assert device_stopped.is_set()

    asyncio.run(run())


def test_circuit_breaker_open_routes_to_fallback():
    session = _new_session()
    breaker = CircuitBreaker(failure_threshold=1)
    breaker.record_failure()
    harness = LLMHarness(
        FakeLLMProvider(lambda *_: ReviewVerdict(passed=True)),
        circuit_breaker=breaker,
    )
    state = asyncio.run(
        run_tribunal_graph(
            InvestigationState(
                investigation_id="inv_cb",
                hold_id="hold_cb",
                evaluation_id="eval_cb",
                fast_path=_snapshot(),
            ),
            harness=harness,
            mcp_session=session,
        )
    )
    assert state.status == "FALLBACK"
    assert state.brief is not None and state.brief.independently_reviewed is False


def test_worker_idempotency_noops_duplicate_hold_id():
    repo = InMemoryInvestigationRepo()
    hold_svc = InMemoryHoldService()

    def handler(sys_p: str, user_p: str, schema: type[Any], tier: ModelTier) -> BaseModel:
        if schema is AnalystFinding:
            is_social = "SocialEngineeringAnalyst" in sys_p
            return AnalystFinding(
                agent="social_engineering" if is_social else "device_compromise",
                risk=0.85,
                confidence=0.9,
                flags=[],
                reasoning="Ok",
                evidence=[],
            )
        if schema is ReviewVerdict:
            return ReviewVerdict(passed=True)
        return NomineeBrief(
            reasons=["Hold"],
            summary={"en": "Held", "hi": "रोका गया"},
            call_first_prompt="Call first",
        )

    harness = LLMHarness(FakeLLMProvider(handler))
    first = asyncio.run(
        run_investigation_job(
            hold_id="hold_idem",
            evaluation_id="eval_idem",
            user_id="usr_1",
            fast_path=_snapshot(),
            harness=harness,
            data_source=InMemoryMCPDataSource(),
            repo=repo,
            hold_service=hold_svc,
        )
    )
    second = asyncio.run(
        run_investigation_job(
            hold_id="hold_idem",
            evaluation_id="eval_idem",
            user_id="usr_1",
            fast_path=_snapshot(),
            harness=harness,
            data_source=InMemoryMCPDataSource(),
            repo=repo,
            hold_service=hold_svc,
        )
    )
    assert first is not None and first.status == "COMPLETED"
    assert second is None
