#!/usr/bin/env python3
"""Append-only CU spend ledger, budget ceilings & orphan reaper (stdlib only)."""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone

try:
    from compute import queue_ctl as _q
    _STATE_DIR = os.path.dirname(_q._queues_path())
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from compute import queue_ctl as _q
    _STATE_DIR = os.path.dirname(_q._queues_path())

LEDGER = os.path.join(_STATE_DIR, "cu_ledger.jsonl")
DEFAULT_MAX_DAILY_CU = None  # unset = no ceiling
DEFAULT_MAX_RUN_CU = None
SAFETY_FLOOR_CU = 20.0


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_spend(account, session, gpu, duration_s, cu_burned, task=""):
    os.makedirs(os.path.dirname(LEDGER) or ".", exist_ok=True)
    rec = {"ts": _now(), "account": account or "", "session": session or "",
           "gpu": gpu or "", "duration_s": round(float(duration_s or 0), 1),
           "cu_burned": round(float(cu_burned or 0), 4), "task": task or ""}
    with open(LEDGER, "a") as f:
        f.write(json.dumps(rec) + "\n")
    return rec


def _read_ledger():
    if not os.path.isfile(LEDGER):
        return []
    out = []
    with open(LEDGER) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def daily_spend(account=None):
    day = datetime.now(timezone.utc).date().isoformat()
    total = 0.0
    for r in _read_ledger():
        if account is not None and r.get("account") != account:
            continue
        if str(r.get("ts", ""))[:10] == day:
            total += float(r.get("cu_burned", 0) or 0)
    return round(total, 4)


def check_budget(est_cu, account=None, max_run_cu=None, max_daily_cu=None):
    spent = daily_spend(account)
    est = float(est_cu or 0)
    if max_run_cu is not None and est > float(max_run_cu):
        return {"allowed": False, "daily_spent_cu": spent,
                "remaining_daily_cu": None if max_daily_cu is None
                else round(float(max_daily_cu) - spent, 4),
                "reason": f"est {est} CU exceeds per-run cap {max_run_cu}"}
    if max_daily_cu is not None and spent + est > float(max_daily_cu):
        return {"allowed": False, "daily_spent_cu": spent,
                "remaining_daily_cu": round(float(max_daily_cu) - spent, 4),
                "reason": f"daily cap {max_daily_cu} CU would be exceeded "
                          f"({spent} + {est})"}
    return {"allowed": True, "daily_spent_cu": spent,
            "remaining_daily_cu": None if max_daily_cu is None
            else round(float(max_daily_cu) - spent, 4),
            "reason": ""}


def recommend_account(accounts_cu, est_cu, min_cu=SAFETY_FLOOR_CU):
    """Richest-CU account with headroom above the safety floor after this run."""
    best, best_cu = None, -1.0
    for acct, cu in (accounts_cu or {}).items():
        try:
            head = float(cu) - float(est_cu or 0)
        except (TypeError, ValueError):
            continue
        if head >= float(min_cu) and float(cu) > best_cu:
            best, best_cu = acct, float(cu)
    return best


def reap_orphans(colab_mod, account=None, max_idle_min=30):
    """Stop sessions that are idle/orphaned; logs final spend. Returns reaped list."""
    reaped = []
    try:
        sessions = colab_mod._load_sessions(account) if hasattr(colab_mod, "_load_sessions") else []
    except Exception:
        sessions = []
    now = time.time()
    for name, rec in sessions:
        idle_s = now - float(rec.get("last_hit_at", rec.get("pinned_at", now)))
        orphaned = bool(rec.get("orphaned"))
        if orphaned or idle_s > max_idle_min * 60:
            try:
                colab_mod.cmd_down(type("N", (), {"name": name, "account": account,
                                                 "all": False, "idle": None})())
                est = float(rec.get("est_cu_burned", 0) or 0)
                log_spend(account, name, rec.get("gpu", ""), idle_s, est, task="orphan-reap")
                reaped.append(name)
            except Exception:
                continue
    return reaped


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pixos cost-guard",
                                 description="CU ledger + budget ceilings.")
    ap.add_argument("--db", default=None)  # compat: ignored, ledger is JSONL
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status", help="Show today's spend.")
    st.add_argument("--account", default=None)
    st.add_argument("--json", action="store_true")
    ck = sub.add_parser("check", help="Check a planned run against caps.")
    ck.add_argument("--est-cu", type=float, required=True)
    ck.add_argument("--account", default=None)
    ck.add_argument("--max-run", type=float, default=None)
    ck.add_argument("--max-daily", type=float, default=None)
    ck.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "status":
        out = {"daily_spent_cu": daily_spend(a.account), "account": a.account}
        print(json.dumps(out, indent=2) if a.json else
              f"today: {out['daily_spent_cu']} CU" + (f" ({a.account})" if a.account else ""))
    elif a.cmd == "check":
        out = check_budget(a.est_cu, a.account, a.max_run, a.max_daily)
        print(json.dumps(out, indent=2) if a.json else
              ("ALLOWED" if out["allowed"] else f"BLOCKED: {out['reason']}"))
        return 0 if out["allowed"] else 2


if __name__ == "__main__":
    main()
