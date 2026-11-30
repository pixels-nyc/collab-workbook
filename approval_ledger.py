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
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    workload TEXT NOT NULL DEFAULT 'llm',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL,
                    worker_node TEXT NOT NULL DEFAULT '',
                    lease_until REAL NOT NULL DEFAULT 0,
                    result_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS node_beacons (
                    node TEXT PRIMARY KEY,
                    tailnet_ip TEXT NOT NULL DEFAULT '',
                    lan_ips_json TEXT NOT NULL DEFAULT '[]',
                    default_gw TEXT NOT NULL DEFAULT '',
                    nics_up_json TEXT NOT NULL DEFAULT '[]',
                    has_warp INTEGER NOT NULL DEFAULT 0,
                    tailscale_state TEXT NOT NULL DEFAULT 'unknown',
                    host_dns_ok INTEGER NOT NULL DEFAULT 1,
                    verdict TEXT NOT NULL DEFAULT '',
                    last_seen_at REAL NOT NULL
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

    def enqueue_job(self, *, kind: str, workload: str = "llm", payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        now = round(time.time(), 3)
        jid = f"job-{uuid.uuid4().hex[:8]}"
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO jobs (id, kind, workload, payload_json, status, created_at, updated_at) VALUES (?, ?, ?, ?, 'queued', ?, ?)",
                (jid, kind, workload, json.dumps(payload or {}), now, now),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            return dict(row)

    def claim_job(self, *, worker_node: str, workloads: Optional[list[str]] = None, lease_ttl_s: float = 300.0, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        """Atomically claim one queued (or lease-expired) job for worker_node."""
        t = time.time() if now is None else now
        lease_until = round(t + lease_ttl_s, 3)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # Re-queue any jobs whose worker lease expired (e.g. Wi-Fi drop)
            conn.execute(
                "UPDATE jobs SET status='queued', worker_node='', lease_until=0, updated_at=? WHERE status='claimed' AND lease_until > 0 AND lease_until <= ?",
                (round(t, 3), t),
            )
            if workloads:
                marks = ",".join("?" for _ in workloads)
                row = conn.execute(
                    f"SELECT id FROM jobs WHERE status='queued' AND workload IN ({marks}) ORDER BY created_at ASC LIMIT 1",
                    tuple(workloads),
                ).fetchone()
            else:
                row = conn.execute("SELECT id FROM jobs WHERE status='queued' ORDER BY created_at ASC LIMIT 1").fetchone()
            if not row:
                return None
            jid = row["id"]
            conn.execute(
                "UPDATE jobs SET status='claimed', worker_node=?, lease_until=?, updated_at=? WHERE id=?",
                (worker_node, lease_until, round(t, 3), jid),
            )
            claimed = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            return dict(claimed) if claimed else None

    def complete_job(self, job_id: str, *, ok: bool = True, result: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
        now = round(time.time(), 3)
        status = "done" if ok else "failed"
        with self._conn() as conn:
            conn.execute(
                "UPDATE jobs SET status=?, result_json=?, lease_until=0, updated_at=? WHERE id=?",
                (status, json.dumps(result or {}), now, job_id),
            )
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_jobs(self, *, status: Optional[str] = None, limit: int = 30) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if status:
                rows = conn.execute("SELECT * FROM jobs WHERE status=? ORDER BY created_at DESC LIMIT ?", (status, int(limit))).fetchall()
            else:
                rows = conn.execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (int(limit),)).fetchall()
            return [dict(r) for r in rows]

    def record_beacon(self, beacon: dict[str, Any]) -> dict[str, Any]:
        now = round(float(beacon.get("last_seen_at") or time.time()), 3)
        node = str(beacon.get("node") or "unknown").strip()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO node_beacons
                (node, tailnet_ip, lan_ips_json, default_gw, nics_up_json, has_warp, tailscale_state, host_dns_ok, verdict, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node) DO UPDATE SET
                    tailnet_ip=excluded.tailnet_ip,
                    lan_ips_json=excluded.lan_ips_json,
                    default_gw=excluded.default_gw,
                    nics_up_json=excluded.nics_up_json,
                    has_warp=excluded.has_warp,
                    tailscale_state=excluded.tailscale_state,
                    host_dns_ok=excluded.host_dns_ok,
                    verdict=excluded.verdict,
                    last_seen_at=excluded.last_seen_at
                """,
                (
                    node,
                    str(beacon.get("tailnet_ip") or ""),
                    json.dumps(list(beacon.get("lan_ips") or [])),
                    str(beacon.get("default_gw") or ""),
                    json.dumps(list(beacon.get("nics_up") or [])),
                    1 if beacon.get("has_warp") else 0,
                    str(beacon.get("tailscale_state") or "unknown"),
                    1 if beacon.get("host_dns_ok", True) else 0,
                    str(beacon.get("verdict") or ""),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM node_beacons WHERE node=?", (node,)).fetchone()
            return dict(row)

    def list_beacons(self, *, dark_after_s: float = 180.0, now: Optional[float] = None) -> list[dict[str, Any]]:
        t = time.time() if now is None else now
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM node_beacons ORDER BY node ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            age = max(0.0, round(t - float(d["last_seen_at"]), 1))
            d["age_s"] = age
            d["status"] = "dark" if age > dark_after_s else "online"
            d["lan_ips"] = json.loads(d.pop("lan_ips_json", "[]") or "[]")
            d["nics_up"] = json.loads(d.pop("nics_up_json", "[]") or "[]")
            d["has_warp"] = bool(d["has_warp"])
            d["host_dns_ok"] = bool(d["host_dns_ok"])
            out.append(d)
        return out
