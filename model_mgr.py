#!/usr/bin/env python3
"""model_mgr.py — Local/fleet weight & VRAM manager (stdlib-only).

Sits alongside batch queues (queue_ctl) and pinned warm services:
weights referenced by queued/running items or pinned leases are LOCKED
and never proposed for pruning.
"""
import argparse
import json
import os
import shlex
import subprocess
import sys
import time

WEIGHT_EXTS = (".safetensors", ".gguf", ".ckpt", ".bin", ".onnx")

GPU_VRAM_GB = {"T4": 16.0, "L4": 24.0, "A100": 40.0, "A100-80": 80.0}

# Rough per-model VRAM footprint estimates (GB) when size unknown.
MODEL_VRAM_HINTS = {"flux": 12.0, "sdxl": 8.0, "sd15": 4.0, "trellis": 10.0,
                    "wan": 14.0, "llm": 16.0, "default": 6.0}


def _default_roots():
    home = os.path.expanduser("~")
    return [os.path.join(home, "pixos", "media"),
            os.path.join(home, ".cache", "huggingface", "hub"),
            "/tmp/hf_cache"]


def _model_roots(roots=None):
    if roots:
        return list(roots)
    env = os.environ.get("PIXOS_MODEL_DIRS")
    if env:
        return [p for p in env.split(os.pathsep) if p]
    return _default_roots()


def _locked_names():
    """Names/paths referenced by queued/running items or pinned services."""
    locked = set()
    try:
        from compute.queue_ctl import list_queue, list_services
    except ImportError:
        try:
            from queue_ctl import list_queue, list_services  # noqa
        except ImportError:
            return locked
    try:
        for it in list_queue():
            if it.get("status") in ("queued", "running"):
                for key in ("model", "path"):
                    v = it.get(key)
                    if v:
                        locked.add(str(v))
    except Exception:
        pass
    try:
        for s in list_services():
            for key in ("session", "model"):
                v = s.get(key)
                if v:
                    locked.add(str(v))
    except Exception:
        pass
    return locked


def scan_weights(roots=None):
    """Inventory weight files; locked_by set when queued/pinned refs match."""
    locked = _locked_names()
    out = []
    for root in _model_roots(roots):
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for fn in files:
                ext = os.path.splitext(fn)[1].lower()
                if ext not in WEIGHT_EXTS:
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                name = os.path.splitext(fn)[0]
                hits = [l for l in locked
                        if l and (l == name or l == full or l in full
                                  or name in l)]
                out.append({"path": full, "name": name, "ext": ext,
                            "size_gb": round(st.st_size / 1e9, 3),
                            "mtime": st.st_mtime,
                            "format": ext.lstrip("."),
                            "locked_by": hits[0] if hits else None})
    out.sort(key=lambda w: w["path"])
    return out


def _estimate_vram_gb(model, size_gb=0.0):
    if size_gb:
        return min(size_gb * 1.3, 70.0)
    m = (model or "").lower()
    for key, hint in MODEL_VRAM_HINTS.items():
        if key in m:
            return hint
    return MODEL_VRAM_HINTS["default"]


def plan_vram_pack(batch_plan, gpu="L4"):
    """Group queued items by model; flag OOM risk before booting a GPU."""
    vram = GPU_VRAM_GB.get(gpu, 24.0)
    groups_in = (batch_plan or {}).get("groups", [])
    groups, warnings, total = [], [], 0
    for g in groups_in:
        model, count = g.get("model", "default"), g.get("count", 0)
        est = _estimate_vram_gb(model)
        oom = est > vram
        if oom:
            warnings.append(f"{model}: ~{est:.0f}GB > {gpu} {vram:.0f}GB")
        groups.append({"model": model, "file_type": g.get("file_type"),
                       "count": count, "est_vram_gb": round(est, 1),
                       "fits": not oom, "oom_risk": oom,
                       "item_ids": g.get("item_ids", [])})
        total += count
    return {"gpu": gpu, "vram_gb": vram, "total_items": total,
            "model_loads": len(groups), "groups": groups,
            "warnings": warnings}


def prune_candidates(roots=None, max_total_gb=50.0, apply=False):
    """Dry-run LRU prune plan (apply=False default); never touches locked."""
    weights = scan_weights(roots)
    total = sum(w["size_gb"] for w in weights)
    # Recompute unrounded total so tiny test weights still trigger pruning.
    raw_total = 0.0
    for w in weights:
        try:
            raw_total += os.path.getsize(w["path"]) / 1e9
        except OSError:
            raw_total += w["size_gb"]
    total = raw_total
    free = [w for w in weights if not w.get("locked_by")]
    free.sort(key=lambda w: w["mtime"])
    candidates, freed = [], 0.0
    over = total - max_total_gb
    if over > 0:
        for w in free:
            if freed >= over:
                break
            candidates.append(w["path"])
            freed += w["size_gb"]
    result = {"total_gb": round(total, 3), "max_total_gb": max_total_gb,
              "candidates": candidates,
              "would_free_gb": round(freed, 3),
              "locked_kept": sum(1 for w in weights if w.get("locked_by")),
              "applied": False}
    if apply and candidates:
        for p in candidates:
            try:
                os.remove(p)
            except OSError:
                pass
        result["applied"] = True
    return result


def sync_weight(local_path, peer_host, remote_dir="~/pixos/models"):
    """Copy a weight to a peer if not already present (rsync, fallback scp)."""
    if not os.path.isfile(local_path):
        return {"ok": False, "error": f"missing {local_path}"}
    base = os.path.basename(local_path)
    remote = f"{remote_dir.rstrip('/')}/{base}"
    check = subprocess.run(
        ["ssh", peer_host,
         f"test -f {shlex.quote(remote)} && echo HIT || echo MISS"],
        capture_output=True, text=True, timeout=15)
    if "HIT" in (check.stdout or ""):
        return {"ok": True, "skipped": True, "remote": remote}
    for cmd in (["rsync", "-ah", "--progress", local_path,
                 f"{peer_host}:{remote}"],
                ["scp", local_path, f"{peer_host}:{remote}"]):
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if r.returncode == 0:
            return {"ok": True, "skipped": False, "remote": remote,
                    "via": cmd[0]}
    return {"ok": False, "error": "rsync/scp failed", "remote": remote}


def main(argv=None):
    p = argparse.ArgumentParser(prog="model_mgr",
                                description="weight inventory, VRAM packing, prune, sync")
    sub = p.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("ls", help="scan weight inventory")
    ls.add_argument("--json", action="store_true")
    pk = sub.add_parser("pack", help="VRAM pack plan for queued batches")
    pk.add_argument("--type", default=None, dest="file_type")
    pk.add_argument("--gpu", default="L4")
    pk.add_argument("--json", action="store_true")
    pr = sub.add_parser("prune", help="LRU prune preview (dry-run default)")
    pr.add_argument("--max-gb", type=float, default=50.0)
    pr.add_argument("--apply", action="store_true")
    pr.add_argument("--json", action="store_true")
    sy = sub.add_parser("sync", help="sync a weight to a peer host")
    sy.add_argument("path")
    sy.add_argument("peer_host")
    a = p.parse_args(argv)
    if a.cmd == "ls":
        rows = scan_weights()
        if a.json:
            print(json.dumps(rows, indent=2))
        else:
            for w in rows:
                tag = f"LOCKED({w['locked_by']})" if w["locked_by"] else "FREE"
                print(f"{w['name']:<30} {w['format']:<12} "
                      f"{w['size_gb']:>7.2f}G [{tag}] {w['path']}")
    elif a.cmd == "pack":
        try:
            from compute.queue_ctl import build_batch_plan
        except ImportError:
            from queue_ctl import build_batch_plan  # noqa
        plan = plan_vram_pack(build_batch_plan(file_type=a.file_type),
                              gpu=a.gpu)
        if a.json:
            print(json.dumps(plan, indent=2))
        else:
            print(f"{a.gpu} ({plan['vram_gb']:.0f}GB): "
                  f"{plan['total_items']} items, "
                  f"{plan['model_loads']} model load(s)")
            for g in plan["groups"]:
                flag = "OOM-RISK" if g["oom_risk"] else "fits"
                print(f"  {g['model']:<24} x{g['count']:<4} "
                      f"~{g['est_vram_gb']:.0f}GB {flag}")
            for wmsg in plan["warnings"]:
                print(f"  ! {wmsg}")
    elif a.cmd == "prune":
        res = prune_candidates(max_total_gb=a.max_gb, apply=a.apply)
        if a.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"total {res['total_gb']:.1f}G / cap {res['max_total_gb']:.1f}G; "
                  f"{len(res['candidates'])} candidate(s), "
                  f"locked kept {res['locked_kept']}"
                  + (" [APPLIED]" if res["applied"] else " [dry-run]"))
            for c in res["candidates"][:10]:
                print(f"  {c}")
    elif a.cmd == "sync":
        print(json.dumps(sync_weight(a.path, a.peer_host), indent=2))


if __name__ == "__main__":
    main(sys.argv[1:])
