"""Tests for the interfaces around the agent: MCP server, webhook API, Telegram, CLI."""

from __future__ import annotations

import asyncio
import json

import anthropic
import httpx
import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError

from opsagent.agent import AgentResult, ToolCall
from opsagent.api import create_app
from opsagent.cli import main
from opsagent.config import Settings
from opsagent.mcp_server import create_server
from opsagent.notify import NotificationError, TelegramNotifier
from opsagent.telegram_bot import ChatSessions, build_application, split_message
from opsagent.tools import TOOL_NAMES, OpsToolkit


class StubAgent:
    """Stands in for OpsAgent where only the interface wiring is under test."""

    def __init__(self, answer: str = "All good.", can_continue: bool = True) -> None:
        self.answer = answer
        self.can_continue = can_continue
        self.prompts: list[str] = []
        self.histories: list[list] = []

    def run(self, prompt: str, history: list | None = None) -> AgentResult:
        self.prompts.append(prompt)
        self.histories.append(list(history or []))
        messages = [*(history or []), {"role": "user", "content": prompt}]
        if self.can_continue:
            messages.append({"role": "assistant", "content": []})
        else:
            messages.append(
                {"role": "assistant", "content": [type("B", (), {"type": "tool_use"})()]}
            )
        return AgentResult(
            answer=self.answer,
            stop_reason="end_turn",
            steps=1,
            tool_calls=[ToolCall("get_stats", {}, True)],
            input_tokens=10,
            output_tokens=5,
            messages=messages,
        )


# -- MCP ------------------------------------------------------------------------------


def test_mcp_server_exposes_the_same_tools(toolkit: OpsToolkit) -> None:
    tools = asyncio.run(create_server(toolkit).list_tools())
    assert {tool.name for tool in tools} == set(TOOL_NAMES)
    search = next(tool for tool in tools if tool.name == "search_tickets")
    assert "priority" in search.input_schema["properties"]


def test_mcp_call_tool_returns_data(toolkit: OpsToolkit) -> None:
    result = asyncio.run(create_server(toolkit).call_tool("find_sla_breaches", {}))
    assert result.structured_content["breached_count"] == 6


def test_mcp_tool_errors_are_reported(toolkit: OpsToolkit) -> None:
    with pytest.raises(MCPToolError, match="not found"):
        asyncio.run(create_server(toolkit).call_tool("get_ticket", {"ticket_id": "INC-9999"}))


# -- webhook API ----------------------------------------------------------------------


def test_health_needs_no_key() -> None:
    client = TestClient(create_app(StubAgent, api_key=None))
    assert client.get("/health").json() == {"status": "ok"}


def test_run_refuses_without_configured_key() -> None:
    client = TestClient(create_app(StubAgent, api_key=None))
    assert client.post("/run", json={"prompt": "hi"}).status_code == 503


def test_run_rejects_wrong_key() -> None:
    client = TestClient(create_app(StubAgent, api_key="secret"))
    response = client.post("/run", json={"prompt": "hi"}, headers={"X-API-Key": "wrong"})
    assert response.status_code == 401


def test_run_returns_the_answer_and_builds_the_agent_once() -> None:
    built: list[StubAgent] = []

    def factory() -> StubAgent:
        built.append(StubAgent("3 P1 tickets."))
        return built[-1]

    client = TestClient(create_app(factory, api_key="secret"))
    for _ in range(2):
        response = client.post("/run", json={"prompt": "P1?"}, headers={"X-API-Key": "secret"})
        assert response.status_code == 200
    body = response.json()
    assert body["answer"] == "3 P1 tickets."
    assert body["tool_calls"] == [{"name": "get_stats", "ok": True}]
    assert len(built) == 1


def test_run_validates_the_prompt() -> None:
    client = TestClient(create_app(StubAgent, api_key="secret"))
    response = client.post("/run", json={"prompt": ""}, headers={"X-API-Key": "secret"})
    assert response.status_code == 422


def test_report_respects_the_notify_flag() -> None:
    agent = StubAgent()
    client = TestClient(create_app(lambda: agent, api_key="secret"))
    client.post("/report", json={"notify": False}, headers={"X-API-Key": "secret"})
    assert "Do not send any notification" in agent.prompts[-1]


def test_api_errors_become_502() -> None:
    class Failing(StubAgent):
        def run(self, prompt: str, history: list | None = None) -> AgentResult:
            request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
            raise anthropic.APIConnectionError(message="down", request=request)

    client = TestClient(create_app(Failing, api_key="secret"))
    response = client.post("/run", json={"prompt": "hi"}, headers={"X-API-Key": "secret"})
    assert response.status_code == 502
    assert "Could not reach the Anthropic API" in response.json()["detail"]


# -- Telegram -------------------------------------------------------------------------


def test_split_message_respects_the_limit() -> None:
    long_text = "\n".join(f"line {i}" for i in range(2000))
    chunks = split_message(long_text, limit=100)
    assert all(len(chunk) <= 100 for chunk in chunks)
    assert "\n".join(chunks) == long_text


def test_split_message_never_sends_empty_text() -> None:
    assert split_message("   ") == ["(no answer)"]


def test_chat_sessions_keep_history_per_chat() -> None:
    agent = StubAgent()
    sessions = ChatSessions(agent)
    sessions.ask(1, "first")
    sessions.ask(1, "second")
    sessions.ask(2, "other chat")

    assert agent.histories[1][0]["content"] == "first"
    assert agent.histories[2] == []
    sessions.reset(1)
    assert sessions.history_length(1) == 0


def test_chat_sessions_drop_history_that_cannot_continue() -> None:
    sessions = ChatSessions(StubAgent(can_continue=False))
    sessions.ask(1, "declined")
    assert sessions.history_length(1) == 0


def test_chat_sessions_start_over_when_history_is_long() -> None:
    agent = StubAgent()
    sessions = ChatSessions(agent, max_history_messages=3)
    for prompt in ("a", "b", "c"):
        sessions.ask(1, prompt)
    assert agent.histories[2] == []


def test_telegram_application_registers_handlers() -> None:
    application = build_application("123456:TEST", StubAgent(), frozenset({42}))
    handlers = application.handlers[0]
    assert len(handlers) == 5


# -- Telegram notifier ----------------------------------------------------------------


def test_telegram_notifier_posts_to_the_chat() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    TelegramNotifier("123:SECRET", "-100", client).send("hello")
    assert seen[0].url.path == "/bot123:SECRET/sendMessage"
    assert json.loads(seen[0].content) == {"chat_id": "-100", "text": "hello"}


@pytest.mark.parametrize("failure", ["status", "network"])
def test_telegram_notifier_errors_do_not_leak_the_token(failure: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if failure == "network":
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(401, json={"ok": False})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(NotificationError) as info:
        TelegramNotifier("123:SECRET", "-100", client).send("hello")
    assert "SECRET" not in str(info.value)


# -- config and CLI -------------------------------------------------------------------


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPSAGENT_EFFORT", "high")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "1, 2,3")
    monkeypatch.setenv("OPSAGENT_FALLBACKS", "off")
    settings = Settings.from_env()
    assert settings.effort == "high"
    assert settings.telegram_allowed_chat_ids == frozenset({1, 2, 3})
    assert settings.use_fallbacks is False
    assert settings.model == "claude-opus-5-5"


def test_settings_reject_unknown_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPSAGENT_EFFORT", "extreme")
    with pytest.raises(ValueError, match="OPSAGENT_EFFORT"):
        Settings.from_env()


def test_cli_runs_a_tool_without_the_llm(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["tool", "get_stats"]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert sum(stats["assets_by_status"].values()) == 40


def test_cli_reports_bad_tool_input(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["tool", "get_ticket", "--args", "not json"]) == 2
    assert main(["tool", "get_ticket", "--args", '{"ticket_id": "INC-9999"}']) == 1
    assert "not found" in capsys.readouterr().err


def test_cli_lists_tools(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["tools"]) == 0
    assert [t["name"] for t in json.loads(capsys.readouterr().out)] == list(TOOL_NAMES)


def test_mcp_server_over_stdio_end_to_end() -> None:
    """Start `python -m opsagent mcp` as a subprocess and talk to it like Claude Code would."""
    import sys

    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def roundtrip() -> tuple[list[str], dict, bool]:
        params = StdioServerParameters(command=sys.executable, args=["-m", "opsagent", "mcp"])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            result = await session.call_tool("find_sla_breaches", {})
            missing = await session.call_tool("get_ticket", {"ticket_id": "INC-9999"})
            return [t.name for t in tools.tools], result.structured_content, missing.is_error

    names, breaches, missing_is_error = asyncio.run(roundtrip())
    assert set(names) == set(TOOL_NAMES)
    assert breaches["breached_count"] == 6
    assert missing_is_error is True
