"""Command line entry point: `opsagent <command>`."""

from __future__ import annotations

import argparse
import json
import logging
import sys

import anthropic
from dotenv import load_dotenv

from opsagent.agent import AgentResult, daily_report_prompt, describe_api_error
from opsagent.config import Settings
from opsagent.runtime import build_agent, build_toolkit
from opsagent.store import OpsStore
from opsagent.tools import TOOL_DEFINITIONS, ToolError, utc_now


def _print_result(result: AgentResult) -> None:
    print(result.answer)
    tools = ", ".join(f"{c.name}{'' if c.ok else ' (error)'}" for c in result.tool_calls)
    print(
        f"\n-- tools: {tools or 'none'} | steps: {result.steps} | "
        f"tokens: {result.input_tokens} in, {result.output_tokens} out",
        file=sys.stderr,
    )


def _ask(settings: Settings, prompt: str) -> int:
    try:
        _print_result(build_agent(settings).run(prompt))
    except anthropic.AnthropicError as exc:
        print(describe_api_error(exc), file=sys.stderr)
        return 1
    return 0


def _chat(settings: Settings) -> int:
    agent = build_agent(settings)
    history: list = []
    print("IT Ops Agent. Ask about tickets and assets. Empty line or Ctrl+C to quit.")
    while True:
        try:
            prompt = input("\nyou> ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if not prompt:
            return 0
        try:
            result = agent.run(prompt, history)
        except anthropic.AnthropicError as exc:
            print(describe_api_error(exc), file=sys.stderr)
            continue
        history = result.messages if result.can_continue else []
        print()
        _print_result(result)


def _tool(settings: Settings, name: str, raw_args: str) -> int:
    try:
        arguments = json.loads(raw_args)
    except json.JSONDecodeError as exc:
        print(f"--args is not valid JSON: {exc}", file=sys.stderr)
        return 2
    try:
        output = build_toolkit(settings).call(name, arguments)
    except ToolError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(output, indent=2, default=str))
    return 0


def _seed(settings: Settings) -> int:
    if settings.db_path == ":memory:":
        print("OPSAGENT_DB_PATH is not set: the in-memory database is seeded on every start.")
        return 0
    OpsStore(settings.db_path).seed(utc_now())
    print(f"Seeded {settings.db_path} with synthetic tickets and assets.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="opsagent",
        description="Tool-calling IT operations agent (Claude) with CLI, MCP, Telegram and "
        "webhook interfaces.",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="log every tool call")
    sub = parser.add_subparsers(dest="command", required=True)

    ask = sub.add_parser("ask", help="ask the agent one question")
    ask.add_argument("question")
    sub.add_parser("chat", help="interactive multi-turn chat")
    report = sub.add_parser("report", help="run the daily operations check")
    report.add_argument("--no-notify", action="store_true", help="never send a notification")
    sub.add_parser("tools", help="list the tools and their input schemas")
    tool = sub.add_parser("tool", help="run one tool directly, without the LLM")
    tool.add_argument("name")
    tool.add_argument("--args", default="{}", help='JSON object, e.g. \'{"priority": "P1"}\'')
    sub.add_parser("seed", help="reset the database file set in OPSAGENT_DB_PATH")
    serve = sub.add_parser("serve", help="run the HTTP webhook API (for n8n)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    sub.add_parser("mcp", help="run the MCP server on stdio")
    sub.add_parser("telegram", help="run the Telegram bot")
    return parser


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = build_parser().parse_args(argv)
    # Logs go to stderr, which keeps stdout clean for the MCP stdio transport.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if args.verbose:
        logging.getLogger("opsagent").setLevel(logging.INFO)
    settings = Settings.from_env()

    if args.command == "ask":
        return _ask(settings, args.question)
    if args.command == "chat":
        return _chat(settings)
    if args.command == "report":
        return _ask(settings, daily_report_prompt(notify=not args.no_notify))
    if args.command == "tools":
        print(json.dumps(TOOL_DEFINITIONS, indent=2))
        return 0
    if args.command == "tool":
        return _tool(settings, args.name, args.args)
    if args.command == "seed":
        return _seed(settings)
    if args.command == "serve":
        import uvicorn

        from opsagent.api import create_app

        app = create_app(lambda: build_agent(settings), settings.api_key)
        uvicorn.run(app, host=args.host, port=args.port)
        return 0
    if args.command == "mcp":
        from opsagent.mcp_server import create_server

        create_server(build_toolkit(settings)).run("stdio")
        return 0
    if args.command == "telegram":
        from opsagent.telegram_bot import run_bot

        if not settings.telegram_bot_token:
            print("Set TELEGRAM_BOT_TOKEN to run the bot.", file=sys.stderr)
            return 2
        run_bot(
            settings.telegram_bot_token, build_agent(settings), settings.telegram_allowed_chat_ids
        )
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
