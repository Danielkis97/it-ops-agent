"""The agent's tools: plain Python functions over the store, plus their JSON schemas.

The same OpsToolkit backs every interface: the Claude agent loop (via
TOOL_DEFINITIONS + OpsToolkit.call), the MCP server and the `opsagent tool` CLI.
Inputs are validated here, not trusted from the model: invalid input raises
ToolError, which the agent returns to Claude as an error result so it can retry.
"""

from __future__ import annotations

import inspect
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from opsagent.notify import NotificationError, Notifier
from opsagent.sample_data import SLA_HOURS
from opsagent.store import OpsStore

ACTIVE_STATUSES = ("open", "in_progress", "waiting_on_customer")
TICKET_STATUSES = (*ACTIVE_STATUSES, "resolved", "closed")
PRIORITIES = ("P1", "P2", "P3", "P4")
CATEGORIES = ("network", "hardware", "software", "access", "email", "printer")
SEVERITIES = ("info", "warning", "critical")
AT_RISK_RATIO = 0.75

TICKET_ID_RE = re.compile(r"^INC-\d{4}$")
ASSET_ID_RE = re.compile(r"^[A-Z]{2,3}-\d{4}$")


class ToolError(Exception):
    """Invalid input or a failed action. The message is safe to show to the model."""


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "search_tickets",
        "description": (
            "Search the helpdesk ticket queue. All filters are optional and combined with AND. "
            "Use status='active' for every ticket that is not resolved or closed. Returns the "
            "newest tickets first, with their age in hours."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["active", *TICKET_STATUSES]},
                "priority": {"type": "string", "enum": list(PRIORITIES)},
                "category": {"type": "string", "enum": list(CATEGORIES)},
                "team": {
                    "type": "string",
                    "description": "Assignee team, e.g. 'Network', 'Workplace', 'Service Desk'.",
                },
                "text": {"type": "string", "description": "Case-insensitive search in titles."},
                "limit": {
                    "type": "integer",
                    "description": "Maximum tickets to return (1-50, default 20).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_ticket",
        "description": (
            "Get one ticket by ID (format INC-1234), including its SLA due time and state "
            "and the linked asset if there is one."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"ticket_id": {"type": "string", "description": "e.g. INC-1012"}},
            "required": ["ticket_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_asset",
        "description": (
            "Get one hardware asset by ID (e.g. LT-0007, SRV-0002) with warranty, last check-in "
            "and patch dates, and all tickets linked to it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"asset_id": {"type": "string", "description": "e.g. LT-0007"}},
            "required": ["asset_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "find_sla_breaches",
        "description": (
            "List active tickets that have breached their resolution SLA (P1 4h, P2 24h, "
            "P3 72h, P4 120h), sorted by priority and hours overdue, plus tickets that have "
            "used at least 75% of their SLA ('at risk')."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "find_asset_anomalies",
        "description": (
            "Check all in-use assets for problems: warranty expired or expiring soon, device not "
            "seen by device management recently, no responsible department, or patches overdue. "
            "Thresholds are optional."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "warranty_window_days": {
                    "type": "integer",
                    "description": "Flag warranties ending within this many days (default 30).",
                },
                "stale_after_days": {
                    "type": "integer",
                    "description": "Flag devices not seen for this many days (default 14).",
                },
                "max_patch_age_days": {
                    "type": "integer",
                    "description": "Flag devices not patched for this many days (default 60).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_stats",
        "description": (
            "Overview numbers: tickets by status, active tickets by priority and team, assets "
            "by status and in-use assets by type."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "send_notification",
        "description": (
            "Send an alert to the IT on-call channel (Telegram). Only use it when the user asks "
            "for an alert or a scheduled report instructs you to. Send one concise summary, not "
            "one message per item. Rate-limited."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "message": {
                    "type": "string",
                    "description": "Plain text, at most 1000 characters. Mention ticket/asset IDs.",
                },
                "severity": {"type": "string", "enum": list(SEVERITIES)},
            },
            "required": ["message", "severity"],
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = tuple(tool["name"] for tool in TOOL_DEFINITIONS)


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _int_in_range(name: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{name} must be an integer")
    if not low <= value <= high:
        raise ToolError(f"{name} must be between {low} and {high}")
    return value


def _one_of(name: str, value: Any, allowed: tuple[str, ...]) -> str:
    if value not in allowed:
        raise ToolError(f"{name} must be one of: {', '.join(allowed)}")
    return value


class OpsToolkit:
    """All tools, bound to one store, one notifier and one clock."""

    def __init__(
        self,
        store: OpsStore,
        notifier: Notifier,
        clock: Callable[[], datetime] = utc_now,
        max_notifications: int = 3,
        notification_window_s: float = 600.0,
    ) -> None:
        self.store = store
        self.notifier = notifier
        self.clock = clock
        self.max_notifications = max_notifications
        self.notification_window_s = notification_window_s
        self._sent: deque[tuple[float, str]] = deque()
        self._sent_lock = threading.Lock()

    # -- dispatch -----------------------------------------------------------------

    def call(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """Run a tool by name. Raises ToolError for unknown tools or bad arguments."""
        if name not in TOOL_NAMES:
            raise ToolError(f"Unknown tool '{name}'. Available: {', '.join(TOOL_NAMES)}")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise ToolError("Tool input must be a JSON object")
        method = getattr(self, name)
        try:
            inspect.signature(method).bind(**arguments)
        except TypeError as exc:
            raise ToolError(f"Invalid arguments for {name}: {exc}") from None
        return method(**arguments)

    # -- tickets ------------------------------------------------------------------

    def _sla_fields(self, ticket: dict[str, Any], now: datetime) -> dict[str, Any]:
        created = _parse(ticket["created_at"])
        target_h = SLA_HOURS[ticket["priority"]]
        due = created + timedelta(hours=target_h)
        if ticket["status"] in ACTIVE_STATUSES:
            elapsed_h = (now - created).total_seconds() / 3600
            if elapsed_h >= target_h:
                state = "breached"
            elif elapsed_h >= AT_RISK_RATIO * target_h:
                state = "at_risk"
            else:
                state = "within_sla"
        else:
            resolved = _parse(ticket["resolved_at"]) if ticket["resolved_at"] else None
            state = "met" if resolved and resolved <= due else "missed"
        return {"sla_due_at": due.isoformat(), "sla_state": state}

    def search_tickets(
        self,
        status: str | None = None,
        priority: str | None = None,
        category: str | None = None,
        team: str | None = None,
        text: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            _one_of("status", status, ("active", *TICKET_STATUSES))
            if status == "active":
                clauses.append(f"status IN ({', '.join('?' * len(ACTIVE_STATUSES))})")
                params.extend(ACTIVE_STATUSES)
            else:
                clauses.append("status = ?")
                params.append(status)
        if priority is not None:
            clauses.append("priority = ?")
            params.append(_one_of("priority", priority, PRIORITIES))
        if category is not None:
            clauses.append("category = ?")
            params.append(_one_of("category", category, CATEGORIES))
        if team is not None:
            clauses.append("lower(assignee_team) = lower(?)")
            params.append(str(team))
        if text is not None:
            clauses.append("lower(title) LIKE ?")
            params.append(f"%{str(text).lower()}%")
        limit = _int_in_range("limit", limit, 1, 50)

        where = " AND ".join(clauses) if clauses else "1 = 1"
        total = self.store.query(f"SELECT count(*) AS n FROM tickets WHERE {where}", params)[0]["n"]
        rows = self.store.query(
            f"SELECT * FROM tickets WHERE {where} ORDER BY created_at DESC LIMIT ?",
            [*params, limit],
        )
        now = self.clock()
        for row in rows:
            row["age_hours"] = round((now - _parse(row["created_at"])).total_seconds() / 3600, 1)
            row.update(self._sla_fields(row, now))
        return {"total_matches": total, "returned": len(rows), "tickets": rows}

    def get_ticket(self, ticket_id: str) -> dict[str, Any]:
        ticket_id = str(ticket_id).strip().upper()
        if not TICKET_ID_RE.match(ticket_id):
            raise ToolError("ticket_id must look like INC-1234")
        rows = self.store.query("SELECT * FROM tickets WHERE ticket_id = ?", [ticket_id])
        if not rows:
            raise ToolError(f"Ticket {ticket_id} not found")
        ticket = rows[0]
        ticket.update(self._sla_fields(ticket, self.clock()))
        if ticket["asset_id"]:
            asset = self.store.query(
                "SELECT asset_id, asset_type, model, location, status FROM assets "
                "WHERE asset_id = ?",
                [ticket["asset_id"]],
            )
            ticket["asset"] = asset[0] if asset else None
        return ticket

    def find_sla_breaches(self) -> dict[str, Any]:
        now = self.clock()
        rows = self.store.query(
            f"SELECT * FROM tickets WHERE status IN ({', '.join('?' * len(ACTIVE_STATUSES))})",
            ACTIVE_STATUSES,
        )
        breached, at_risk = [], []
        for row in rows:
            target_h = SLA_HOURS[row["priority"]]
            elapsed_h = (now - _parse(row["created_at"])).total_seconds() / 3600
            item = {
                "ticket_id": row["ticket_id"],
                "priority": row["priority"],
                "status": row["status"],
                "title": row["title"],
                "assignee_team": row["assignee_team"],
                "age_hours": round(elapsed_h, 1),
                "sla_hours": target_h,
            }
            if elapsed_h >= target_h:
                breached.append({**item, "hours_overdue": round(elapsed_h - target_h, 1)})
            elif elapsed_h >= AT_RISK_RATIO * target_h:
                at_risk.append({**item, "hours_left": round(target_h - elapsed_h, 1)})
        breached.sort(key=lambda t: (t["priority"], -t["hours_overdue"]))
        at_risk.sort(key=lambda t: (t["priority"], t["hours_left"]))
        return {
            "as_of": now.isoformat(),
            "breached_count": len(breached),
            "at_risk_count": len(at_risk),
            "breached": breached,
            "at_risk": at_risk,
        }

    # -- assets -------------------------------------------------------------------

    def get_asset(self, asset_id: str) -> dict[str, Any]:
        asset_id = str(asset_id).strip().upper()
        if not ASSET_ID_RE.match(asset_id):
            raise ToolError("asset_id must look like LT-0007 or SRV-0002")
        rows = self.store.query("SELECT * FROM assets WHERE asset_id = ?", [asset_id])
        if not rows:
            raise ToolError(f"Asset {asset_id} not found")
        asset = rows[0]
        asset["tickets"] = self.store.query(
            "SELECT ticket_id, created_at, title, priority, status FROM tickets "
            "WHERE asset_id = ? ORDER BY created_at DESC",
            [asset_id],
        )
        return asset

    def find_asset_anomalies(
        self,
        warranty_window_days: int = 30,
        stale_after_days: int = 14,
        max_patch_age_days: int = 60,
    ) -> dict[str, Any]:
        warranty_window_days = _int_in_range("warranty_window_days", warranty_window_days, 0, 365)
        stale_after_days = _int_in_range("stale_after_days", stale_after_days, 1, 365)
        max_patch_age_days = _int_in_range("max_patch_age_days", max_patch_age_days, 1, 365)

        now = self.clock()
        today = now.date()
        anomalies: list[dict[str, Any]] = []
        for asset in self.store.query(
            "SELECT * FROM assets WHERE status = 'in_use' ORDER BY asset_id"
        ):

            def flag(issue: str, detail: str, asset: dict[str, Any] = asset) -> None:
                anomalies.append(
                    {
                        "asset_id": asset["asset_id"],
                        "asset_type": asset["asset_type"],
                        "location": asset["location"],
                        "assigned_to": asset["assigned_to"] or None,
                        "issue": issue,
                        "detail": detail,
                    }
                )

            warranty_end = date.fromisoformat(asset["warranty_end"])
            days_left = (warranty_end - today).days
            if days_left < 0:
                flag("warranty_expired", f"warranty ended {-days_left} days ago ({warranty_end})")
            elif days_left <= warranty_window_days:
                flag("warranty_expiring", f"warranty ends in {days_left} days ({warranty_end})")

            unseen_days = (now - _parse(asset["last_seen"])).days
            if unseen_days >= stale_after_days:
                flag("not_seen_recently", f"last check-in {unseen_days} days ago")

            if not asset["assigned_to"]:
                flag("unassigned_in_use", "in use but no department is responsible")

            patch_age = (today - date.fromisoformat(asset["last_patched"])).days
            if patch_age > max_patch_age_days:
                flag("patch_overdue", f"last patched {patch_age} days ago")

        return {
            "as_of": now.isoformat(),
            "thresholds": {
                "warranty_window_days": warranty_window_days,
                "stale_after_days": stale_after_days,
                "max_patch_age_days": max_patch_age_days,
            },
            "count": len(anomalies),
            "anomalies": anomalies,
        }

    # -- overview -----------------------------------------------------------------

    def get_stats(self) -> dict[str, Any]:
        def counts(sql: str, params: tuple[Any, ...] = ()) -> dict[str, int]:
            return {row["k"]: row["n"] for row in self.store.query(sql, params)}

        active = f"status IN ({', '.join('?' * len(ACTIVE_STATUSES))})"
        return {
            "as_of": self.clock().isoformat(),
            "tickets_by_status": counts(
                "SELECT status AS k, count(*) AS n FROM tickets GROUP BY status ORDER BY status"
            ),
            "active_tickets_by_priority": counts(
                f"SELECT priority AS k, count(*) AS n FROM tickets WHERE {active} "
                "GROUP BY priority ORDER BY priority",
                ACTIVE_STATUSES,
            ),
            "active_tickets_by_team": counts(
                f"SELECT assignee_team AS k, count(*) AS n FROM tickets WHERE {active} "
                "GROUP BY assignee_team ORDER BY n DESC",
                ACTIVE_STATUSES,
            ),
            "assets_by_status": counts(
                "SELECT status AS k, count(*) AS n FROM assets GROUP BY status ORDER BY status"
            ),
            "in_use_assets_by_type": counts(
                "SELECT asset_type AS k, count(*) AS n FROM assets WHERE status = 'in_use' "
                "GROUP BY asset_type ORDER BY asset_type"
            ),
        }

    # -- actions ------------------------------------------------------------------

    def send_notification(self, message: str, severity: str) -> dict[str, Any]:
        severity = _one_of("severity", severity, SEVERITIES)
        if not isinstance(message, str) or not message.strip():
            raise ToolError("message must be a non-empty string")
        message = message.strip()
        if len(message) > 1000:
            raise ToolError("message must be at most 1000 characters")

        with self._sent_lock:
            now = time.monotonic()
            while self._sent and now - self._sent[0][0] > self.notification_window_s:
                self._sent.popleft()
            if any(text == message for _, text in self._sent):
                raise ToolError("This exact notification was already sent recently")
            if len(self._sent) >= self.max_notifications:
                raise ToolError(
                    f"Rate limit: at most {self.max_notifications} notifications per "
                    f"{int(self.notification_window_s // 60)} minutes"
                )
            self._sent.append((now, message))

        try:
            self.notifier.send(f"[{severity.upper()}] IT Ops Agent\n{message}")
        except NotificationError as exc:
            with self._sent_lock:
                self._sent = deque(entry for entry in self._sent if entry[1] != message)
            raise ToolError(f"Notification failed: {exc}") from None
        return {"sent": True, "channel": self.notifier.name, "severity": severity}
