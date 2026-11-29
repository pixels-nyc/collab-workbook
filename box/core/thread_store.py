"""Durable SQLite mapping from coding-harness thread keys to browser chat IDs.

Lets OpenCode, Pi, Pi Durable, and Nod resume their exact browser conversation
(site + profile + chat_id + turn_count) across restarts and parallel agents
without colliding on a shared active tab. 100% Python stdlib.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Optional

_DEFAULT_DB = Path.home() / ".local" / "share" / "pixos" / "box_threads.db"


class ThreadStore:
    def __init__(self, db_path: Path = _DEFAULT_DB):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS threads (
                    thread_key TEXT NOT NULL,
                    site TEXT NOT NULL,
                    profile TEXT NOT NULL DEFAULT 'default',
                    chat_id TEXT NOT NULL,
                    url TEXT NOT NULL DEFAULT '',
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (thread_key, site, profile)
                )
                """
            )

    def bind(
        self,
        thread_key: str,
        *,
        site: str,
        chat_id: str,
        profile: str = "default",
        url: str = "",
        turn_count: int = 0,
    ) -> dict[str, Any]:
        now = round(time.time(), 3)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO threads (thread_key, site, profile, chat_id, url, turn_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(thread_key, site, profile) DO UPDATE SET
                    chat_id=excluded.chat_id,
                    url=CASE WHEN excluded.url != '' THEN excluded.url ELSE threads.url END,
                    turn_count=excluded.turn_count,
                    updated_at=excluded.updated_at
                """,
                (thread_key, site, profile, chat_id, url, int(turn_count), now),
            )
        return self.get(thread_key, site=site, profile=profile)  # type: ignore[return-value]

    def get(self, thread_key: str, *, site: str, profile: str = "default") -> Optional[dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM threads WHERE thread_key=? AND site=? AND profile=?",
                (thread_key, site, profile),
            ).fetchone()
            return dict(row) if row else None

    def list_threads(self, *, site: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if site:
                rows = conn.execute(
                    "SELECT * FROM threads WHERE site=? ORDER BY updated_at DESC LIMIT ?",
                    (site, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM threads ORDER BY updated_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    def forget(self, thread_key: str, *, site: str, profile: str = "default") -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM threads WHERE thread_key=? AND site=? AND profile=?",
                (thread_key, site, profile),
            )
            return cur.rowcount > 0
