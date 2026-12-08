"""Telegram front end: chat with the agent, keep per-chat history, run the daily check.

Only chats listed in TELEGRAM_ALLOWED_CHAT_IDS get answers, so strangers who find the
bot cannot spend your API credits. /start tells anyone their chat ID so the owner can
add it to the allowlist.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

import anthropic
from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from opsagent.agent import OpsAgent, daily_report_prompt, describe_api_error

logger = logging.getLogger(__name__)

TELEGRAM_LIMIT = 4096
HELP_TEXT = (
    "IT Ops Agent: ask me about tickets, SLAs and hardware assets.\n"
    "Examples:\n"
    "- Which P1 tickets are open right now?\n"
    "- Which laptops need attention?\n"
    "- Tell me about INC-1040\n\n"
    "Commands: /report runs the daily check, /reset starts a new conversation."
)


def split_message(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Split a long answer into Telegram-sized chunks, preferring line breaks."""
    text = text.strip() or "(no answer)"
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut].rstrip())
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return chunks


class ChatSessions:
    """Per-chat conversation history around one shared agent."""

    def __init__(self, agent: OpsAgent, max_history_messages: int = 40) -> None:
        self.agent = agent
        self.max_history_messages = max_history_messages
        self._histories: dict[int, list[dict[str, Any]]] = {}
        self._locks: dict[int, threading.Lock] = {}
        self._guard = threading.Lock()

    def _lock(self, chat_id: int) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(chat_id, threading.Lock())

    def ask(self, chat_id: int, text: str) -> str:
        with self._lock(chat_id):
            history = self._histories.get(chat_id, [])
            if len(history) > self.max_history_messages:
                # Start over instead of cutting old turns out of the middle: the API
                # expects earlier assistant turns to be passed back unchanged.
                history = []
            result = self.agent.run(text, history)
            self._histories[chat_id] = result.messages if result.can_continue else []
            return result.answer

    def reset(self, chat_id: int) -> None:
        with self._lock(chat_id):
            self._histories.pop(chat_id, None)

    def history_length(self, chat_id: int) -> int:
        return len(self._histories.get(chat_id, []))


def build_application(token: str, agent: OpsAgent, allowed_chat_ids: frozenset[int]) -> Application:
    sessions = ChatSessions(agent)
    allowed = filters.Chat(chat_id=list(allowed_chat_ids))

    async def reply(update: Update, text: str) -> None:
        for chunk in split_message(text):
            await update.effective_message.reply_text(chunk)

    async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        if chat_id in allowed_chat_ids:
            await reply(update, HELP_TEXT)
        else:
            await reply(
                update,
                f"This bot is private. Your chat ID is {chat_id}. "
                "Ask the owner to add it to TELEGRAM_ALLOWED_CHAT_IDS.",
            )

    async def answer(update: Update, context: ContextTypes.DEFAULT_TYPE, prompt: str) -> None:
        chat_id = update.effective_chat.id
        await context.bot.send_chat_action(chat_id, ChatAction.TYPING)
        try:
            text = await asyncio.to_thread(sessions.ask, chat_id, prompt)
        except anthropic.AnthropicError as exc:
            logger.warning("agent failed: %s", type(exc).__name__)
            text = describe_api_error(exc)
        await reply(update, text)

    async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await answer(update, context, update.effective_message.text)

    async def report(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # The digest is the reply itself, so no extra notification is needed.
        await answer(update, context, daily_report_prompt(notify=False))

    async def reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        sessions.reset(update.effective_chat.id)
        await reply(update, "Conversation reset.")

    application = Application.builder().token(token).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", start))
    application.add_handler(CommandHandler("report", report, filters=allowed))
    application.add_handler(CommandHandler("reset", reset, filters=allowed))
    application.add_handler(MessageHandler(allowed & filters.TEXT & ~filters.COMMAND, on_message))
    return application


def run_bot(token: str, agent: OpsAgent, allowed_chat_ids: frozenset[int]) -> None:
    if not allowed_chat_ids:
        logger.warning(
            "TELEGRAM_ALLOWED_CHAT_IDS is empty: the bot will answer nobody. "
            "Send /start to the bot to see your chat ID."
        )
    build_application(token, agent, allowed_chat_ids).run_polling()
