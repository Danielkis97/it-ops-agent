"""Static checks for the exported n8n workflow (it is imported by hand into n8n)."""

from __future__ import annotations

import json
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[1] / "n8n" / "it-ops-agent.workflow.json"


def load() -> dict:
    return json.loads(WORKFLOW.read_text(encoding="utf-8"))


def test_connections_point_at_existing_nodes() -> None:
    workflow = load()
    names = {node["name"] for node in workflow["nodes"]}
    for source, outputs in workflow["connections"].items():
        assert source in names
        for branch in outputs["main"]:
            for link in branch:
                assert link["node"] in names


def test_http_nodes_call_the_agent_api_with_header_auth() -> None:
    nodes = {node["name"]: node for node in load()["nodes"]}
    assert nodes["Run daily ops check"]["parameters"]["url"].endswith("/report")
    assert nodes["Ask the agent"]["parameters"]["url"].endswith("/run")
    for name in ("Run daily ops check", "Ask the agent"):
        assert nodes[name]["parameters"]["genericAuthType"] == "httpHeaderAuth"


def test_schedule_runs_on_weekday_mornings() -> None:
    nodes = {node["name"]: node for node in load()["nodes"]}
    interval = nodes["Every weekday 07:30"]["parameters"]["rule"]["interval"][0]
    assert interval["expression"] == "30 7 * * 1-5"


def test_export_contains_no_secrets() -> None:
    raw = WORKFLOW.read_text(encoding="utf-8")
    assert "sk-ant" not in raw
    assert all(
        not cred["id"] for node in load()["nodes"] for cred in node.get("credentials", {}).values()
    )
