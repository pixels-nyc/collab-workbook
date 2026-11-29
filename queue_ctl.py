#!/usr/bin/env python3
"""queue_ctl.py — Cold file-type batch queues + warm on-demand service leases.

Stdlib-only. State root: $REAL_HOME/.config/pix/colab/
(overrideable via PIX_COLAB_DIR env var for tests).

Batch queues (queues.jsonl): 0 CU while queued; flush pays one cold-boot
per (file_type, model) bucket and drains sequentially.
Warm leases (services.json): pin interactive/long-running sessions so
batch flush / reaper skips them; fast-lane lookup by mode.
"""
import argparse
import glob as _glob
import json
import os
import sys
import time

FILE_TYPE_EXTS = {
    "raster_layered": {".psd", ".psb", ".pcraft", ".ora", ".kra", ".xcf"},
    "raster_flat": {".png", ".jpg", ".jpeg", ".webp", ".exr", ".tif", ".tiff"},
    "mesh_3d": {".glb", ".gltf", ".obj", ".blend", ".fbx", ".usd", ".usda"},
    "video_clip": {".mp4", ".webm", ".mov"},
    "audio_clip": {".wav", ".ogg", ".flac"},
}

SERVICE_MODES = ("inpaint", "llm", "space", "rig", "comfy")

TERMINAL_STATUSES = ("done", "cancelled", "error")


def _state_dir():
    override = os.environ.get("PIX_COLAB_DIR")
    if override:
        return override
    real_home = os.environ.get("REAL_HOME") or os.path.expanduser("~")
    return os.path.join(real_home, ".config", "pix", "colab")


def _queues_path():
    return os.path.join(_state_dir(), "queues.jsonl")


def _services_path():
    return os.path.join(_state_dir(), "services.json")


def classify_file(path):
    """Return the file-type bucket for a path, or 'unknown'."""
    ext = os.path.splitext(path or "")[1].lower()
    for ftype, exts in FILE_TYPE_EXTS.items():
        if ext in exts:
            return ftype
    return "unknown"


def _read_items():
    items = []
    p = _queues_path()
    if not os.path.isfile(p):
        return items
    with open(p) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except Exception:
                continue
    return items


def _write_items(items):
    os.makedirs(_state_dir(), exist_ok=True)
    tmp = _queues_path() + ".tmp"
    with open(tmp, "w") as f:
        for it in items:
            f.write(json.dumps(it) + "\n")
    os.replace(tmp, _queues_path())


def enqueue_item(path, op, model="", prompt="", priority=50, meta=None):
    """Append a durable 0-CU queue item; return it."""
    items = _read_items()
    item_id = f"q{int(time.time() * 1000) % 100000000:08d}-{len(items) + 1}"
    item = {"id": item_id, "path": path,
            "file_type": classify_file(path), "op": op,
            "model": model or "", "prompt": prompt or "",
            "priority": int(priority), "status": "queued",
            "created_at": time.time(), "meta": meta or {}}
    items.append(item)
    _write_items(items)
    return item


def list_queue(file_type=None, status=None):
    """Matching items sorted by (priority, created_at)."""
    out = [i for i in _read_items()
           if (file_type is None or i.get("file_type") == file_type)
           and (status is None or i.get("status") == status)]
    out.sort(key=lambda i: (i.get("priority", 50), i.get("created_at", 0)))
    return out


def queue_summary():
    """Per-file_type counts + grouped-by-model batch count."""
    per_type, by_model = {}, {}
    for it in _read_items():
        ft = it.get("file_type", "unknown")
        st = it.get("status", "queued")
        per_type.setdefault(ft, {"queued": 0, "running": 0,
                                 "done": 0, "error": 0})
        if st in per_type[ft]:
            per_type[ft][st] += 1
        elif st not in TERMINAL_STATUSES:
            per_type[ft]["queued"] += 1
        if st == "queued":
            key = f"{ft} :: {it.get('model') or 'default'}"
            by_model[key] = by_model.get(key, 0) + 1
    return {"per_type": per_type, "by_model": by_model,
            "batch_count": len(by_model)}


def build_batch_plan(file_type=None):
    """Group queued items by (file_type, model): one cold-boot per group."""
    groups = {}
    for it in list_queue(file_type=file_type, status="queued"):
        key = (it.get("file_type", "unknown"), it.get("model") or "default")
        groups.setdefault(key, []).append(it["id"])
    return {"file_type": file_type, "cost_cu": 0,
            "groups": [{"file_type": k[0], "model": k[1], "item_ids": v,
                        "count": len(v)} for k, v in sorted(groups.items())]}


def cancel_item(item_id):
    """Mark item cancelled; return True if found."""
    items = _read_items()
    found = False
    for it in items:
        if it.get("id") == item_id:
            it["status"] = "cancelled"
            found = True
    if found:
        _write_items(items)
    return found


def update_item_status(item_id, status, artifact="", error=""):
    """Atomic JSONL rewrite of one item's status; return True if found."""
    items = _read_items()
    found = False
    for it in items:
        if it.get("id") == item_id:
            it["status"] = status
            if artifact:
                it["artifact"] = artifact
            if error:
                it["error"] = error
            found = True
    if found:
        _write_items(items)
    return found


def _read_services():
    p = _services_path()
    if not os.path.isfile(p):
        return {}
    try:
        with open(p) as f:
            return json.load(f) or {}
    except Exception:
        return {}


def _write_services(data):
    os.makedirs(_state_dir(), exist_ok=True)
    tmp = _services_path() + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, _services_path())


def pin_service(session, mode, port=None, account=None, idle_min=20,
                max_cu=None):
    """Pin a warm on-demand service lease. Raises ValueError on bad mode."""
    if mode not in SERVICE_MODES:
        raise ValueError(f"mode must be one of {SERVICE_MODES}")
    data = _read_services()
    now = time.time()
    data[session] = {"session": session, "mode": mode, "port": port,
                     "account": account, "idle_min": idle_min,
                     "max_cu": max_cu, "pinned_at": now, "last_hit_at": now}
    _write_services(data)
    return data[session]


def unpin_service(session):
    """Remove a lease; return True if one existed."""
    data = _read_services()
    if session in data:
        del data[session]
        _write_services(data)
        return True
    return False


def touch_service(session):
    """Refresh last_hit_at (resets idle timer); return True if pinned."""
    data = _read_services()
    if session in data:
        data[session]["last_hit_at"] = time.time()
        _write_services(data)
        return True
    return False


def list_services():
    """All leases with computed idle_s + idle_expired."""
    now = time.time()
    out = []
    for _s, rec in _read_services().items():
        idle_s = now - rec.get("last_hit_at", rec.get("pinned_at", now))
        idle_min = rec.get("idle_min") if rec.get("idle_min") is not None else 20
        out.append({**rec, "idle_s": idle_s,
                    "idle_expired": idle_s > idle_min * 60})
    out.sort(key=lambda r: r.get("pinned_at", 0))
    return out


def is_protected(session):
    """True when pinned and not idle-expired (reaper/flush must skip)."""
    data = _read_services()
    rec = data.get(session)
    if not rec:
        return False
    idle_s = time.time() - rec.get("last_hit_at", rec.get("pinned_at", 0))
    _im = rec.get("idle_min")
    _im = _im if _im is not None else 20
    return idle_s <= _im * 60


def resolve_fast_lane(mode):
    """Warm endpoint for mode, or None when cold."""
    for rec in list_services():
        if rec.get("mode") == mode and not rec.get("idle_expired"):
            return rec
    return None


def flush_queue(file_type=None, gpu="L4", max_cu=None, auto_down=True,
                dry_run=False, executor=None, account=None):
    """Execute queued batches in VRAM-packed model order.

    dry_run=True returns the packed plan with 0 CU spent. Otherwise each
    item transitions queued -> running -> done|error; stops before the
    max_cu budget is exceeded; never tears down is_protected() warm
    services when auto_down is set.
    """
    try:
        from compute.model_mgr import plan_vram_pack
    except ImportError:
        try:
            from model_mgr import plan_vram_pack  # noqa
        except ImportError:
            plan_vram_pack = None
    plan = build_batch_plan(file_type=file_type)
    packed = (plan_vram_pack(plan, gpu=gpu) if plan_vram_pack
              else {"gpu": gpu, "groups": plan.get("groups", []),
                    "model_loads": len(plan.get("groups", [])),
                    "warnings": []})
    if dry_run:
        return {**packed, "cu_spent": 0.0, "dry_run": True}
    order = sorted(packed.get("groups", []),
                   key=lambda g: (-g.get("count", 0), g.get("model", "")))
    if not dry_run and executor is None:
        try:
            from compute.queue_executor import make_colab_executor
        except ImportError:
            try:
                from queue_executor import make_colab_executor  # noqa
            except ImportError:
                make_colab_executor = None
        if make_colab_executor is not None:
            executor = make_colab_executor(gpu=gpu, account=account)
    done, errors, spent = [], [], 0.0
    per_item_cu = 0.5
    try:
        for g in order:
            for item_id in g.get("item_ids", []):
                if max_cu is not None and spent + per_item_cu > max_cu:
                    return {"gpu": gpu, "done": done, "errors": errors,
                            "cu_spent": spent, "stopped": "max_cu",
                            "model_loads": len(order)}
                items = [i for i in _read_items()
                         if i.get("id") == item_id]
                if not items or items[0].get("status") != "queued":
                    continue
                item = items[0]
                update_item_status(item_id, "running")
                try:
                    if executor is not None:
                        executor(item)
                    update_item_status(item_id, "done")
                    done.append(item_id)
                except Exception as e:
                    update_item_status(item_id, "error", error=str(e))
                    errors.append(item_id)
                spent += per_item_cu
    finally:
        if (not dry_run and auto_down and executor is not None
                and hasattr(executor, "teardown")):
            try:
                executor.teardown()
            except Exception:
                pass
        try:
            from compute.events import notify_state_change
        except ImportError:
            notify_state_change = None
        if notify_state_change is not None:
            try:
                notify_state_change("queue_flush",
                                    {"done": done, "errors": errors})
            except Exception:
                pass
        try:
            from compute.capsule_state import clear_studio_island_if_drained
        except ImportError:
            clear_studio_island_if_drained = None
        if clear_studio_island_if_drained is not None:
            try:
                clear_studio_island_if_drained()
            except Exception:
                pass
    skipped = []
    if auto_down:
        for rec in list_services():
            if is_protected(rec.get("session")):
                skipped.append(rec.get("session"))
    return {"gpu": gpu, "done": done, "errors": errors, "cu_spent": spent,
            "stopped": None, "model_loads": len(order),
            "protected_skipped": skipped}


def reap_expired_services(dry_run=True):
    """Unpin idle-expired leases (dry_run=True default); keep active ones."""
    reaped, kept = [], []
    for rec in list_services():
        if rec.get("idle_expired"):
            if not dry_run:
                unpin_service(rec.get("session"))
            reaped.append(rec.get("session"))
        else:
            kept.append(rec.get("session"))
    return {"reaped": reaped, "kept_protected": kept, "dry_run": dry_run}


def main(argv=None):
    p = argparse.ArgumentParser(prog="queue_ctl",
                                description="Cold batch queues + warm service leases.")
    sub = p.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("queue", help="file-type batch queue ops")
    qsub = q.add_subparsers(dest="qcmd", required=True)
    qa = qsub.add_parser("add", help="enqueue file(s)/glob(s) at 0 CU")
    qa.add_argument("paths", nargs="+", help="file path(s) or glob(s)")
    qa.add_argument("--op", required=True, help="operation (e.g. decimate, grade)")
    qa.add_argument("--model", default="", help="model affinity")
    qa.add_argument("--prompt", default="", help="prompt")
    qa.add_argument("--priority", type=int, default=50, help="lower runs first")
    qa.add_argument("--json", action="store_true", help="JSON output")
    ql = qsub.add_parser("ls", help="list queue items")
    ql.add_argument("--type", default=None, dest="file_type")
    ql.add_argument("--status", default=None)
    ql.add_argument("--json", action="store_true", help="JSON output")
    qp = qsub.add_parser("plan", help="0-CU grouped-by-model batch plan")
    qp.add_argument("--type", default=None, dest="file_type")
    qp.add_argument("--json", action="store_true", help="JSON output")
    qc = qsub.add_parser("cancel", help="cancel a queued item")
    qc.add_argument("item_id", help="item id")
    qf = qsub.add_parser("flush", help="execute queued batches (VRAM-packed)")
    qf.add_argument("--type", default=None, dest="file_type")
    qf.add_argument("--gpu", default="L4")
    qf.add_argument("--max-cu", type=float, default=None)
    qf.add_argument("--dry-run", action="store_true")
    qf.add_argument("--json", action="store_true", help="JSON output")

    s = sub.add_parser("service", help="warm on-demand service leases")
    ssub = s.add_subparsers(dest="scmd", required=True)
    sp = ssub.add_parser("pin", help="pin a warm service")
    sp.add_argument("session", help="session name")
    sp.add_argument("--mode", required=True,
                    choices=list(SERVICE_MODES), help="service mode")
    sp.add_argument("--port", type=int, default=None)
    sp.add_argument("--idle-min", type=int, default=20)
    sp.add_argument("--max-cu", type=float, default=None)
    su = ssub.add_parser("unpin", help="remove a lease")
    su.add_argument("session", help="session name")
    sl = ssub.add_parser("ls", help="list leases")
    sl.add_argument("--json", action="store_true", help="JSON output")
    sf = ssub.add_parser("fast-lane", help="warm endpoint for mode or cold")
    sf.add_argument("mode", choices=list(SERVICE_MODES))
    sf.add_argument("--json", action="store_true", help="JSON output")
    sr = ssub.add_parser("reap", help="unpin idle-expired leases")
    sr.add_argument("--apply", action="store_true",
                    help="actually unpin (default dry-run)")
    sr.add_argument("--json", action="store_true", help="JSON output")

    a = p.parse_args(argv)
    if a.cmd == "queue" and a.qcmd == "add":
        added = []
        for pat in a.paths:
            matches = _glob.glob(pat) or [pat]
            for m in matches:
                added.append(enqueue_item(m, a.op, model=a.model,
                                         prompt=a.prompt,
                                         priority=a.priority))
        if a.json:
            print(json.dumps(added, indent=2))
        else:
            for it in added:
                print(f"{it['id']} [{it['file_type']}] {it['path']}")
    elif a.cmd == "queue" and a.qcmd == "ls":
        rows = list_queue(file_type=a.file_type, status=a.status)
        if a.json:
            print(json.dumps(rows, indent=2))
        else:
            for it in rows:
                print(f"{it['id']} [{it['file_type']}] "
                      f"{it['status']} pri={it['priority']} "
                      f"{it.get('model') or '-'} {it['path']}")
    elif a.cmd == "queue" and a.qcmd == "plan":
        plan = build_batch_plan(file_type=a.file_type)
        if a.json:
            print(json.dumps(plan, indent=2))
        else:
            print(f"0-CU plan: {len(plan['groups'])} boot group(s)")
            for g in plan["groups"]:
                print(f"  {g['file_type']} :: {g['model']}: "
                      f"{g['count']} item(s)")
    elif a.cmd == "queue" and a.qcmd == "cancel":
        print("cancelled" if cancel_item(a.item_id)
              else f"unknown item {a.item_id}")
    elif a.cmd == "queue" and a.qcmd == "flush":
        res = flush_queue(file_type=a.file_type, gpu=a.gpu,
                          max_cu=a.max_cu, dry_run=a.dry_run)
        if a.json:
            print(json.dumps(res, indent=2))
        else:
            tag = "[dry-run] " if res.get("dry_run") else ""
            print(f"{tag}flushed {len(res['done'])} item(s), "
                  f"{len(res['errors'])} error(s), "
                  f"{res['cu_spent']:.1f} CU on {res['gpu']}"
                  + (f" stopped={res['stopped']}" if res.get("stopped") else ""))
            for wmsg in res.get("warnings", []):
                print(f"  ! {wmsg}")
    elif a.cmd == "service" and a.scmd == "pin":
        rec = pin_service(a.session, a.mode, port=a.port,
                          idle_min=a.idle_min, max_cu=a.max_cu)
        print(json.dumps(rec, indent=2))
    elif a.cmd == "service" and a.scmd == "unpin":
        print("unpinned" if unpin_service(a.session)
              else f"not pinned: {a.session}")
    elif a.cmd == "service" and a.scmd == "ls":
        rows = list_services()
        if a.json:
            print(json.dumps(rows, indent=2))
        else:
            for r in rows:
                flag = "EXPIRED" if r["idle_expired"] else "warm"
                print(f"{r['session']} [{r['mode']}] :{r.get('port') or '-'} "
                      f"idle={r['idle_s']:.0f}s {flag}")
    elif a.cmd == "service" and a.scmd == "fast-lane":
        rec = resolve_fast_lane(a.mode)
        if a.json:
            print(json.dumps(rec or {"mode": a.mode, "warm": False},
                             indent=2))
        else:
            print(f"{rec['session']} :{rec.get('port') or '-'}" if rec
                  else f"{a.mode}: cold (no warm service)")
    elif a.cmd == "service" and a.scmd == "reap":
        res = reap_expired_services(dry_run=not a.apply)
        if a.json:
            print(json.dumps(res, indent=2))
        else:
            tag = "" if a.apply else "[dry-run] "
            print(f"{tag}reaped {len(res['reaped'])}: "
                  f"{', '.join(res['reaped']) or '-'}; "
                  f"kept protected {len(res['kept_protected'])}")


if __name__ == "__main__":
    main(sys.argv[1:])
