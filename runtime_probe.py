#!/usr/bin/env python3
"""Fast GPU capacity probing for Colab AI runtime.

Low-latency VRAM/GPU-type probe with result caching so repeated
orchestration decisions never re-spawn `nvidia-smi`.

Latency budget: a cached probe must return in <50ms; a fresh probe
targets <2s (one lightweight `nvidia-smi` query, no NVML init loops).
"""

import re
import subprocess
import time

# Latency budgets (seconds)
CACHED_PROBE_BUDGET_S = 0.05
FRESH_PROBE_BUDGET_S = 2.0

# Canonical GPU classes in the G4/A100 -> L4 fallback chain.
GPU_A100 = "A100"
GPU_G4 = "G4"      # G4dn family (NVIDIA T4)
GPU_L4 = "L4"

_CACHE = {}


def clear_cache():
    _CACHE.clear()


def _classify(name):
    n = (name or "").upper().replace("NVIDIA ", "")
    if "A100" in n:
        return GPU_A100
    if "L4" in n:
        return GPU_L4
    if "T4" in n or n.startswith("G4") or "G4DN" in n:
        return GPU_G4
    return "UNKNOWN"


def _parse_smi_csv(text):
    """Parse `nvidia-smi --query-gpu=name,memory.total --format=csv,noheader`."""
    gpus = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        name = parts[0]
        vram_mb = 0
        if len(parts) > 1:
            m = re.search(r"([\d.]+)", parts[1])
            if m:
                val = float(m.group(1))
                # nvidia-smi reports memory.total in MiB already.
                vram_mb = int(val / 1024) if "G" in parts[1].upper() else int(val)
                if "G" in parts[1].upper() and vram_mb < 100:
                    vram_mb = int(val * 1024)
        gpus.append({"name": name, "gpu_class": _classify(name),
                     "vram_mb": vram_mb})
    return gpus


def probe(timeout_s=FRESH_PROBE_BUDGET_S, use_cache=True, runner=None):
    """Probe GPU capacity. Returns dict with gpus list, total_vram_mb, elapsed_s.

    `runner` is an injectable `fn(cmd, timeout)` -> stdout text (for tests).
    """
    if use_cache and "result" in _CACHE:
        cached = dict(_CACHE["result"])
        cached["cached"] = True
        cached["elapsed_s"] = 0.0
        return cached
    start = time.monotonic()
    run = runner or _default_runner
    try:
        out = run(["nvidia-smi", "--query-gpu=name,memory.total",
                   "--format=csv,noheader"], timeout_s)
    except Exception:
        out = ""
    gpus = _parse_smi_csv(out or "")
    result = {"gpus": gpus,
              "total_vram_mb": sum(g.get("vram_mb", 0) for g in gpus),
              "primary_class": gpus[0]["gpu_class"] if gpus else "NONE",
              "elapsed_s": time.monotonic() - start,
              "cached": False}
    _CACHE["result"] = dict(result)
    return result


def _default_runner(cmd, timeout_s):
    out = subprocess.run(cmd, capture_output=True, text=True,
                         timeout=timeout_s)
    return out.stdout if out.returncode == 0 else ""
