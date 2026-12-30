"""Remembers which tickets are done, so nothing is answered twice."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path


class State:
    def __init__(self, path: str | Path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS tickets "
            "(id TEXT PRIMARY KEY, sender TEXT, status TEXT, at REAL)"
        )

    def status(self, ticket_id: str) -> str | None:
        row = self.db.execute("SELECT status FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        return row[0] if row else None

    def record(self, ticket_id: str, sender: str, status: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO tickets VALUES (?, ?, ?, ?)",
                (ticket_id, sender, status, time.time()),
            )

    def sent_today(self, sender: str) -> int:
        """Automatic replies to this address in the last 24 hours."""
        return self.db.execute(
            "SELECT COUNT(*) FROM tickets WHERE sender = ? AND at > ? "
            "AND status IN ('sending', 'send', 'send-unconfirmed')",
            (sender, time.time() - 86400),
        ).fetchone()[0]

    def close(self) -> None:
        self.db.close()
