"""Typed client adapter for tools exposed by an authenticated, hold-scoped MCP service."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from typing import Protocol

from pydantic import BaseModel

from src.mcp.tools import BaselineSummary, DeviceTelemetry, PayeeProfile, PaymentHistorySummary


class ToolResult(Protocol):
    @property
    def structured_content(self) -> Mapping[str, object] | None: ...

    @property
    def is_error(self) -> bool: ...


class ToolClient(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, object]) -> ToolResult: ...


class RemoteMCPDataSource:
    """Forward read-only calls without placing identity in the tool arguments."""

    def __init__(self, client_factory: Callable[[], AbstractAsyncContextManager[ToolClient]]):
        self._client_factory = client_factory

    async def _call[Result: BaseModel](self, name: str, schema: type[Result]) -> Result:
        async with self._client_factory() as client:
            result = await client.call_tool(name, {})
        if result.is_error or result.structured_content is None:
            raise RuntimeError(f"MCP returned no structured result for {name}")
        return schema.model_validate(result.structured_content)

    async def fetch_device_telemetry(self, *, hold_id: str, user_id: str) -> DeviceTelemetry:
        return await self._call("get_device_telemetry", DeviceTelemetry)

    async def fetch_payment_history_summary(self, *, user_id: str) -> PaymentHistorySummary:
        return await self._call("get_payment_history_summary", PaymentHistorySummary)

    async def fetch_baseline_summary(self, *, user_id: str) -> BaselineSummary:
        return await self._call("get_baseline_summary", BaselineSummary)

    async def fetch_payee_profile(self, *, user_id: str, payee_vpa: str) -> PayeeProfile:
        return await self._call("get_payee_profile", PayeeProfile)
