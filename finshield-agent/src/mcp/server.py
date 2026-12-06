
"""MCP server session with identity binding, tool-call budget, and immutable audit log."""

import hashlib
import json
import uuid
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace
from pydantic import BaseModel

from src.mcp.tools import (
    MCPDataSource,
    get_baseline_summary,
    get_device_telemetry,
    get_payee_profile,
    get_payment_history_summary,
)
from src.tribunal.state import ToolCallRef

_tracer = trace.get_tracer("finshield.mcp")

FORBIDDEN_IDENTITY_ARGS = frozenset({"user_id", "session_id", "payer_id", "payer_vpa"})

TOOL_ALLOWLIST: dict[str, frozenset[str]] = {
    "social_engineering": frozenset(
        {"get_payment_history_summary", "get_baseline_summary", "get_payee_profile"}
    ),
    "device_compromise": frozenset({"get_device_telemetry", "get_baseline_summary"}),
}


class MCPSecurityError(ValueError):
    """Raised when a tool call violates identity binding or role least-privilege."""


class MCPBudgetExceededError(RuntimeError):
    """Raised when an investigation exceeds its per-investigation tool-call budget."""


@dataclass(frozen=True)
class ToolCallLogEntry:
    """Immutable audit entry for every MCP tool invocation (FR-604)."""

    call_id: str
    investigation_id: str
    agent: str
    tool: str
    args: dict[str, Any]
    result_hash: str


@dataclass(frozen=True)
class InvestigationIdentity:
    """Server-side bound identity for one investigation session (FR-602)."""

    investigation_id: str
    hold_id: str
    user_id: str
    payee_vpa: str


class InMemoryMCPDataSource:
    """Default read-only data source for local runs and unit tests."""

    def __init__(
        self,
        *,
        device_signals: dict[str, Any] | None = None,
        known_payees: set[str] | None = None,
        blacklisted_payees: set[str] | None = None,
    ) -> None:
        self._device_signals = device_signals or {}
        self._known_payees = known_payees or set()
        self._blacklisted_payees = blacklisted_payees or set()

    async def fetch_device_telemetry(self, *, hold_id: str, user_id: str) -> Any:
        from src.mcp.tools import DeviceTelemetry

        s = self._device_signals
        return DeviceTelemetry(
            remote_access_tool_detected=bool(s.get("remote_access_tool_detected", False)),
            remote_access_tool_name=s.get("remote_access_tool_name"),
            screen_share_active=bool(s.get("screen_share_active", False)),
            call_in_progress=bool(s.get("call_in_progress", False)),
            accessibility_service_abuse=bool(s.get("accessibility_service_abuse", False)),
            new_device=bool(s.get("new_device", False)),
            device_age_days=int(s.get("device_age_days", 0)),
            sdk_source=str(s.get("source", "finshield-mobile-sdk")),
            confidence=float(s.get("confidence", 0.9)),
        )

    async def fetch_payment_history_summary(self, *, user_id: str) -> Any:
        from src.mcp.tools import PaymentHistorySummary

        return PaymentHistorySummary(
            total_tx_30d=14,
            total_amount_paise_30d=2_800_000,
            new_payee_tx_7d=1,
            recent_hold_count_30d=0,
            avg_amount_paise_30d=200_000,
        )

    async def fetch_baseline_summary(self, *, user_id: str) -> Any:
        from src.mcp.tools import BaselineSummary

        return BaselineSummary(
            sample_count=25,
            amount_mean_paise=220_000,
            amount_std_paise=85_000,
            known_payee_count=len(self._known_payees) or 8,
            active_hours_start=8,
            active_hours_end=22,
            is_cold_start=False,
        )

    async def fetch_payee_profile(self, *, user_id: str, payee_vpa: str) -> Any:
        from src.mcp.tools import PayeeProfile
        from src.tribunal.nodes.input_guard import mask_vpa

        known = payee_vpa in self._known_payees
        blacklisted = payee_vpa in self._blacklisted_payees
        flags = []
        if not known:
            flags.append("first_time_payee")
        if blacklisted:
            flags.append("sanctioned_or_blacklisted")
        return PayeeProfile(
            payee_vpa_masked=mask_vpa(payee_vpa),
            known_to_payer=known,
            prior_tx_count=3 if known else 0,
            blacklisted=blacklisted,
            risk_flags=flags,
        )


class InvestigationMCPSession:
    """One MCP session per investigation with identity binding, budget, and call log."""

    def __init__(
        self,
        *,
        identity: InvestigationIdentity,
        data_source: MCPDataSource,
        max_calls: int = 12,
    ) -> None:
        self._identity = identity
        self._data_source = data_source
        self._max_calls = max_calls
        self._calls_started = 0
        self._call_log: list[ToolCallLogEntry] = []

    @property
    def call_log(self) -> tuple[ToolCallLogEntry, ...]:
        """Immutable snapshot of logged tool calls."""
        return tuple(deepcopy(self._call_log))

    @property
    def remaining_budget(self) -> int:
        return max(0, self._max_calls - self._calls_started)

    def has_logged_ref(self, ref: ToolCallRef, *, agent: str | None = None) -> bool:
        """Verify that a specialist's ToolCallRef matches an actual logged call."""
        return any(
            entry.call_id == ref.call_id
            and entry.tool == ref.tool
            and entry.result_hash == ref.result_hash
            and (agent is None or entry.agent == agent)
            for entry in self._call_log
        )

    async def call_tool(
        self,
        *,
        agent: str,
        tool_name: str,
        args: dict[str, Any] | None = None,
    ) -> tuple[BaseModel, ToolCallRef]:
        """Invoke a read-only tool with identity binding, budget check, and audit logging."""
        raw_args = deepcopy(args or {})

        # Reject any attempt by model/agent to pass identity arguments (FR-602)
        forbidden = FORBIDDEN_IDENTITY_ARGS.intersection(raw_args.keys())
        if forbidden:
            raise MCPSecurityError(
                f"Identity arguments {sorted(forbidden)} are bound server-side and forbidden."
            )

        # Enforce least-privilege tool allowlist per agent role
        allowed = TOOL_ALLOWLIST.get(agent)
        if allowed is None or tool_name not in allowed:
            raise MCPSecurityError(
                f"Agent '{agent}' is not permitted to call tool '{tool_name}'."
            )

        # Enforce per-investigation tool-call budget (FR-605)
        if not self.remaining_budget:
            raise MCPBudgetExceededError(
                f"Investigation {self._identity.investigation_id} exceeded max tool budget "
                f"({self._max_calls})."
            )
        self._calls_started += 1

        with _tracer.start_as_current_span(f"mcp.{tool_name}") as span:
            span.set_attribute("investigation_id", self._identity.investigation_id)
            span.set_attribute("agent", agent)

            if tool_name == "get_device_telemetry":
                result = await get_device_telemetry(
                    self._data_source,
                    hold_id=self._identity.hold_id,
                    user_id=self._identity.user_id,
                )
            elif tool_name == "get_payment_history_summary":
                result = await get_payment_history_summary(
                    self._data_source,
                    user_id=self._identity.user_id,
                )
            elif tool_name == "get_baseline_summary":
                result = await get_baseline_summary(
                    self._data_source,
                    user_id=self._identity.user_id,
                )
            elif tool_name == "get_payee_profile":
                result = await get_payee_profile(
                    self._data_source,
                    user_id=self._identity.user_id,
                    payee_vpa=self._identity.payee_vpa,
                )
            else:
                raise MCPSecurityError(f"Unknown tool: {tool_name}")

            canonical = json.dumps(result.model_dump(mode="json"), sort_keys=True)
            result_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
            call_id = f"call_{uuid.uuid4().hex[:10]}"

            entry = ToolCallLogEntry(
                call_id=call_id,
                investigation_id=self._identity.investigation_id,
                agent=agent,
                tool=tool_name,
                args=raw_args,
                result_hash=result_hash,
            )
            self._call_log.append(entry)
            span.set_attribute("tool_call_id", call_id)

            return result, ToolCallRef(call_id=call_id, tool=tool_name, result_hash=result_hash)
