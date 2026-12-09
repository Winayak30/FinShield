"""Creates the FastMCP server instance and registers all read-only tools."""

from fastmcp import FastMCP

from src.mcp_server.tools import (
    baseline_summary,
    device_telemetry,
    payee_profile,
    payment_history,
)

mcp = FastMCP("FinShield MCP Server")

device_telemetry.register(mcp)
baseline_summary.register(mcp)
payee_profile.register(mcp)
payment_history.register(mcp)

if __name__ == "__main__":
    mcp.run()
