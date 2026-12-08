"""HTTP webhook for automation tools such as n8n.

POST /run    {"prompt": "..."}       -> the agent's answer and the tools it used
POST /report {"notify": true}        -> runs the daily operations check
GET  /health                         -> liveness probe (no auth)

Every endpoint except /health requires the header X-API-Key: $OPSAGENT_API_KEY.
Without a configured key the endpoints refuse to run (secure by default).
"""

from __future__ import annotations

import secrets
import threading
from collections.abc import Callable
from typing import Annotated

import anthropic
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from opsagent.agent import AgentResult, OpsAgent, daily_report_prompt, describe_api_error


class RunRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=4000)


class ReportRequest(BaseModel):
    notify: bool = True


class ToolCallOut(BaseModel):
    name: str
    ok: bool


class RunResponse(BaseModel):
    answer: str
    stop_reason: str
    steps: int
    tool_calls: list[ToolCallOut]
    input_tokens: int
    output_tokens: int


def _to_response(result: AgentResult) -> RunResponse:
    return RunResponse(
        answer=result.answer,
        stop_reason=result.stop_reason,
        steps=result.steps,
        tool_calls=[ToolCallOut(name=call.name, ok=call.ok) for call in result.tool_calls],
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
    )


def create_app(agent_factory: Callable[[], OpsAgent], api_key: str | None) -> FastAPI:
    app = FastAPI(title="IT Ops Agent", version="0.1.0")
    agent_lock = threading.Lock()
    holder: dict[str, OpsAgent] = {}

    def get_agent() -> OpsAgent:
        # Built on first use so the server starts (and /health works) without an API key.
        with agent_lock:
            if "agent" not in holder:
                holder["agent"] = agent_factory()
            return holder["agent"]

    def require_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
        if not api_key:
            raise HTTPException(503, "OPSAGENT_API_KEY is not configured on the server")
        if not x_api_key or not secrets.compare_digest(x_api_key, api_key):
            raise HTTPException(401, "Missing or invalid X-API-Key header")

    def run_agent(prompt: str) -> RunResponse:
        try:
            return _to_response(get_agent().run(prompt))
        except anthropic.AnthropicError as exc:
            raise HTTPException(502, describe_api_error(exc)) from None

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # Sync endpoints: FastAPI runs them in a worker thread, so the blocking API call
    # does not stall the event loop.
    @app.post("/run", dependencies=[Depends(require_key)])
    def run(request: RunRequest) -> RunResponse:
        return run_agent(request.prompt)

    @app.post("/report", dependencies=[Depends(require_key)])
    def report(request: ReportRequest | None = None) -> RunResponse:
        notify = request.notify if request else True
        return run_agent(daily_report_prompt(notify=notify))

    return app
