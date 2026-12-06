"""Single-definition read-only MCP tools and typed Pydantic outputs (FR-601)."""

from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field


class DeviceTelemetry(BaseModel):
    """Read-only device and session telemetry for DeviceCompromiseAnalyst."""

    model_config = ConfigDict(frozen=True)

    remote_access_tool_detected: bool = False
    remote_access_tool_name: str | None = None
    screen_share_active: bool = False
    call_in_progress: bool = False
    accessibility_service_abuse: bool = False
    new_device: bool = False
    device_age_days: int = 0
    sdk_source: str = "unknown"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class PaymentHistorySummary(BaseModel):
    """Aggregated payment history (no raw rows) for SocialEngineeringAnalyst."""

    model_config = ConfigDict(frozen=True)

    total_tx_30d: int = 0
    total_amount_paise_30d: int = 0
    new_payee_tx_7d: int = 0
    recent_hold_count_30d: int = 0
    avg_amount_paise_30d: int = 0


class BaselineSummary(BaseModel):
    """90-day behavioral baseline stats for both specialists."""

    model_config = ConfigDict(frozen=True)

    sample_count: int = 0
    amount_mean_paise: int = 0
    amount_std_paise: int = 0
    known_payee_count: int = 0
    active_hours_start: int = 8
    active_hours_end: int = 22
    is_cold_start: bool = True


class PayeeProfile(BaseModel):
    """Payee familiarity and blacklist status for SocialEngineeringAnalyst."""

    model_config = ConfigDict(frozen=True)

    payee_vpa_masked: str
    known_to_payer: bool = False
    prior_tx_count: int = 0
    blacklisted: bool = False
    risk_flags: list[str] = Field(default_factory=list)


class MCPDataSource(Protocol):
    """Backend read-only data provider resolved from server-side identity."""

    async def fetch_device_telemetry(self, *, hold_id: str, user_id: str) -> DeviceTelemetry: ...

    async def fetch_payment_history_summary(self, *, user_id: str) -> PaymentHistorySummary: ...

    async def fetch_baseline_summary(self, *, user_id: str) -> BaselineSummary: ...

    async def fetch_payee_profile(self, *, user_id: str, payee_vpa: str) -> PayeeProfile: ...


async def get_device_telemetry(
    data_source: MCPDataSource, *, hold_id: str, user_id: str
) -> DeviceTelemetry:
    """Single canonical implementation of get_device_telemetry."""
    return await data_source.fetch_device_telemetry(hold_id=hold_id, user_id=user_id)


async def get_payment_history_summary(
    data_source: MCPDataSource, *, user_id: str
) -> PaymentHistorySummary:
    """Single canonical implementation of get_payment_history_summary."""
    return await data_source.fetch_payment_history_summary(user_id=user_id)


async def get_baseline_summary(
    data_source: MCPDataSource, *, user_id: str
) -> BaselineSummary:
    """Single canonical implementation of get_baseline_summary."""
    return await data_source.fetch_baseline_summary(user_id=user_id)


async def get_payee_profile(
    data_source: MCPDataSource, *, user_id: str, payee_vpa: str
) -> PayeeProfile:
    """Single canonical implementation of get_payee_profile."""
    return await data_source.fetch_payee_profile(user_id=user_id, payee_vpa=payee_vpa)
