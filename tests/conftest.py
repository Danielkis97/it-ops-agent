from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from anthropic.types.beta import BetaMessage

from opsagent.notify import ConsoleNotifier
from opsagent.store import OpsStore
from opsagent.tools import OpsToolkit

NOW = datetime(2026, 12, 8, 9, 0, 0)


@pytest.fixture
def store() -> OpsStore:
    store = OpsStore(":memory:")
    store.seed(NOW)
    yield store
    store.close()


@pytest.fixture
def notifier() -> ConsoleNotifier:
    return ConsoleNotifier()


@pytest.fixture
def toolkit(store: OpsStore, notifier: ConsoleNotifier) -> OpsToolkit:
    return OpsToolkit(store, notifier, clock=lambda: NOW)


def ticket_id_by_title(toolkit: OpsToolkit, title: str) -> str:
    rows = toolkit.store.query("SELECT ticket_id FROM tickets WHERE title = ?", [title])
    assert rows, f"no ticket titled {title!r}"
    return rows[0]["ticket_id"]


# -- fake Anthropic client ------------------------------------------------------------


def message(content: list[dict[str, Any]], stop_reason: str = "end_turn") -> BetaMessage:
    """Build a real SDK response object, as the API would return it."""
    return BetaMessage.model_validate(
        {
            "id": "msg_test",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }
    )


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def tool_use(name: str, tool_input: dict[str, Any], block_id: str = "toolu_1") -> dict[str, Any]:
    return {"type": "tool_use", "id": block_id, "name": name, "input": tool_input}


class FakeMessages:
    def __init__(self, responses: list[BetaMessage]) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def create(self, **params: Any) -> BetaMessage:
        # Snapshot the message list: the agent keeps appending to the same list.
        self.requests.append({**params, "messages": list(params["messages"])})
        if not self.responses:
            raise AssertionError("the agent made more requests than the test scripted")
        return self.responses.pop(0)


class FakeClient:
    def __init__(self, responses: list[BetaMessage]) -> None:
        self.messages = FakeMessages(responses)
        self.beta = SimpleNamespace(messages=self.messages)
