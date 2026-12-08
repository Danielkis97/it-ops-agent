"""MCP server: exposes the same tools to Claude Code, Claude Desktop or any MCP client.

Run with `opsagent mcp` (stdio transport). The functions are thin wrappers so that
the MCP SDK can derive typed input schemas from the signatures; the logic lives in
OpsToolkit and is shared with the Claude agent loop.
"""

from __future__ import annotations

from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError

from opsagent.tools import TOOL_DEFINITIONS, OpsToolkit, ToolError

DESCRIPTIONS = {tool["name"]: tool["description"] for tool in TOOL_DEFINITIONS}

Status = Literal["active", "open", "in_progress", "waiting_on_customer", "resolved", "closed"]
Priority = Literal["P1", "P2", "P3", "P4"]
Category = Literal["network", "hardware", "software", "access", "email", "printer"]
Severity = Literal["info", "warning", "critical"]


def create_server(toolkit: OpsToolkit) -> MCPServer:
    server = MCPServer(
        name="it-ops",
        instructions=(
            "Tools for an IT operations team: search helpdesk tickets, check SLA breaches and "
            "hardware asset anomalies, and send alerts to the on-call channel. All data is "
            "synthetic demo data."
        ),
    )

    def run(name: str, **arguments: Any) -> dict[str, Any]:
        try:
            return toolkit.call(name, arguments)
        except ToolError as exc:
            raise MCPToolError(str(exc)) from None

    @server.tool(description=DESCRIPTIONS["search_tickets"])
    def search_tickets(
        status: Status | None = None,
        priority: Priority | None = None,
        category: Category | None = None,
        team: str | None = None,
        text: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        filters = {
            "status": status,
            "priority": priority,
            "category": category,
            "team": team,
            "text": text,
        }
        given = {key: value for key, value in filters.items() if value is not None}
        return run("search_tickets", limit=limit, **given)

    @server.tool(description=DESCRIPTIONS["get_ticket"])
    def get_ticket(ticket_id: str) -> dict[str, Any]:
        return run("get_ticket", ticket_id=ticket_id)

    @server.tool(description=DESCRIPTIONS["get_asset"])
    def get_asset(asset_id: str) -> dict[str, Any]:
        return run("get_asset", asset_id=asset_id)

    @server.tool(description=DESCRIPTIONS["find_sla_breaches"])
    def find_sla_breaches() -> dict[str, Any]:
        return run("find_sla_breaches")

    @server.tool(description=DESCRIPTIONS["find_asset_anomalies"])
    def find_asset_anomalies(
        warranty_window_days: int = 30,
        stale_after_days: int = 14,
        max_patch_age_days: int = 60,
    ) -> dict[str, Any]:
        return run(
            "find_asset_anomalies",
            warranty_window_days=warranty_window_days,
            stale_after_days=stale_after_days,
            max_patch_age_days=max_patch_age_days,
        )

    @server.tool(description=DESCRIPTIONS["get_stats"])
    def get_stats() -> dict[str, Any]:
        return run("get_stats")

    @server.tool(description=DESCRIPTIONS["send_notification"])
    def send_notification(message: str, severity: Severity) -> dict[str, Any]:
        return run("send_notification", message=message, severity=severity)

    return server
