"""Settings from environment variables (optionally loaded from a .env file).

Secrets (Anthropic key, Telegram token, webhook key) are only ever read from the
environment. ANTHROPIC_API_KEY is read by the Anthropic SDK itself.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _ids(raw: str) -> frozenset[int]:
    return frozenset(int(part) for part in raw.replace(" ", "").split(",") if part)


@dataclass(frozen=True)
class Settings:
    model: str = "claude-opus-5-5"
    effort: str = "medium"
    max_steps: int = 10
    use_fallbacks: bool = True
    db_path: str = ":memory:"
    max_notifications: int = 3
    api_key: str | None = None
    telegram_bot_token: str | None = None
    telegram_alert_chat_id: str | None = None
    telegram_allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)

    @classmethod
    def from_env(cls) -> Settings:
        effort = os.getenv("OPSAGENT_EFFORT", "medium").strip() or "medium"
        if effort not in EFFORT_LEVELS:
            raise ValueError(f"OPSAGENT_EFFORT must be one of {', '.join(EFFORT_LEVELS)}")
        return cls(
            model=os.getenv("OPSAGENT_MODEL", "").strip() or "claude-opus-5-5",
            effort=effort,
            max_steps=_int("OPSAGENT_MAX_STEPS", 10),
            use_fallbacks=os.getenv("OPSAGENT_FALLBACKS", "on").strip().lower() != "off",
            db_path=os.getenv("OPSAGENT_DB_PATH", "").strip() or ":memory:",
            max_notifications=_int("OPSAGENT_MAX_NOTIFICATIONS", 3),
            api_key=os.getenv("OPSAGENT_API_KEY") or None,
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN") or None,
            telegram_alert_chat_id=os.getenv("TELEGRAM_ALERT_CHAT_ID") or None,
            telegram_allowed_chat_ids=_ids(os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "")),
        )
