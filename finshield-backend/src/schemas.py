from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

# UPI VPA: <handle>@<psp>. Handle 2-256 chars, PSP alphabetic start.
VPA_PATTERN = r"^[A-Za-z0-9._-]{2,256}@[A-Za-z][A-Za-z0-9]{1,63}$"


class ActionEnum(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"


class Verdict(StrEnum):
    ALLOW = "ALLOW"
    STEP_UP = "STEP_UP"
    HOLD = "HOLD"
    BLOCK = "BLOCK"


class DeviceSignalsInput(BaseModel):
    """Optional client telemetry signals passed by the host SDK."""

    remote_access_tool_detected: bool = False
    remote_access_tool_name: str | None = None
    screen_share_active: bool = False
    call_in_progress: bool = False
    accessibility_service_abuse: bool = False
    overlay_detected: bool = False
    new_device: bool = False
    device_age_days: int = Field(default=365, ge=0)


class PaymentRequest(BaseModel):
    idempotency_key: str = Field(
        ..., min_length=1, description="Transport metadata; excluded from input_hash"
    )
    payer_vpa: str = Field(..., pattern=VPA_PATTERN, description="Payer's UPI ID")
    payee_vpa: str = Field(..., pattern=VPA_PATTERN, description="Payee's UPI ID")
    amount_paise: int = Field(..., gt=0, description="Transaction amount in paise (INR x 100)")
    merchant_mcc: str | None = Field(
        default=None, description="4-digit ISO 18245 Merchant Category Code (e.g. 8062, 5912)"
    )
    memo: str = Field(default="", description="Optional payment note/memo")
    nominee_id: str | None = Field(default=None, description="Registered trusted nominee ID")
    device_signals: DeviceSignalsInput | None = Field(
        default=None, description="Optional mobile SDK device & session signals"
    )


class PaymentResponse(BaseModel):
    verdict: Verdict
    risk_score: float = Field(..., ge=0, le=1)
    reasons: list[str]
    evaluation_id: str | None = None
    policy_version: str
    input_hash: str = Field(..., description="sha256 hex over the canonical decision inputs")
    latency_ms: float | None = None
    fail_open_triggered: bool = False
    mcc_category: str | None = None
    resolution_token: str | None = None
    simulated_otp: str | None = None


class NomineeHoldDetailsResponse(BaseModel):
    evaluation_id: str
    payer_name: str
    payee_vpa: str
    amount_paise: int
    reasons: list[str]
    expires_at: datetime
    status: str = "PENDING"
    mcc_category: str | None = None
    nominee_brief: dict[str, Any] | None = None
    tribunal_findings: dict[str, Any] | None = None


class NomineeResolutionRequest(BaseModel):
    token: str
    action: ActionEnum
    simulated_otp: str = Field(..., pattern=r"^[0-9]{6}$")
    acknowledgment_checked: bool


class NomineeResolutionResponse(BaseModel):
    status: str
    message: str
    new_status: str | None = None


class HoldSummaryItem(BaseModel):
    hold_id: str
    evaluation_id: str
    status: str
    amount_paise: int
    payee_vpa_masked: str
    mcc_category: str | None = None
    risk_score: float
    expires_at: datetime
    created_at: datetime


class UnfreezeRequest(BaseModel):
    analyst_id: str = Field(..., min_length=1)
    reason: str = Field(..., min_length=3)


class UnfreezeResponse(BaseModel):
    evaluation_id: str
    status: str
    completed: bool
    message: str


class HealthResponse(BaseModel):
    status: str
    postgres: str
    redis: str
    db_latency_ms: float | None = None
    redis_latency_ms: float | None = None


class MetricsSummaryResponse(BaseModel):
    total_evaluations: int
    verdict_counts: dict[str, int]
    fail_open_count: int
    active_holds_count: int
    latency_p50_ms: float
    latency_p95_ms: float
