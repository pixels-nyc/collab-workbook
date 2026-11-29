#!/usr/bin/env python3
"""Studio capsule state emitter for pixelbar (stdlib only, <10ms, zero subprocess).

Reads ONLY local state files -- never spawns `colab sessions`, `ssh`, or
network calls in this path:
  - ~/.config/pix/colab/<account>/sessions.json (+ legacy colab-cli path)
  - $PIX_COLAB_DIR/{services.json,queues.jsonl,jobs/*/manifest.json}
  - read-only catalog.db (deep-test candidates), if present

Output schema matches pixelbar's Waybar-compatible `custom/*` contract
(see desktop/surfaces/nav/pixelbar/src/shim.rs: WaybarJsonPayload):
  {text, tooltip?, class (str or list), percentage?, alt?}
plus studio-specific detail keys (counts, burn_cu_hr, gates, services, queues)
which pixelbar ignores for display but the GTK popover consumes.
"""
import argparse
import json
import os
import sqlite3
import sys
import time

CU_PER_HR = {"T4": 1.0, "L4": 2.0, "G4": 2.0, "A100": 5.5, "H100": 8.0}


def _colab_dir():
    override = os.environ.get("PIX_COLAB_DIR")
    if override:
        return override
    real_home = os.environ.get("REAL_HOME") or os.path.expanduser("~")
    return os.path.join(real_home, ".config", "pix", "colab")


def _jobs_dir():
    return os.path.join(_colab_dir(), "jobs")


def _load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _read_lines(path):
    try:
        with open(path) as f:
            return f.readlines()
    except OSError:
        return []


def _iter_sessions():
    """Yield (name, gpu, pinned_mode) from every local sessions.json."""
    base = _colab_dir()
    seen = set()
    try:
        accounts = [d for d in os.listdir(base)
                    if os.path.isdir(os.path.join(base, d))]
    except OSError:
        accounts = []
    for acct in ["default"] + sorted(a for a in accounts if a != "default"):
        for name in ("sessions.json",):
            p = os.path.join(base, acct, name)
            try:
                with open(p) as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            items = data if isinstance(data, list) else data.get("sessions", [])
            for s in items:
                if not isinstance(s, dict):
                    continue
                nm = s.get("name", "?")
                if nm in seen:
                    continue
                seen.add(nm)
                yield nm, s.get("gpu", "?"), None
    # legacy colab-cli path
    real_home = os.environ.get("REAL_HOME") or os.path.expanduser("~")
    legacy = os.path.join(real_home, ".config", "colab-cli", "sessions.json")
    try:
        with open(legacy) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    items = data if isinstance(data, list) else data.get("sessions", [])
    for s in items:
        if isinstance(s, dict) and s.get("name") not in seen:
            seen.add(s.get("name"))
            yield s.get("name", "?"), s.get("gpu", "?"), None


def _pinned_services():
    svcs = _load_json(os.path.join(_colab_dir(), "services.json"), [])
    if isinstance(svcs, dict):
        svcs = svcs.get("services", [])
    out = []
    for s in svcs:
        if isinstance(s, dict):
            nm = s.get("session") or s.get("name") or "?"
            out.append({**s, "name": nm, "session": nm})
    return out


def _queued_counts():
    counts = {}
    for line in _read_lines(os.path.join(_colab_dir(), "queues.jsonl")):
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("status", "queued") != "queued":
            continue
        ft = e.get("file_type") or e.get("type") or "unknown"
        counts[ft] = counts.get(ft, 0) + 1
    return counts


def _flow_gates():
    gates = []
    jd = _jobs_dir()
    try:
        entries = sorted(os.listdir(jd))
    except OSError:
        return gates
    for job_id in entries:
        mp = os.path.join(jd, job_id, "manifest.json")
        try:
            with open(mp) as f:
                job = json.load(f)
        except (OSError, ValueError):
            continue
        for st in job.get("stages", []) or []:
            if isinstance(st, dict) and st.get("status") == "waiting_approval":
                gates.append({"job_id": job_id,
                              "stage_id": st.get("id", "?"),
                              "artifact": st.get("artifact", "")})
    return gates


def _deep_test_candidates():
    db = os.path.join(_colab_dir(), "catalog.db")
    if not os.path.isfile(db):
        return 0
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        row = con.execute(
            "SELECT COUNT(*) FROM models WHERE poi = 0 AND eval_status "
            "IN ('discovered','candidate','testing')").fetchone()
        con.close()
        return int(row[0]) if row else 0
    except (sqlite3.Error, OSError):
        return 0


def _eval_stats():
    """Read-only promoted-model + eval counts from catalog.db (0 when absent)."""
    db = os.path.join(_colab_dir(), "catalog.db")
    if not os.path.isfile(db):
        return 0, 0
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            prow = con.execute(
                "SELECT COUNT(*) FROM models WHERE eval_status = 'promoted' "
                "AND poi = 0").fetchone()
            promoted = int(prow[0]) if prow else 0
        except sqlite3.Error:
            promoted = 0
        try:
            erow = con.execute("SELECT COUNT(*) FROM model_evals").fetchone()
            evals = int(erow[0]) if erow else 0
        except sqlite3.Error:
            evals = 0
        con.close()
        return promoted, evals
    except (sqlite3.Error, OSError):
        return 0, 0


def collect_capsule_state():
    """Assemble the full capsule payload from local files only."""
    t0 = time.monotonic()
    sessions = list(_iter_sessions())
    pinned = _pinned_services()
    queues = _queued_counts()
    gates = _flow_gates()
    candidates = _deep_test_candidates()
    promoted_models, recent_evals = _eval_stats()
    burn = round(sum(CU_PER_HR.get(str(g).upper(), 0.0)
                     for _, g, _ in sessions), 2)
    n_queued = sum(queues.values())
    # Cold-boot amortization: ~2.5 CU boot vs ~0.5 CU/item; batches of 1-2
    # on a cold GPU spend >60% of the run just booting.
    est_batch_cu = round(2.5 + 0.5 * n_queued, 2) if n_queued else 0.0
    boot_overhead_warn = bool(n_queued and 1 <= n_queued <= 2 and not sessions)
    if gates:
        cls = "gate"
        text = f"⏸ {len(gates)} gate · ⚡ {burn:.1f} CU/h" if burn else f"⏸ {len(gates)} gate"
    elif sessions:
        cls = "warm"
        gpus = ",".join(sorted({str(g) for _, g, _ in sessions}))
        text = f"⚡ {gpus} · {burn:.1f} CU/h · 📦 {n_queued}q" if n_queued else f"⚡ {gpus} · {burn:.1f} CU/h"
    elif n_queued:
        cls = "queued"
        text = f"💤 0 CU · 📦 {n_queued}q"
    else:
        cls = "idle"
        text = "💤 studio"
    lines = []
    if sessions:
        lines.append("GPUs: " + ", ".join(f"{n} ({g})" for n, g, _ in sessions))
    else:
        lines.append("GPUs: none warm")
    lines.append(f"Burn: {burn:.1f} CU/h")
    if pinned:
        lines.append("Pinned: " + ", ".join(
            f"{s.get('name', '?')}[PIN:{s.get('mode', s.get('pin', '?'))}]"
            for s in pinned))
    if gates:
        lines.append("Gates: " + ", ".join(
            f"{g['job_id']}·{g['stage_id']}" for g in gates))
    if queues:
        lines.append("Queued: " + ", ".join(f"{k}×{v}"
                                            for k, v in sorted(queues.items())))
    if candidates:
        lines.append(f"Deep-test candidates: {candidates}")
    lines.append(f"Promoted models: {promoted_models} · Recent evals: {recent_evals}")
    if n_queued:
        lines.append(f"Est. batch cost: ~{est_batch_cu:.1f} CU")
    payload = {
        "text": text,
        "tooltip": "\n".join(lines),
        "class": ["studio-capsule", cls],
        "alt": cls,
        "counts": {"active_gpus": len(sessions), "pinned": len(pinned),
                   "queued": n_queued, "gates": len(gates),
                   "candidates": candidates,
                   "promoted_models": promoted_models,
                   "recent_evals": recent_evals},
        "burn_cu_hr": burn,
        "est_batch_cu": est_batch_cu,
        "boot_overhead_warn": boot_overhead_warn,
        "gates": gates,
        "services": pinned,
        "queues": queues,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 2),
    }
    return payload


def snapshot_path():
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return os.path.join(base, "pixos", "studio-capsule.json")


def write_capsule_snapshot(path=None):
    """Atomically write capsule JSON (tmp + os.replace) for inotify watchers."""
    dest = path or snapshot_path()
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = dest + f".tmp-{os.getpid()}"
    with open(tmp, "w") as f:
        json.dump(collect_capsule_state(), f)
        f.write("\n")
    os.replace(tmp, dest)
    return dest


def _mtime_fingerprint():
    d = _colab_dir()
    fps = [os.path.join(d, "services.json"),
           os.path.join(d, "queues.jsonl"),
           _jobs_dir()]
    try:
        fps += [os.path.join(d, a, "sessions.json")
                for a in os.listdir(d)
                if os.path.isdir(os.path.join(d, a))]
    except OSError:
        pass
    sig = []
    for p in fps:
        try:
            sig.append((p, os.path.getmtime(p)))
        except OSError:
            pass
    return sig


def main(argv=None):
    p = argparse.ArgumentParser(prog="capsule_state",
                                description="Studio capsule state for pixelbar.")
    p.add_argument("--json", action="store_true",
                   help="print capsule JSON to stdout")
    p.add_argument("--write", action="store_true",
                   help="atomically write snapshot file")
    p.add_argument("--watch", type=float, default=0, metavar="SEC",
                   help="loop: rewrite snapshot when mtimes change")
    p.add_argument("--path", default=None)
    a = p.parse_args(argv)
    if a.watch and a.watch > 0:
        last = None
        while True:
            sig = _mtime_fingerprint()
            if sig != last:
                write_capsule_snapshot(a.path)
                last = sig
            time.sleep(a.watch)
        return 0
    if a.write:
        print(write_capsule_snapshot(a.path))
        return 0
    print(json.dumps(collect_capsule_state()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
