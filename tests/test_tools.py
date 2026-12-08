from __future__ import annotations

import pytest

from opsagent import sample_data
from opsagent.notify import NotificationError
from opsagent.tools import TOOL_DEFINITIONS, TOOL_NAMES, OpsToolkit, ToolError
from tests.conftest import NOW, ticket_id_by_title


def test_dataset_is_deterministic() -> None:
    assert sample_data.generate(NOW) == sample_data.generate(NOW)


def test_every_tool_has_a_method_and_schema(toolkit: OpsToolkit) -> None:
    for tool in TOOL_DEFINITIONS:
        assert callable(getattr(toolkit, tool["name"]))
        assert tool["input_schema"]["type"] == "object"
        assert tool["input_schema"]["additionalProperties"] is False
        assert len(tool["description"]) > 40


# -- dispatch -------------------------------------------------------------------------


def test_call_rejects_unknown_tool(toolkit: OpsToolkit) -> None:
    with pytest.raises(ToolError, match="Unknown tool"):
        toolkit.call("drop_database", {})


def test_call_rejects_unexpected_arguments(toolkit: OpsToolkit) -> None:
    with pytest.raises(ToolError, match="Invalid arguments"):
        toolkit.call("get_stats", {"verbose": True})


def test_call_rejects_non_object_input(toolkit: OpsToolkit) -> None:
    with pytest.raises(ToolError, match="JSON object"):
        toolkit.call("get_stats", ["not", "a", "dict"])  # type: ignore[arg-type]


# -- tickets --------------------------------------------------------------------------


def test_search_active_p1_tickets(toolkit: OpsToolkit) -> None:
    result = toolkit.call("search_tickets", {"status": "active", "priority": "P1"})
    assert result["total_matches"] == 3
    assert {t["priority"] for t in result["tickets"]} == {"P1"}
    assert all(
        t["status"] in ("open", "in_progress", "waiting_on_customer") for t in result["tickets"]
    )


def test_search_text_and_team_are_case_insensitive(toolkit: OpsToolkit) -> None:
    result = toolkit.search_tickets(text="CORE SWITCH", team="network")
    assert result["returned"] == 1
    assert result["tickets"][0]["title"] == "Core switch unreachable, Branch North offline"


def test_search_limit_is_applied_and_newest_first(toolkit: OpsToolkit) -> None:
    result = toolkit.search_tickets(limit=5)
    assert result["returned"] == 5
    assert result["total_matches"] == 45
    created = [t["created_at"] for t in result["tickets"]]
    assert created == sorted(created, reverse=True)


@pytest.mark.parametrize(
    "arguments",
    [
        {"status": "pending"},
        {"priority": "P0"},
        {"category": "coffee"},
        {"limit": 0},
        {"limit": "5"},
    ],
)
def test_search_validates_input(toolkit: OpsToolkit, arguments: dict) -> None:
    with pytest.raises(ToolError):
        toolkit.call("search_tickets", arguments)


def test_get_ticket_normalises_id_and_adds_sla_and_asset(toolkit: OpsToolkit) -> None:
    ticket_id = ticket_id_by_title(toolkit, "Core switch unreachable, Branch North offline")
    ticket = toolkit.get_ticket(ticket_id.lower())
    assert ticket["ticket_id"] == ticket_id
    assert ticket["sla_state"] == "breached"
    assert ticket["asset"]["asset_id"] == "SW-0002"


@pytest.mark.parametrize("bad_id", ["12345", "INC-12", "DROP TABLE tickets"])
def test_get_ticket_rejects_malformed_ids(toolkit: OpsToolkit, bad_id: str) -> None:
    with pytest.raises(ToolError, match="must look like"):
        toolkit.get_ticket(bad_id)


def test_get_ticket_not_found(toolkit: OpsToolkit) -> None:
    with pytest.raises(ToolError, match="not found"):
        toolkit.get_ticket("INC-9999")


def test_resolved_tickets_report_met_sla(toolkit: OpsToolkit) -> None:
    resolved = toolkit.search_tickets(status="resolved", limit=50)["tickets"]
    assert resolved
    assert {t["sla_state"] for t in resolved} == {"met"}


def test_sla_breaches_find_the_planted_tickets(toolkit: OpsToolkit) -> None:
    result = toolkit.find_sla_breaches()
    breached = {t["title"]: t for t in result["breached"]}
    assert set(breached) == {
        "Core switch unreachable, Branch North offline",
        "Outgoing email delayed for all users",
        "Laptop does not boot after firmware update",
        "Finance share access missing after role change",
        "Printer on HQ Floor 1 shows toner error",
        "Request installation of diagram tool",
    }
    assert breached["Core switch unreachable, Branch North offline"]["hours_overdue"] == 2.5
    # Most urgent first: by priority, then by hours overdue.
    assert [t["priority"] for t in result["breached"]] == ["P1", "P1", "P2", "P2", "P3", "P4"]
    at_risk = {t["title"] for t in result["at_risk"]}
    assert at_risk == {
        "Payroll application login fails for all users",
        "Wi-Fi drops on HQ Floor 2 every afternoon",
    }


# -- assets ---------------------------------------------------------------------------


def test_asset_anomalies_find_the_planted_problems(toolkit: OpsToolkit) -> None:
    result = toolkit.find_asset_anomalies()
    found = {(a["asset_id"], a["issue"]) for a in result["anomalies"]}
    assert found == {
        ("LT-0007", "warranty_expired"),
        ("SRV-0002", "warranty_expired"),
        ("LT-0012", "warranty_expiring"),
        ("SW-0003", "warranty_expiring"),
        ("PR-0002", "warranty_expiring"),
        ("LT-0015", "not_seen_recently"),
        ("DT-0004", "not_seen_recently"),
        ("LT-0019", "unassigned_in_use"),
        ("DT-0006", "patch_overdue"),
        ("LT-0003", "patch_overdue"),
    }


def test_asset_anomaly_thresholds_change_the_result(toolkit: OpsToolkit) -> None:
    narrow = toolkit.find_asset_anomalies(warranty_window_days=10)
    issues = {(a["asset_id"], a["issue"]) for a in narrow["anomalies"]}
    assert ("LT-0012", "warranty_expiring") in issues
    assert ("PR-0002", "warranty_expiring") not in issues


def test_asset_anomaly_thresholds_are_validated(toolkit: OpsToolkit) -> None:
    with pytest.raises(ToolError, match="between"):
        toolkit.call("find_asset_anomalies", {"stale_after_days": 0})


def test_get_asset_includes_linked_tickets(toolkit: OpsToolkit) -> None:
    asset = toolkit.get_asset("lt-0011")
    titles = {t["title"] for t in asset["tickets"]}
    assert "Laptop does not boot after firmware update" in titles


def test_get_stats_totals(toolkit: OpsToolkit) -> None:
    stats = toolkit.get_stats()
    assert sum(stats["tickets_by_status"].values()) == 45
    assert sum(stats["assets_by_status"].values()) == 40
    assert stats["active_tickets_by_priority"]["P1"] == 3


# -- notifications --------------------------------------------------------------------


def test_send_notification_uses_the_channel(toolkit: OpsToolkit, notifier) -> None:
    result = toolkit.send_notification("INC-1041 breached", "critical")
    assert result == {"sent": True, "channel": "console", "severity": "critical"}
    assert notifier.sent == ["[CRITICAL] IT Ops Agent\nINC-1041 breached"]


def test_send_notification_rejects_duplicates(toolkit: OpsToolkit) -> None:
    toolkit.send_notification("same text", "info")
    with pytest.raises(ToolError, match="already sent"):
        toolkit.send_notification("same text", "info")


def test_send_notification_is_rate_limited(toolkit: OpsToolkit, notifier) -> None:
    for number in range(3):
        toolkit.send_notification(f"alert {number}", "warning")
    with pytest.raises(ToolError, match="Rate limit"):
        toolkit.send_notification("alert 4", "warning")
    assert len(notifier.sent) == 3


@pytest.mark.parametrize(
    ("message", "severity"), [("", "info"), ("x" * 1001, "info"), ("ok", "urgent")]
)
def test_send_notification_validates_input(
    toolkit: OpsToolkit, message: str, severity: str
) -> None:
    with pytest.raises(ToolError):
        toolkit.send_notification(message, severity)


def test_failed_notification_can_be_retried(toolkit: OpsToolkit) -> None:
    class BrokenOnce:
        name = "telegram"

        def __init__(self) -> None:
            self.calls = 0

        def send(self, text: str) -> None:
            self.calls += 1
            if self.calls == 1:
                raise NotificationError("Telegram API returned HTTP 502")

    toolkit.notifier = BrokenOnce()
    with pytest.raises(ToolError, match="HTTP 502"):
        toolkit.send_notification("retry me", "warning")
    assert toolkit.send_notification("retry me", "warning")["sent"] is True


def test_tool_names_are_unique() -> None:
    assert len(TOOL_NAMES) == len(set(TOOL_NAMES))
