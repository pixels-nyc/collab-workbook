"""Durable SQLite action & approval ledger for PixOS compute runtimes (stdlib only).

Enforces server-side policy (never prompt-side):
- 0-CU runtimes (docker, kiri, free_api) auto-approve and log.
- CU-spending runtimes (colab) require explicit human approval or pre-approved
  batch opt-in before booting.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Optional

_DEFAULT_DB = Path.home() / ".local" / "share" / "pixos" / "compute_ledger.db"
ZERO_CU_RUNTIMES = frozenset({"docker", "kiri", "free_api", "local"})


class ComputeLedger:
    """Thread-safe, durable SQLite ledger of compute requests and approvals."""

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
                CREATE TABLE IF NOT EXISTS actions (
                    id TEXT PRIMARY KEY,
                    action TEXT NOT NULL,
                    runtime TEXT NOT NULL,
                    caller TEXT NOT NULL,
                    account_slug TEXT NOT NULL DEFAULT '',
                    tier TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    approved_by TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

    def request_action(
        self,
        *,
        action: str,
        runtime: str,
        caller: str = "interactive",
        account_slug: str = "",
        tier: str = "",
        pre_approved: bool = False,
        detail: str = "",
    ) -> dict[str, Any]:
        """Record a compute action and apply server-side approval policy."""
        now = round(time.time(), 3)
        aid = f"act-{uuid.uuid4().hex[:8]}"
        if runtime in ZERO_CU_RUNTIMES:
            status, approved_by = "approved", "policy:zero_cu"
        elif pre_approved:
            status, approved_by = "approved", f"opt-in:{caller}"
        else:
            status, approved_by = "pending_approval", ""

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO actions
                (id, action, runtime, caller, account_slug, tier, status, approved_by, detail, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (aid, action, runtime, caller, account_slug, tier, status, approved_by, detail, now, now),
            )
        return self.get(aid)  # type: ignore[return-value]

    def decide(self, action_id: str, *, approve: bool, actor: str = "human") -> Optional[dict[str, Any]]:
        now = round(time.time(), 3)
        status = "approved" if approve else "denied"
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE actions SET status=?, approved_by=?, updated_at=? WHERE id=? AND status='pending_approval'",
                (status, actor, now, action_id),
            )
            if cur.rowcount == 0:
                return self.get(action_id)
        return self.get(action_id)

    def mark(self, action_id: str, status: str, detail: str = "") -> Optional[dict[str, Any]]:
        now = round(time.time(), 3)
        with self._conn() as conn:
            conn.execute(
                "UPDATE actions SET status=?, detail=CASE WHEN ?!='' THEN ? ELSE detail END, updated_at=? WHERE id=?",
                (status, detail, detail, now, action_id),
            )
        return self.get(action_id)

    def get(self, action_id: str) -> Optional[dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
            return dict(row) if row else None

    def list_recent(self, *, status: Optional[str] = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM actions WHERE status=? ORDER BY created_at DESC LIMIT ?",
                    (status, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM actions ORDER BY created_at DESC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    def pending_count(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(*) FROM actions WHERE status='pending_approval'").fetchone()
            return int(row[0]) if row else 0
