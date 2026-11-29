#!/usr/bin/env python3
"""3-phase expected vs. actual compute timing (boot, per-item, idle) + EWMA calibration."""
from datetime import datetime, timezone
import json
import os
import sqlite3

from compute.catalog_db import DEFAULT_DB, connect_db

CU_PER_HR = {"CPU": 0.0, "T4": 1.10, "L4": 1.94, "A100": 5.30, "A100-80": 7.00}

# Conservative Day-1 priors: runtime -> (boot_s, item_s)
DEFAULT_PRIORS = {
    "comfyui":      (150.0, 12.0),
    "diffusers":    (110.0, 8.0),
    "vllm":         (180.0, 3.0),
    "llama-server": (95.0,  2.5),
    "gradio":       (130.0, 10.0),
    "transformers": (85.0,  4.0),
}

TIMING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS runtime_timings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id        TEXT NOT NULL,
    gpu             TEXT NOT NULL,
    runtime         TEXT NOT NULL,
    exec_mode       TEXT NOT NULL,
    est_boot_s      REAL,
    actual_boot_s   REAL,
    est_item_s      REAL,
    actual_item_s   REAL,
    item_count      INTEGER DEFAULT 1,
    idle_s          REAL DEFAULT 0.0,
    wall_s          REAL DEFAULT 0.0,
    est_cu          REAL DEFAULT 0.0,
    actual_cu       REAL DEFAULT 0.0,
    drift_flag      INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_timings_key ON runtime_timings(model_id, gpu, runtime);
"""


def _ensure_table(con):
    con.executescript(TIMING_SCHEMA_SQL)
    con.commit()


def estimate_timing(con, model_id, gpu="L4", runtime="comfyui", batch_size=1):
    """Return calibrated (EWMA) or Day-1 prior timing + CU estimate + boot-overhead warning."""
    _ensure_table(con)
    rows = con.execute("""
        SELECT actual_boot_s, actual_item_s
        FROM runtime_timings
        WHERE model_id = ? AND gpu = ? AND runtime = ?
          AND actual_boot_s IS NOT NULL
        ORDER BY id DESC LIMIT 10
    """, (model_id, gpu, runtime)).fetchall()

    if rows:
        # Exponentially weighted moving average (alpha=0.4, newest first)
        boot_s = rows[0]["actual_boot_s"]
        item_vals = [r["actual_item_s"] for r in rows if r["actual_item_s"] is not None]
        item_s = item_vals[0] if item_vals else DEFAULT_PRIORS.get(runtime, (120.0, 10.0))[1]
        for r in rows[1:]:
            boot_s = 0.6 * boot_s + 0.4 * r["actual_boot_s"]
            if r["actual_item_s"] is not None:
                item_s = 0.6 * item_s + 0.4 * r["actual_item_s"]
        source, samples = "measured", len(rows)
    else:
        boot_s, item_s = DEFAULT_PRIORS.get(runtime, (120.0, 10.0))
        source, samples = "prior", 0

    n = max(1, int(batch_size))
    proc_s = n * item_s
    total_s = boot_s + proc_s
    cu_hr = CU_PER_HR.get(gpu, 1.94)
    est_cu = round((total_s / 3600.0) * cu_hr, 4)
    boot_share = round(boot_s / max(total_s, 1.0), 2)
    advice = (
        "Boot overhead >60% of run — consider pinning a warm service or batching more items."
        if boot_share > 0.60 else ""
    )
    return {
        "model_id": model_id,
        "gpu": gpu,
        "runtime": runtime,
        "batch_size": n,
        "est_boot_s": round(boot_s, 1),
        "est_item_s": round(item_s, 2),
        "est_total_s": round(total_s, 1),
        "est_cu": est_cu,
        "boot_overhead_pct": int(boot_share * 100),
        "source": source,
        "samples": samples,
        "advice": advice,
    }


def record_actual_timing(con, *, model_id, gpu, runtime, exec_mode,
                         est_boot_s, actual_boot_s, est_item_s, actual_item_s,
                         item_count=1, idle_s=0.0, wall_s=0.0):
    """Persist real timing, compute CU waste + drift flag (>2.0x boot or >1.8x per-item)."""
    _ensure_table(con)
    cu_hr = CU_PER_HR.get(gpu, 1.94)
    est_total = (est_boot_s or 0.0) + max(1, int(item_count)) * (est_item_s or 0.0)
    est_cu = round((est_total / 3600.0) * cu_hr, 4)
    actual_wall = wall_s or ((actual_boot_s or 0.0) + max(1, int(item_count)) * (actual_item_s or 0.0) + (idle_s or 0.0))
    actual_cu = round((actual_wall / 3600.0) * cu_hr, 4)

    boot_drift = bool(est_boot_s and actual_boot_s and actual_boot_s > 2.0 * est_boot_s)
    item_drift = bool(est_item_s and actual_item_s and actual_item_s > 1.8 * est_item_s)
    drift = boot_drift or item_drift
    waste_pct = round(((idle_s or 0.0) / max(actual_wall, 1.0)) * 100.0, 1)

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    con.execute("""
        INSERT INTO runtime_timings (
            model_id, gpu, runtime, exec_mode, est_boot_s, actual_boot_s,
            est_item_s, actual_item_s, item_count, idle_s, wall_s,
            est_cu, actual_cu, drift_flag, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        model_id, gpu, runtime, exec_mode, est_boot_s, actual_boot_s,
        est_item_s, actual_item_s, int(item_count), idle_s, actual_wall,
        est_cu, actual_cu, int(drift), now,
    ))
    con.commit()
    return {
        "est_cu": est_cu,
        "actual_cu": actual_cu,
        "cu_delta": round(actual_cu - est_cu, 4),
        "waste_pct": waste_pct,
        "boot_drift": boot_drift,
        "item_drift": item_drift,
        "auto_failure_modes": ["slow_boot"] if drift else [],
    }
