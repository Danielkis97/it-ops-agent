"""The agent loop: Claude decides which tools to call, the loop runs them.

This is a hand-written loop over the Messages API (instead of the SDK's beta
tool runner) so every step is explicit and testable with a fake client:

    user prompt -> Claude -> tool_use blocks -> run tools -> tool_result blocks -> Claude ...

until Claude answers without calling a tool, or a guardrail stops the run.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import anthropic

from opsagent.tools import TOOL_DEFINITIONS, OpsToolkit, ToolError

logger = logging.getLogger(__name__)

# Server-side fallback: if the model declines a request for policy reasons, the API
# retries it on the model's default fallback inside the same call.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

SYSTEM_PROMPT = """\
You are the IT Operations Assistant for the internal IT team of a mid-sized company.
You help the team answer questions about the helpdesk ticket queue and the hardware \
inventory, spot problems early and alert the on-call channel.

How to work:
- Use the tools to look up facts. Never invent ticket IDs, asset IDs, counts or dates.
- Reference tickets and assets by ID, for example INC-1012 or LT-0007.
- Times are UTC. Resolution SLAs by priority: P1 4h, P2 24h, P3 72h, P4 120h.
- Only call send_notification when the user asks for an alert, or when the instructions \
of a scheduled report tell you to. Send one concise message, not one per item.
- If a tool returns an error, correct the input and retry once, or explain the problem.
- Answers are read in Telegram and terminals: plain text, no tables, no Markdown headings. \
Start with a one-line summary, then short bullet points.
"""

DAILY_REPORT_PROMPT = """\
Run the daily IT operations check:
1. Find SLA breaches and at-risk tickets.
2. Find asset anomalies.
3. Write a short digest (at most 15 lines) grouped by urgency, most urgent first.
{notify_rule}"""

NOTIFY_RULE = (
    "4. If any P1 or P2 ticket has breached its SLA, send exactly one critical notification "
    "listing those ticket IDs and what they are about. Otherwise send no notification."
)
NO_NOTIFY_RULE = "4. Do not send any notification."


def daily_report_prompt(notify: bool = True) -> str:
    return DAILY_REPORT_PROMPT.format(notify_rule=NOTIFY_RULE if notify else NO_NOTIFY_RULE)


@dataclass
class ToolCall:
    name: str
    input: dict[str, Any]
    ok: bool


@dataclass
class AgentResult:
    answer: str
    stop_reason: str
    steps: int
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    messages: list[dict[str, Any]] = field(default_factory=list, repr=False)

    @property
    def can_continue(self) -> bool:
        """False if the history ends in tool calls that never got results (refusal or
        truncation): the API would reject it as history for a follow-up question."""
        if not self.messages or self.messages[-1]["role"] != "assistant":
            return True
        content = self.messages[-1]["content"]
        return not any(getattr(block, "type", None) == "tool_use" for block in content)


def _text_of(content: list[Any]) -> str:
    return "\n".join(block.text for block in content if block.type == "text").strip()


class MissingCredentialsError(anthropic.AnthropicError):
    """No API key or other credential was found when the first request was made."""


def describe_api_error(exc: anthropic.AnthropicError) -> str:
    """Turn SDK errors into a short message for end users (CLI, Telegram, webhook)."""
    if isinstance(exc, MissingCredentialsError | anthropic.AuthenticationError):
        return "Anthropic API key missing or invalid. Set ANTHROPIC_API_KEY."
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "The Anthropic API key has no access to this model or feature."
    if isinstance(exc, anthropic.NotFoundError):
        return "Model not found. Check OPSAGENT_MODEL."
    if isinstance(exc, anthropic.RateLimitError):
        return "Rate limited by the Anthropic API. Try again in a minute."
    if isinstance(exc, anthropic.BadRequestError):
        return f"The Anthropic API rejected the request: {exc.message}"
    if isinstance(exc, anthropic.APIStatusError):
        return f"Anthropic API error (HTTP {exc.status_code}). Try again later."
    if isinstance(exc, anthropic.APIConnectionError):
        return "Could not reach the Anthropic API. Check the network connection."
    return f"Anthropic client error: {exc}"


class OpsAgent:
    def __init__(
        self,
        toolkit: OpsToolkit,
        client: Any | None = None,
        *,
        model: str = "claude-opus-5-5",
        effort: str = "medium",
        max_steps: int = 10,
        max_tokens: int = 16000,
        use_fallbacks: bool = True,
    ) -> None:
        self.toolkit = toolkit
        self.client = client if client is not None else anthropic.Anthropic()
        self.model = model
        self.effort = effort
        self.max_steps = max_steps
        self.max_tokens = max_tokens
        self.use_fallbacks = use_fallbacks

    def _request(self, messages: list[dict[str, Any]]) -> Any:
        params: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": SYSTEM_PROMPT,
            "tools": TOOL_DEFINITIONS,
            "messages": messages,
            "output_config": {"effort": self.effort},
        }
        if self.use_fallbacks:
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        try:
            return self.client.beta.messages.create(**params)
        except TypeError as exc:
            # The SDK raises a bare TypeError when it finds no credentials at all.
            if "authentication method" in str(exc):
                raise MissingCredentialsError(str(exc)) from None
            raise

    def _run_tool(self, block: Any, calls: list[ToolCall]) -> dict[str, Any]:
        arguments = block.input if isinstance(block.input, dict) else {}
        logger.info("tool call: %s %s", block.name, json.dumps(arguments))
        try:
            output = self.toolkit.call(block.name, block.input)
            content, is_error = json.dumps(output, default=str), False
        except ToolError as exc:
            content, is_error = f"Error: {exc}", True
        except Exception:
            logger.exception("tool %s crashed", block.name)
            content, is_error = "Error: internal error while running the tool", True
        calls.append(ToolCall(name=block.name, input=arguments, ok=not is_error))
        return {
            "type": "tool_result",
            "tool_use_id": block.id,
            "content": content,
            "is_error": is_error,
        }

    def run(self, prompt: str, history: list[dict[str, Any]] | None = None) -> AgentResult:
        """Answer one user message. Pass `result.messages` back as history for a follow-up."""
        messages: list[dict[str, Any]] = [*(history or []), {"role": "user", "content": prompt}]
        calls: list[ToolCall] = []
        input_tokens = output_tokens = 0

        def finish(answer: str, stop_reason: str, steps: int) -> AgentResult:
            return AgentResult(
                answer=answer,
                stop_reason=stop_reason,
                steps=steps,
                tool_calls=calls,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                messages=messages,
            )

        for step in range(1, self.max_steps + 1):
            response = self._request(messages)
            input_tokens += response.usage.input_tokens
            output_tokens += response.usage.output_tokens
            # Append the full content (thinking, fallback and tool_use blocks included):
            # the API expects the assistant turn back unchanged.
            messages.append({"role": "assistant", "content": response.content})

            if response.stop_reason == "refusal":
                # A refusal can cut a tool_use block off mid-input: never run its tools.
                return finish("The model declined this request.", "refusal", step)
            if response.stop_reason == "pause_turn":
                continue
            if response.stop_reason == "max_tokens":
                text = _text_of(response.content) or "The answer was cut off (max_tokens)."
                return finish(text, "max_tokens", step)

            tool_uses = [block for block in response.content if block.type == "tool_use"]
            if not tool_uses:
                return finish(_text_of(response.content), response.stop_reason or "end_turn", step)

            # All results go back in one user message so parallel tool calls stay paired.
            results = [self._run_tool(block, calls) for block in tool_uses]
            messages.append({"role": "user", "content": results})

        return finish(
            f"Stopped after {self.max_steps} steps without a final answer.",
            "max_steps",
            self.max_steps,
        )
