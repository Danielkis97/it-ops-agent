"""SQLite storage for tickets and assets.

The store is read-only for the agent: tools query it with parameterised SQL and
there is deliberately no "run arbitrary SQL" tool. A lock makes one connection
safe to share between the threads of the API server and the Telegram bot.
"""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from typing import Any

from opsagent import sample_data

SCHEMA = """
DROP TABLE IF EXISTS tickets;
DROP TABLE IF EXISTS assets;

CREATE TABLE assets (
    asset_id      TEXT PRIMARY KEY,
    asset_type    TEXT NOT NULL,
    model         TEXT NOT NULL,
    location      TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('in_use', 'in_stock', 'in_repair', 'retired')),
    assigned_to   TEXT NOT NULL DEFAULT '',
    purchase_date TEXT NOT NULL,
    warranty_end  TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    last_patched  TEXT NOT NULL
);

CREATE TABLE tickets (
    ticket_id      TEXT PRIMARY KEY,
    created_at     TEXT NOT NULL,
    title          TEXT NOT NULL,
    category       TEXT NOT NULL,
    priority       TEXT NOT NULL CHECK (priority IN ('P1', 'P2', 'P3', 'P4')),
    status         TEXT NOT NULL,
    assignee_team  TEXT NOT NULL,
    requester_dept TEXT NOT NULL,
    asset_id       TEXT REFERENCES assets (asset_id),
    resolved_at    TEXT
);

CREATE INDEX idx_tickets_status ON tickets (status);
CREATE INDEX idx_tickets_asset ON tickets (asset_id);
"""


class OpsStore:
    """Thin, thread-safe wrapper around one SQLite connection."""

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()

    def seed(self, now: datetime, seed: int = sample_data.SEED) -> None:
        """(Re)create the tables and fill them with the synthetic dataset."""
        tickets, assets = sample_data.generate(now, seed)
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA)
            self._conn.executemany(
                "INSERT INTO assets VALUES (:asset_id, :asset_type, :model, :location, :status, "
                ":assigned_to, :purchase_date, :warranty_end, :last_seen, :last_patched)",
                assets,
            )
            self._conn.executemany(
                "INSERT INTO tickets VALUES (:ticket_id, :created_at, :title, :category, "
                ":priority, :status, :assignee_team, :requester_dept, :asset_id, :resolved_at)",
                tickets,
            )

    def is_seeded(self) -> bool:
        rows = self.query(
            "SELECT count(*) AS n FROM sqlite_master WHERE type = 'table' AND name = 'tickets'"
        )
        return rows[0]["n"] == 1

    def query(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            return [dict(row) for row in cursor.fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()
