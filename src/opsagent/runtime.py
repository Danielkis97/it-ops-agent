"""Wiring: build the store, notifier, toolkit and agent from Settings."""

from __future__ import annotations

from opsagent.agent import OpsAgent
from opsagent.config import Settings
from opsagent.notify import ConsoleNotifier, Notifier, TelegramNotifier
from opsagent.store import OpsStore
from opsagent.tools import OpsToolkit, utc_now


def build_notifier(settings: Settings) -> Notifier:
    if settings.telegram_bot_token and settings.telegram_alert_chat_id:
        return TelegramNotifier(settings.telegram_bot_token, settings.telegram_alert_chat_id)
    return ConsoleNotifier()


def build_toolkit(settings: Settings) -> OpsToolkit:
    store = OpsStore(settings.db_path)
    # The default in-memory database is seeded fresh on every start, with timestamps
    # relative to now. A file database is seeded once (reset it with `opsagent seed`).
    if settings.db_path == ":memory:" or not store.is_seeded():
        store.seed(utc_now())
    return OpsToolkit(store, build_notifier(settings), max_notifications=settings.max_notifications)


def build_agent(settings: Settings, toolkit: OpsToolkit | None = None) -> OpsAgent:
    return OpsAgent(
        toolkit or build_toolkit(settings),
        model=settings.model,
        effort=settings.effort,
        max_steps=settings.max_steps,
        use_fallbacks=settings.use_fallbacks,
    )
