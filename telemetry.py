#!/usr/bin/env python3
"""Append-only boot-time telemetry ledger for `pixos colab`."""
import json
import os
from datetime import datetime, timezone

REAL_HOME = os.environ.get("REAL_HOME") or (
    "/home/super" if os.path.exists("/home/super") else os.path.expanduser("~")
)
LEDGER_FILE = os.path.join(REAL_HOME, ".config", "pix", "colab", "boot_history.jsonl")


def format_duration(secs):
    s = int(round(secs or 0))
    return f"{s}s" if s < 60 else f"{s // 60}m{s % 60:02d}s"


def record_boot(workflow, model, runtime, gpu, account, phases, ok=True, reused=False, path=None):
    target = path or LEDGER_FILE
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    row = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "account": account or "default",
        "workflow": workflow,
        "model": model or "",
        "runtime": runtime,
        "gpu": gpu,
        "ok": bool(ok),
        "reused": bool(reused),
        **{k: round(float(v), 1) for k, v in (phases or {}).items()},
    }
    with open(target, "a") as f:
        f.write(json.dumps(row) + "\n")
    return row


def summarize_boots(workflow=None, path=None):
    target = path or LEDGER_FILE
    groups = {}
    try:
        with open(target) as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    r = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                if workflow and r.get("workflow") != workflow:
                    continue
                key = (r.get("workflow", "?"), r.get("runtime", "?"), r.get("gpu", "?"))
                groups.setdefault(key, []).append(r)
    except FileNotFoundError:
        return {}
    out = {}
    for key, rows in groups.items():
        totals = [float(r.get("total_s", 0)) for r in rows if r.get("total_s") is not None]
        oks = sum(1 for r in rows if r.get("ok"))
        out[key] = {
            "runs": len(rows),
            "ok_pct": int(round(100 * oks / len(rows))),
            "avg_s": round(sum(totals) / len(totals), 1) if totals else 0.0,
            "last_s": totals[-1] if totals else 0.0,
            "cold_avg_s": _avg([float(r["total_s"]) for r in rows if not r.get("reused") and "total_s" in r]),
            "warm_avg_s": _avg([float(r["total_s"]) for r in rows if r.get("reused") and "total_s" in r]),
        }
    return out


def _avg(vals):
    return round(sum(vals) / len(vals), 1) if vals else None


# Fallback cold-boot priors (seconds) before real runs are recorded
EST_BOOT_PRIORS_S = {
    "vllm": 180,
    "llama-server": 60,
    "comfyui": 110,
    "diffusers": 100,
    "gradio": 120,
}


def build_matrix(workflows, gpu_vram, cu_per_hr, gpus=("T4", "L4", "A100"), path=None):
    """Join static workflows + empirical boot_history.jsonl into a Model x GPU matrix."""
    summary = summarize_boots(path=path)
    rows = []
    for wf_name, wf in sorted(workflows.items()):
        rt = wf.get("runtime", "comfyui")
        min_vram = int(wf.get("min_vram_gb", 0))
        cells = {}
        for g in gpus:
            vram = gpu_vram.get(g, 0)
            rate = cu_per_hr.get(g, 0)
            if min_vram and vram < min_vram:
                cells[g] = {"fits": False, "label": "✗ OOM", "measured": False}
                continue
            st = summary.get((wf_name, rt, g))
            if st and st.get("cold_avg_s") is not None:
                lbl = f"✓ {format_duration(st['cold_avg_s'])}"
                if st.get("warm_avg_s") is not None:
                    lbl += f"/{format_duration(st['warm_avg_s'])}"
                cells[g] = {"fits": True, "measured": True, "cold_s": st["cold_avg_s"],
                            "warm_s": st.get("warm_avg_s"), "cu_per_hr": rate, "label": lbl}
            else:
                prior = EST_BOOT_PRIORS_S.get(rt, 120)
                cells[g] = {"fits": True, "measured": False, "cold_s": prior,
                            "warm_s": None, "cu_per_hr": rate,
                            "label": f"~ {format_duration(prior)}"}
        rows.append({
            "workflow": wf_name, "runtime": rt, "repo": wf.get("repo") or "",
            "license": wf.get("license", "check"), "min_vram_gb": min_vram,
            "cells": cells,
        })
    return rows
