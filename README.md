# IT Ops Agent

[![CI](https://github.com/Danielkis97/it-ops-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/Danielkis97/it-ops-agent/actions/workflows/ci.yml)

A tool-calling LLM agent for IT operations, built on the Claude API. It answers questions about a
helpdesk ticket queue and a hardware inventory, finds SLA breaches and asset problems, and alerts the
on-call channel on Telegram. The same tools are exposed as an **MCP server**, so Claude Code or any
other MCP client can use them directly.

**The problem it solves:** a small IT team starts each day by scanning the ticket queue for overdue
incidents and checking which devices are out of warranty, unpatched or missing. This agent does
that check on a schedule (n8n), posts one alert when something is urgent, and lets the team ask
follow-up questions in plain language from Telegram or the terminal.

> All data is synthetic and generated at start-up. No real company, person or system is involved.

## Features

- **Agent loop with tool calling** (`agent.py`): Claude decides which of 7 tools to call; the loop
  runs them and feeds the results back until Claude answers. Hand-written over the Messages API,
  with guardrails (step limit, refusal and truncation handling, input validation).
- **7 tools** (`tools.py`): search tickets, ticket and asset details, SLA breach detection,
  asset anomaly detection (warranty, stale check-in, patch age, missing owner), statistics, and a
  rate-limited `send_notification`.
- **MCP server** (`mcp_server.py`): the same tools over the Model Context Protocol (stdio), for
  Claude Code, Claude Desktop or any MCP client.
- **Four ways in**: CLI (`ask`, `chat`, `report`), Telegram bot with per-chat history, FastAPI
  webhook (`/run`, `/report`) and an n8n workflow that calls the webhook on a schedule.
- **Production basics**: 75 pytest tests (LLM mocked), GitHub Actions CI (ruff, tests on Python
  3.11 to 3.13, Docker build and smoke test), Dockerfile, docker-compose, secrets only via
  environment variables.

## Architecture

```mermaid
flowchart LR
    subgraph Interfaces
        CLI["CLI<br/>ask / chat / report"]
        TG["Telegram bot<br/>allowlisted chats"]
        N8N["n8n<br/>schedule + webhook"]
        MCPC["Claude Code /<br/>any MCP client"]
    end

    N8N -->|"HTTP, X-API-Key"| API["FastAPI webhook<br/>/run, /report"]
    CLI --> AGENT
    TG --> AGENT
    API --> AGENT

    AGENT["Agent loop<br/>agent.py"] <-->|"Messages API<br/>tool_use / tool_result"| CLAUDE["Claude<br/>claude-opus-5-5"]
    AGENT --> TOOLS
    MCPC -->|"MCP over stdio"| MCP["MCP server<br/>mcp_server.py"] --> TOOLS

    TOOLS["OpsToolkit: 7 tools<br/>validated input, read-only data,<br/>rate-limited alerts"]
    TOOLS --> DB[("SQLite<br/>synthetic tickets + assets")]
    TOOLS --> NOTIFY["Notifier<br/>Telegram or dry-run log"]
```

How one request flows through the loop:

1. The user's message, the system prompt and the 7 tool schemas go to Claude.
2. Claude replies with `tool_use` blocks (possibly several in parallel).
3. The loop validates and runs each tool and returns all `tool_result` blocks in one message.
   Invalid input comes back as an error result, so Claude can correct itself.
4. Repeat until Claude answers without calling a tool, or a guardrail stops the run.

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/) (or pip).

```bash
git clone https://github.com/Danielkis97/it-ops-agent.git
cd it-ops-agent
uv sync                      # or: pip install -e .
cp .env.example .env         # then set ANTHROPIC_API_KEY in .env
```

Try the tools without an API key:

```bash
uv run opsagent tool find_sla_breaches
uv run opsagent tool search_tickets --args '{"status": "active", "priority": "P1"}'
```

Talk to the agent (needs `ANTHROPIC_API_KEY`):

```bash
uv run opsagent ask "Which P1 tickets are breaching their SLA, and who owns them?"
uv run opsagent chat                  # multi-turn conversation
uv run opsagent report --no-notify    # the daily check, without sending an alert
uv run opsagent -v ask "..."          # also log every tool call
```

Without Telegram settings, `send_notification` runs in dry-run mode and only logs the message.

## Interfaces

### MCP server (Claude Code, Claude Desktop)

```bash
claude mcp add it-ops -- uv run --directory /path/to/it-ops-agent opsagent mcp
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "it-ops": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/it-ops-agent", "opsagent", "mcp"]
    }
  }
}
```

The MCP server needs no Anthropic key: the client's own model does the reasoning.

### Telegram bot

1. Create a bot with [@BotFather](https://t.me/BotFather) and put the token in `TELEGRAM_BOT_TOKEN`.
2. Run `uv run opsagent telegram` and send `/start`. The bot replies with your chat ID.
3. Add that ID to `TELEGRAM_ALLOWED_CHAT_IDS` (and to `TELEGRAM_ALERT_CHAT_ID` to receive alerts),
   then restart. Other chats get no answers, so strangers cannot spend your API credits.

Commands: `/report` (daily check), `/reset` (new conversation), any other text is a question.

### Webhook API and n8n

```bash
uv run opsagent serve        # http://127.0.0.1:8000, set OPSAGENT_API_KEY first
curl -X POST http://127.0.0.1:8000/run -H "X-API-Key: $OPSAGENT_API_KEY" \
     -H "Content-Type: application/json" -d '{"prompt": "Which laptops need attention?"}'
```

`docker compose up --build` starts the API and n8n together (`--profile telegram` adds the bot).
In n8n (http://localhost:5678), import [`n8n/it-ops-agent.workflow.json`](n8n/it-ops-agent.workflow.json):

- **Every weekday 07:30** calls `POST /report`. The agent checks SLAs and assets and sends one
  Telegram alert if P1 or P2 tickets are breached.
- **Question webhook**: `POST /webhook/it-ops-question` with `{"question": "..."}` returns the
  agent's answer.

Create a *Header Auth* credential (name `X-API-Key`, value = your `OPSAGENT_API_KEY`) and select it
in both HTTP Request nodes after importing.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `ANTHROPIC_API_KEY` | | Claude API key (agent only) |
| `OPSAGENT_MODEL` | `claude-opus-5-5` | Model ID |
| `OPSAGENT_EFFORT` | `medium` | Reasoning effort: low, medium, high, xhigh, max |
| `OPSAGENT_MAX_STEPS` | `10` | Maximum model turns per request |
| `OPSAGENT_FALLBACKS` | `on` | Server-side retry on a fallback model if a request is declined |
| `OPSAGENT_DB_PATH` | in-memory | SQLite file; empty = fresh synthetic data on every start |
| `OPSAGENT_API_KEY` | | Required header value for the webhook API |
| `TELEGRAM_BOT_TOKEN` | | Bot token (bot and alerts) |
| `TELEGRAM_ALERT_CHAT_ID` | | Chat that receives alerts |
| `TELEGRAM_ALLOWED_CHAT_IDS` | | Comma-separated chats allowed to use the bot |
| `OPSAGENT_MAX_NOTIFICATIONS` | `3` | Alerts allowed per 10 minutes |

## Design decisions

- **Hand-written agent loop instead of a framework.** Every step is visible and testable: the tests
  replace Claude with a fake client that returns real SDK response objects, so the loop runs
  exactly as in production. Full assistant turns (including thinking blocks) are passed back
  unchanged, as the API expects.
- **One toolkit, two protocols.** The agent and the MCP server call the same validated functions,
  so behaviour cannot drift between Claude tool calling and MCP.
- **The model is not trusted.** Tool inputs are validated (enums, ID formats, ranges); unknown tools
  and bad arguments return error results instead of crashing. Data access is read-only with
  parameterised SQL; there is deliberately no "run SQL" tool.
- **Guardrails on actions.** Notifications are rate-limited and de-duplicated. Tools are never run
  from a refused or truncated model turn. A step limit stops runaway loops.
- **Secure defaults.** The webhook refuses to run without an API key and compares keys in constant
  time; the Telegram bot only answers allowlisted chats; Telegram errors never include the bot
  token (it is part of the API URL); secrets come only from the environment.
- **Synthetic data that stays live.** Tickets and assets are generated relative to the current time
  with a fixed seed, so SLA breaches and expiring warranties are always "now" while tests stay
  deterministic.

## Testing

```bash
uv run pytest --cov=opsagent      # 75 tests
uv run ruff check . && uv run ruff format --check .
```

| Area | What is tested |
|---|---|
| Tools | Filters, validation, SLA and anomaly detection against planted cases, rate limiting |
| Agent loop | Tool round trips, parallel calls, error results, unknown tools, step limit, refusal, truncation, request parameters, history |
| MCP | Tool list and calls in-process, plus an end-to-end run of `opsagent mcp` over stdio with a real MCP client |
| Webhook API | Auth (missing / wrong key), validation, error mapping, report flag |
| Telegram | Message splitting, per-chat history, allowlisted handler setup, notifier errors without token leaks |
| n8n | Workflow export: connections, endpoints, auth type, no secrets |

CI runs the same checks on every push, builds the Docker image and smoke-tests the running
container.

## Demo

The tools work without an API key (output shortened):

```console
$ uv run opsagent tool search_tickets --args '{"status": "active", "priority": "P1"}'
{
  "total_matches": 3,
  "returned": 3,
  "tickets": [
    {
      "ticket_id": "INC-1045",
      "title": "Payroll application login fails for all users",
      "priority": "P1",
      "status": "in_progress",
      "assignee_team": "Service Desk",
      "age_hours": 3.3,
      "sla_state": "at_risk",
      ...
    },
    {
      "ticket_id": "INC-1042",
      "title": "Outgoing email delayed for all users",
      "age_hours": 5.2,
      "sla_state": "breached",
      ...
```

## Project structure

```
src/opsagent/
  agent.py         agent loop, system prompt, daily report prompt
  tools.py         7 tools + JSON schemas + input validation
  mcp_server.py    MCP server (same tools)
  api.py           FastAPI webhook for n8n
  telegram_bot.py  Telegram front end
  cli.py           opsagent command
  notify.py        Telegram / dry-run notifier
  store.py         SQLite store
  sample_data.py   deterministic synthetic dataset
  config.py        settings from environment
  runtime.py       wiring
n8n/               exported n8n workflow
tests/             pytest suite (LLM mocked)
```

## Limitations

- Demo data lives in memory by default and is regenerated on start; there is no connector to a
  real ticket system.
- The SLA clock does not pause while a ticket waits on the customer.
- The n8n workflow is checked by static tests, not by CI against a running n8n instance.

## License

MIT
