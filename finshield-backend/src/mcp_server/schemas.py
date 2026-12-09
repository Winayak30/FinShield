"""Pydantic models returned by MCP tools to the tribunal agents."""

from pydantic import BaseModel, ConfigDict, Field


class DeviceTelemetry(BaseModel):
    model_config = ConfigDict(frozen=True)

    remote_access_tool_detected: bool = False
    remote_access_tool_name: str | None = None
    screen_share_active: bool = False
    call_in_progress: bool = False
    accessibility_service_abuse: bool = False
    new_device: bool = False
    device_age_days: int = 0
    source: str = "finshield-mobile-sdk-v2.4"
    confidence: float = Field(default=0.95, ge=0.0, le=1.0)


class BaselineSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    sample_count: int = 0
    amount_mean_paise: int = 0
    amount_std_paise: int = 0
    known_payee_count: int = 0
    active_hours_start: int = 8
    active_hours_end: int = 22
    is_cold_start: bool = True
    data_source: str = "postgres"


class PayeeProfile(BaseModel):
    model_config = ConfigDict(frozen=True)

    payee_vpa_masked: str
    known_to_payer: bool = False
    prior_tx_count: int = 0
    blacklisted: bool = False
    risk_flags: list[str] = Field(default_factory=list)
    data_source: str = "postgres"


class PaymentHistorySummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_tx_30d: int = 0
    total_amount_paise_30d: int = 0
    new_payee_tx_7d: int = 0
    recent_hold_count_30d: int = 0
    avg_amount_paise_30d: int = 0
    data_source: str = "postgres"
