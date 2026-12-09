"""The get_device_telemetry MCP tool (FR-301, FR-602)."""

from fastmcp import FastMCP

from src.mcp_server.audit import record_tool_audit
from src.mcp_server.mock_data import get_mock_device_telemetry
from src.mcp_server.schemas import DeviceTelemetry


async def fetch_device_telemetry(
    compromised: bool = False, *, evaluation_id: str | None = None
) -> DeviceTelemetry:
    result = get_mock_device_telemetry(compromised)
    await record_tool_audit(
        tool_name="get_device_telemetry",
        result=result,
        evaluation_id=evaluation_id,
        args={"compromised": compromised},
    )
    return result


def register(mcp: FastMCP) -> None:
    @mcp.tool
    async def get_device_telemetry(compromised: bool = False) -> DeviceTelemetry:
        """Return device/session telemetry for the current investigation."""
        return await fetch_device_telemetry(compromised=compromised)
