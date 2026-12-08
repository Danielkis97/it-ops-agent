"""Notification channels used by the send_notification tool."""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_MAX_LEN = 4096


class NotificationError(Exception):
    """Raised when a channel fails. The message never contains credentials."""


class Notifier(Protocol):
    name: str

    def send(self, text: str) -> None: ...


class ConsoleNotifier:
    """Dry-run channel: logs the message and keeps it in memory (used without Telegram)."""

    name = "console"

    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, text: str) -> None:
        self.sent.append(text)
        logger.warning("NOTIFICATION (dry run, no Telegram configured):\n%s", text)


class TelegramNotifier:
    """Sends a message to one Telegram chat through the Bot API."""

    name = "telegram"

    def __init__(self, token: str, chat_id: str, client: httpx.Client | None = None) -> None:
        self._token = token
        self._chat_id = chat_id
        self._client = client or httpx.Client(timeout=10.0)

    def send(self, text: str) -> None:
        url = f"{TELEGRAM_API}/bot{self._token}/sendMessage"
        try:
            response = self._client.post(
                url, json={"chat_id": self._chat_id, "text": text[:TELEGRAM_MAX_LEN]}
            )
        except httpx.HTTPError as exc:
            # httpx error messages include the URL, and the URL includes the bot token.
            raise NotificationError(f"Telegram request failed ({type(exc).__name__})") from None
        if response.status_code != 200:
            raise NotificationError(f"Telegram API returned HTTP {response.status_code}")
