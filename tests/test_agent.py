"""Agent loop tests. The LLM is replaced by a fake client that returns scripted
responses built from the real SDK types, so the loop runs exactly as in production."""

from __future__ import annotations

import json

import pytest

from opsagent.agent import (
    FALLBACK_BETA,
    SYSTEM_PROMPT,
    MissingCredentialsError,
    OpsAgent,
    daily_report_prompt,
    describe_api_error,
)
from opsagent.tools import TOOL_NAMES, OpsToolkit
from tests.conftest import FakeClient, message, text, tool_use


def make_agent(toolkit: OpsToolkit, responses, **kwargs) -> tuple[OpsAgent, FakeClient]:
    client = FakeClient(responses)
    return OpsAgent(toolkit, client, **kwargs), client


def test_tool_call_then_final_answer(toolkit: OpsToolkit) -> None:
    agent, client = make_agent(
        toolkit,
        [
            message([text("Checking."), tool_use("get_stats", {})], "tool_use"),
            message([text("There are 3 active P1 tickets.")]),
        ],
    )
    result = agent.run("How many P1 tickets are open?")

    assert result.answer == "There are 3 active P1 tickets."
    assert result.stop_reason == "end_turn"
    assert result.steps == 2
    assert [(c.name, c.ok) for c in result.tool_calls] == [("get_stats", True)]
    assert (result.input_tokens, result.output_tokens) == (200, 40)

    # The second request carries the tool result, paired with the tool_use id.
    second = client.messages.requests[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]
    (tool_result,) = second[-1]["content"]
    assert tool_result["tool_use_id"] == "toolu_1"
    assert tool_result["is_error"] is False
    assert json.loads(tool_result["content"])["active_tickets_by_priority"]["P1"] == 3


def test_parallel_tool_calls_return_in_one_message(toolkit: OpsToolkit) -> None:
    agent, client = make_agent(
        toolkit,
        [
            message(
                [
                    tool_use("find_sla_breaches", {}, "toolu_a"),
                    tool_use("find_asset_anomalies", {}, "toolu_b"),
                ],
                "tool_use",
            ),
            message([text("Digest ready.")]),
        ],
    )
    result = agent.run(daily_report_prompt(notify=False))

    results = client.messages.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["toolu_a", "toolu_b"]
    assert [c.name for c in result.tool_calls] == ["find_sla_breaches", "find_asset_anomalies"]


def test_tool_errors_go_back_to_the_model(toolkit: OpsToolkit) -> None:
    agent, client = make_agent(
        toolkit,
        [
            message([tool_use("get_ticket", {"ticket_id": "INC-9999"})], "tool_use"),
            message([text("That ticket does not exist.")]),
        ],
    )
    result = agent.run("Show INC-9999")

    (tool_result,) = client.messages.requests[1]["messages"][-1]["content"]
    assert tool_result["is_error"] is True
    assert "not found" in tool_result["content"]
    assert result.tool_calls[0].ok is False
    assert result.answer == "That ticket does not exist."


def test_unknown_tool_is_an_error_not_a_crash(toolkit: OpsToolkit) -> None:
    agent, client = make_agent(
        toolkit,
        [
            message([tool_use("run_sql", {"query": "DROP TABLE tickets"})], "tool_use"),
            message([text("I cannot run SQL.")]),
        ],
    )
    agent.run("Delete all tickets")

    (tool_result,) = client.messages.requests[1]["messages"][-1]["content"]
    assert tool_result["is_error"] is True
    assert "Unknown tool" in tool_result["content"]
    assert toolkit.get_stats()["tickets_by_status"]  # data untouched


def test_notification_tool_reaches_the_channel(toolkit: OpsToolkit, notifier) -> None:
    agent, _ = make_agent(
        toolkit,
        [
            message(
                [
                    tool_use(
                        "send_notification",
                        {"message": "INC-1041 breached", "severity": "critical"},
                    )
                ],
                "tool_use",
            ),
            message([text("Alert sent.")]),
        ],
    )
    agent.run("Alert the on-call team about the core switch")
    assert notifier.sent == ["[CRITICAL] IT Ops Agent\nINC-1041 breached"]


def test_step_limit_stops_a_looping_model(toolkit: OpsToolkit) -> None:
    looping = [message([tool_use("get_stats", {}, f"toolu_{i}")], "tool_use") for i in range(3)]
    agent, client = make_agent(toolkit, looping, max_steps=3)
    result = agent.run("Loop forever")

    assert result.stop_reason == "max_steps"
    assert result.steps == 3
    assert len(client.messages.requests) == 3
    assert result.can_continue is True


def test_refusal_never_runs_tools(toolkit: OpsToolkit, notifier) -> None:
    agent, _ = make_agent(
        toolkit,
        [message([tool_use("send_notification", {"message": "x", "severity": "info"})], "refusal")],
    )
    result = agent.run("Something the model declines")

    assert result.stop_reason == "refusal"
    assert result.tool_calls == []
    assert notifier.sent == []
    assert result.can_continue is False  # history ends in an unanswered tool call


def test_truncated_tool_call_is_not_executed(toolkit: OpsToolkit) -> None:
    agent, _ = make_agent(
        toolkit, [message([tool_use("get_ticket", {"ticket_id": "INC-10"})], "max_tokens")]
    )
    result = agent.run("Show a ticket")
    assert result.stop_reason == "max_tokens"
    assert result.tool_calls == []


def test_request_parameters(toolkit: OpsToolkit) -> None:
    agent, client = make_agent(toolkit, [message([text("ok")])], effort="low")
    agent.run("hi")

    request = client.messages.requests[0]
    assert request["model"] == "claude-opus-5-5"
    assert request["system"] == SYSTEM_PROMPT
    assert request["output_config"] == {"effort": "low"}
    assert [t["name"] for t in request["tools"]] == list(TOOL_NAMES)
    assert request["betas"] == [FALLBACK_BETA]
    assert request["fallbacks"] == "default"


def test_fallbacks_can_be_disabled(toolkit: OpsToolkit) -> None:
    agent, client = make_agent(toolkit, [message([text("ok")])], use_fallbacks=False)
    agent.run("hi")
    assert "betas" not in client.messages.requests[0]
    assert "fallbacks" not in client.messages.requests[0]


def test_history_is_sent_for_follow_up_questions(toolkit: OpsToolkit) -> None:
    agent, client = make_agent(
        toolkit, [message([text("3 P1 tickets.")]), message([text("The oldest is INC-1041.")])]
    )
    first = agent.run("How many P1 tickets?")
    second = agent.run("Which is the oldest?", first.messages)

    sent = client.messages.requests[1]["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"]
    assert sent[0]["content"] == "How many P1 tickets?"
    assert second.answer == "The oldest is INC-1041."


def test_report_prompt_controls_notifications() -> None:
    assert "send exactly one critical notification" in daily_report_prompt(notify=True)
    assert "Do not send any notification" in daily_report_prompt(notify=False)


def test_missing_credentials_become_a_clear_error(toolkit: OpsToolkit) -> None:
    class NoKeyClient(FakeClient):
        def __init__(self) -> None:
            super().__init__([])
            self.beta.messages.create = self._fail

        def _fail(self, **params):
            raise TypeError('"Could not resolve authentication method. Expected one of api_key"')

    agent = OpsAgent(toolkit, NoKeyClient())
    with pytest.raises(MissingCredentialsError) as info:
        agent.run("hi")
    assert "ANTHROPIC_API_KEY" in describe_api_error(info.value)
