"""Local FastAPI test server for the FinShield Agent Tribunal (Swagger UI at /docs)."""

import os
from typing import Any, TypeVar

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from src.mcp.server import InMemoryMCPDataSource
from src.tribunal.gemini_provider import GeminiLLMProvider
from src.tribunal.harness import LLMHarness, ModelTier
from src.tribunal.protocols import HoldTransitionResult, InvestigationRecord
from src.tribunal.state import (
    AnalystFinding,
    FastPathSnapshot,
    Flag,
    NomineeBrief,
    ReviewVerdict,
    Verdict,
)
from src.tribunal.worker import run_investigation_job

load_dotenv()

TModel = TypeVar("TModel", bound=BaseModel)

app = FastAPI(
    title="FinShield Agent Tribunal (Local Test Server)",
    version="0.1.0",
    description="Interactive test server for the FinShield multi-agent tribunal and MCP layer.",
)


class InvestigateRequest(BaseModel):
    hold_id: str = Field(default="hold_demo_1")
    evaluation_id: str = Field(default="eval_demo_1")
    user_id: str = Field(default="usr_demo_1")
    payer_vpa: str = Field(default="alice.sharma@okaxis")
    payee_vpa: str = Field(default="unknown.collector@okicici")
    amount_paise: int = Field(default=4_500_000, gt=0)
    fast_path_risk: float = Field(default=0.82, ge=0.0, le=1.0)
    raw_memo: str = Field(default="urgent customs clearance fee")
    remote_access_tool_detected: bool = Field(default=True)
    remote_access_tool_name: str | None = Field(default="AnyDesk")
    call_in_progress: bool = Field(default=True)
    screen_share_active: bool = Field(default=False)
    use_live_gemini: bool = Field(
        default=False,
        description="Use live Gemini with GEMINI_API_KEY. The default uses the demo provider.",
    )


class _InMemoryRepo:
    def __init__(self) -> None:
        self.records: dict[str, InvestigationRecord] = {}

    async def get_by_hold_id(self, hold_id: str) -> InvestigationRecord | None:
        return self.records.get(hold_id)

    async def save_investigation(self, record: InvestigationRecord) -> None:
        self.records[record.hold_id] = record


class _InMemoryHoldService:
    def __init__(self) -> None:
        self.states: dict[str, str] = {}
        self.escalations: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []

    async def transition_to_awaiting_nominee(
        self, *, hold_id: str, actor: str, brief: NomineeBrief, final_risk: float
    ) -> HoldTransitionResult:
        current = self.states.get(hold_id, "PENDING")
        if current != "PENDING":
            return HoldTransitionResult(applied=False, current_state=current, reason="Not PENDING")
        self.states[hold_id] = "AWAITING_NOMINEE"
        return HoldTransitionResult(applied=True, current_state="AWAITING_NOMINEE")

    async def create_analyst_escalation_task(
        self, *, hold_id: str, investigation_id: str, reason: str, final_risk: float
    ) -> None:
        self.states.setdefault(hold_id, "PENDING")
        self.escalations.append(
            {
                "hold_id": hold_id,
                "investigation_id": investigation_id,
                "reason": reason,
                "final_risk": final_risk,
            }
        )

    async def notify_nominee_and_emit_sse(
        self, *, hold_id: str, evaluation_id: str, brief: NomineeBrief
    ) -> None:
        self.notifications.append(
            {"hold_id": hold_id, "evaluation_id": evaluation_id, "brief": brief.model_dump()}
        )


class _DemoLLMProvider:
    """Offline rule-aware structured LLM provider for local Swagger/curl testing."""

    def __init__(self, *, has_rat: bool, has_call: bool, memo: str) -> None:
        self._has_rat = has_rat
        self._has_call = has_call
        self._memo = memo.lower()

    async def generate_structured(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        response_schema: type[TModel],
        model_tier: ModelTier,
        cache_key: str | None = None,
    ) -> tuple[TModel, int, int, int]:
        if response_schema is AnalystFinding:
            is_social = "SocialEngineeringAnalyst" in system_prompt
            if is_social:
                urgent = any(w in self._memo for w in ("urgent", "arrest", "customs", "police"))
                flags = [Flag.NEW_PAYEE]
                if urgent:
                    flags.append(Flag.URGENCY)
                if "arrest" in self._memo:
                    flags.append(Flag.DIGITAL_ARREST)
                finding = AnalystFinding(
                    agent="social_engineering",
                    risk=0.91 if urgent else 0.72,
                    confidence=0.90,
                    flags=flags,
                    reasoning=(
                        "Coercive urgency markers with first-time payee."
                        if urgent
                        else "First-time payee above typical baseline."
                    ),
                    evidence=[],
                )
            else:
                flags = []
                if self._has_rat:
                    flags.append(Flag.REMOTE_TOOL)
                if self._has_call:
                    flags.append(Flag.ACTIVE_CALL)
                finding = AnalystFinding(
                    agent="device_compromise",
                    risk=0.95 if (self._has_rat and self._has_call) else 0.55,
                    confidence=0.94,
                    flags=flags,
                    reasoning=(
                        "Remote access tool active alongside live telephony call."
                        if self._has_rat
                        else "No remote access tool detected."
                    ),
                    evidence=[],
                )
            return finding, 320, 210, 95  # type: ignore[return-value]

        if response_schema is ReviewVerdict:
            return ReviewVerdict(passed=True), 240, 180, 40  # type: ignore[return-value]

        brief = NomineeBrief(
            reasons=[
                "First-time recipient with urgent payment memo",
                "Active call / remote-access risk signals detected"
                if self._has_rat
                else "Unusual transfer pattern",
            ],
            summary={
                "en": (
                    "FinShield held this transfer for nominee verification "
                    "due to high-risk scam indicators."
                ),
                "hi": "उच्च जोखिम संकेतों के कारण FinShield ने इस भुगतान को नॉमिनी सत्यापन के लिए रोका है।",
            },
            call_first_prompt="Call the payer on their known number before approving this payment.",
            requires_ack=True,
            independently_reviewed=True,
        )
        return brief, 260, 190, 110  # type: ignore[return-value]


_REPO = _InMemoryRepo()
_HOLD_SERVICE = _InMemoryHoldService()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "finshield-agent"}


@app.post("/tribunal/investigate")
async def investigate(req: InvestigateRequest) -> dict[str, Any]:
    if req.use_live_gemini:
        if not os.environ.get("GEMINI_API_KEY"):
            raise HTTPException(status_code=400, detail="GEMINI_API_KEY is not set")
        provider: Any = GeminiLLMProvider()
    else:
        provider = _DemoLLMProvider(
            has_rat=req.remote_access_tool_detected,
            has_call=req.call_in_progress,
            memo=req.raw_memo,
        )

    harness = LLMHarness(provider)
    snapshot = FastPathSnapshot(
        verdict=Verdict.HOLD,
        risk_score=req.fast_path_risk,
        reasons=[
            "Active call detected" if req.call_in_progress else "Unusual amount",
            f"RAT detected ({req.remote_access_tool_name})"
            if req.remote_access_tool_detected
            else "New payee VPA",
        ],
        compromise_classification="CONFIRMED"
        if (req.remote_access_tool_detected and req.call_in_progress)
        else "NONE",
        input_hash="demo_" + req.hold_id,
        policy_version="v1",
        payer_vpa=req.payer_vpa,
        payee_vpa=req.payee_vpa,
        amount_paise=req.amount_paise,
        raw_memo=req.raw_memo,
        device_signals={
            "remote_access_tool_detected": req.remote_access_tool_detected,
            "remote_access_tool_name": req.remote_access_tool_name,
            "call_in_progress": req.call_in_progress,
            "screen_share_active": req.screen_share_active,
        },
    )
    data_source = InMemoryMCPDataSource(device_signals=snapshot.device_signals)

    result = await run_investigation_job(
        hold_id=req.hold_id,
        evaluation_id=req.evaluation_id,
        user_id=req.user_id,
        fast_path=snapshot,
        harness=harness,
        data_source=data_source,
        repo=_REPO,
        hold_service=_HOLD_SERVICE,
    )
    if result is None:
        existing = await _REPO.get_by_hold_id(req.hold_id)
        return {
            "duplicate_noop": True,
            "hold_state": _HOLD_SERVICE.states.get(req.hold_id, "UNKNOWN"),
            "investigation": existing,
        }

    return {
        "duplicate_noop": False,
        "hold_state": _HOLD_SERVICE.states.get(req.hold_id, "PENDING"),
        "investigation": result.model_dump(mode="json"),
        "metrics": {
            "prompt_tokens": harness.metrics.prompt_tokens,
            "cached_tokens": harness.metrics.cached_tokens,
            "completion_tokens": harness.metrics.completion_tokens,
            "total_cost_usd": round(harness.metrics.total_cost_usd, 6),
        },
    }


@app.get("/tribunal/investigations/{hold_id}")
async def get_investigation(hold_id: str) -> dict[str, Any]:
    record = await _REPO.get_by_hold_id(hold_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"No investigation found for hold_id={hold_id}")
    return {
        "hold_state": _HOLD_SERVICE.states.get(hold_id, "UNKNOWN"),
        "record": record,
    }
