#!/usr/bin/env python3
"""pixos colab agentic — full-circle agentic engine (stdlib only).

`colab.py` wires `create`, `inspect-url`, `schema`, `bundle` directly to the
exports here. Each public symbol accepts both the spec'd positional form and
the single-argparse-Namespace form used by the colab bridge.
"""
import argparse
import json
import os
import shutil
import sys
from datetime import datetime, timezone

EXIT_OK = 0
EXIT_BAD_INPUT = 2
EXIT_POLICY_BLOCKED = 3
EXIT_RESOURCE_LIMIT = 4
EXIT_GATE_PAUSED = 5
EXIT_UNREACHABLE = 6
EXIT_TIMEOUT = 7


def emit_event(event_type, payload=None, ndjson=False):
    """Print a compact JSON line with UTC ts when ndjson=True."""
    if not ndjson:
        return None
    row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "event": event_type}
    if payload:
        row.update(payload)
    print(json.dumps(row), flush=True)
    return row


def _mod(mod_name, colab_mod=None):
    # NOTE: colab_mod is the `colab.colab` command module (CU tables, resolve
    # helpers), NOT a package handle — always import the real submodule so
    # launch.classify_url / red.* / registry.* resolve to their own modules.
    try:
        return __import__(f"colab.{mod_name}", fromlist=["x"])
    except ImportError:
        return __import__(f"cli.src.colab.{mod_name}", fromlist=["x"])


def _resolve_colab(colab_mod=None):
    if colab_mod is not None:
        return colab_mod
    try:
        import colab.colab as c
        return c
    except ImportError:
        from cli.src.colab import colab as c2
        return c2


def inspect_url_deep(raw_url, colab_mod=None):
    """Deep-inspect a URL with 0 CU. Accepts raw string or argparse Namespace."""
    if hasattr(raw_url, "url"):
        ns = raw_url
        raw = ns.url
        colab_mod = colab_mod or getattr(ns, "colab_mod", None)
    else:
        raw = raw_url
        ns = None
    c = _resolve_colab(colab_mod)
    launch = _mod("launch", colab_mod)
    red = _mod("red", colab_mod)
    registry = _mod("registry", colab_mod)
    kind, ref = launch.classify_url(raw)
    out = {"url": raw, "kind": kind, "ref": ref, "recommended_gpu": "L4",
           "est_cu_hr": c.CU_PER_HR.get("L4", 2.0), "nsfw": False,
           "poi": False, "requires_fictional_attestation": False,
           "resources": [], "meta": {}}
    if kind == "hf_space":
        try:
            meta = launch.fetch_hf_space_meta(ref, c)
        except Exception:
            meta = {}
        out["meta"] = meta
        out["nsfw"] = bool(meta.get("nsfw"))
        gpu = meta.get("recommended_gpu") or "L4"
        out["recommended_gpu"] = gpu
        out["est_cu_hr"] = c.CU_PER_HR.get(gpu, 2.0)
        out["resources"] = meta.get("models") or []
    elif kind == "civitai_image":
        try:
            recipe = red.fetch_civitai_image_recipe(ref)
        except Exception:
            recipe = {}
        out["meta"] = recipe
        res = recipe.get("resources") or []
        out["resources"] = res
        out["nsfw"] = bool(recipe.get("nsfw") or any(r.get("nsfw") for r in res))
        out["poi"] = bool(recipe.get("poi") or any(r.get("poi") for r in res))
    elif kind == "civitai":
        mid, vid = red.parse_civitai_ref(raw)
        try:
            meta = red.fetch_civitai_meta(mid, vid) if mid else {}
        except Exception:
            meta = {}
        out["meta"] = meta
        out["ref"] = mid or ref
        out["nsfw"] = bool(meta.get("nsfw"))
        out["poi"] = bool(meta.get("poi"))
        if meta.get("filename"):
            out["resources"] = [meta]
    else:
        try:
            entry = registry.import_hf_model(c, raw)
        except Exception:
            entry = {}
        out["meta"] = entry if isinstance(entry, dict) else {}
    if out["nsfw"] or out["poi"]:
        out["requires_fictional_attestation"] = True
    if ns is not None and getattr(ns, "json", False):
        print(json.dumps(out, indent=2))
    return out


def _parse_set_list(set_list):
    out = {}
    for item in (set_list or []):
        k, _, v = str(item).partition("=")
        if not k.strip():
            continue
        out[k.strip()] = v.strip()
    return out


def synthesize_flow(inspected, instruction, engine="godot",
                    asset_type="prop-3d", backend="colab", gate=True,
                    poly_budget=None, negative=None, push_peer=None,
                    set_overrides=None):
    """Build a full-circle multi-stage flow.json dict."""
    name = "asset-flow"
    seed_wf = "flux_dev.json" if asset_type in ("concept-2d", "texture") else "chroma_uncensored.json"
    stages = [
        {"id": "concept", "runner": "comfy", "workflow": seed_wf,
         "negative": negative, "set": set_overrides or None,
         "gate": "approve" if gate else None},
    ]
    if asset_type in ("prop-3d", "character"):
        stages.append({"id": "mesh_3d", "runner": "comfy",
                       "workflow": "hunyuan_3d.json",
                       "set": set_overrides or None})
        args = {}
        if poly_budget:
            args["max-tris"] = poly_budget
        stages.append({"id": "prep_engine", "runner": "blender",
                       "script": "prep_godot_glb.py", "args": args})
    elif asset_type == "cutscene":
        stages.append({"id": "video", "runner": "comfy",
                       "workflow": "wan_video.json"})
        stages.append({"id": "audio_mix", "runner": "ffmpeg",
                       "args": ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]})
    stages.append({"id": "stage_media", "runner": "media",
                   "bucket": "approved",
                   "push_peer": push_peer or None})
    dest = {"godot": "~/godot/assets", "unity": "~/unity/assets",
            "unreal": "~/unreal/assets",
            "go-narrative": "~/go-narrative/assets",
            "raw": "~/assets"}.get(engine, "~/assets")
    stages.append({"id": "export", "runner": "export", "dest": dest})
    return {"name": name, "engine": engine, "asset_type": asset_type,
            "backend": backend, "instruction": instruction,
            "source": inspected, "stages": stages}


def _cu_estimate(inspected, colab_mod):
    return float(inspected.get("est_cu_hr") or 0)


def cmd_create(args, colab_mod=None):
    """Create an asset from a URL via the agentic pipeline."""
    c = _resolve_colab(colab_mod)
    url = getattr(args, "url", None)
    if not url:
        sys.exit(EXIT_BAD_INPUT)
    instruction = getattr(args, "instruction", None)
    if getattr(args, "instruction_file", None):
        with open(args.instruction_file) as f:
            instruction = (instruction + "\n" if instruction else "") + f.read()
    style = getattr(args, "style", None)
    if style:
        instruction = ((instruction + "\n" if instruction else "") +
                       f"style: {style}")
    if getattr(args, "seamless", False):
        instruction = ((instruction + "\n" if instruction else "") +
                       "seamless tiling")
    inspected = inspect_url_deep(url, c)
    if inspected.get("poi"):
        print("BLOCKED: poi=true (real-person likeness).", file=sys.stderr)
        sys.exit(EXIT_POLICY_BLOCKED)
    if inspected.get("nsfw") and not getattr(args, "fictional_only", False):
        print("error: NSFW source requires --fictional-only attestation.",
              file=sys.stderr)
        sys.exit(EXIT_POLICY_BLOCKED)
    max_cu = getattr(args, "max_cu", None)
    est = _cu_estimate(inspected, c)
    if max_cu is not None and est > float(max_cu):
        print(f"error: est {est} CU/hr exceeds --max-cu {max_cu}.",
              file=sys.stderr)
        sys.exit(EXIT_RESOURCE_LIMIT)
    set_list = getattr(args, "set_", None)
    if set_list is None:
        set_list = getattr(args, "set", None)
    set_overrides = _parse_set_list(set_list)
    if getattr(args, "plan", False):
        blueprint = synthesize_flow(
            inspected, instruction,
            engine=getattr(args, "engine", "godot") or "godot",
            asset_type=getattr(args, "asset_type", "prop-3d") or "prop-3d",
            backend=getattr(args, "backend", "colab") or "colab",
            gate=True, poly_budget=getattr(args, "poly_budget", None),
            negative=getattr(args, "negative", None),
            push_peer=getattr(args, "push_peer", None) or None,
            set_overrides=set_overrides or None)
        if getattr(args, "json", False):
            print(json.dumps(blueprint, indent=2))
        else:
            print(f"plan: {blueprint['name']} ({blueprint['engine']}/"
                  f"{blueprint['asset_type']}) "
                  f"{len(blueprint['stages'])} stages, 0 CU spent")
            for st in blueprint["stages"]:
                print(f"  - {st['id']} [{st['runner']}]")
        return blueprint
    flow_doc = synthesize_flow(
        inspected, instruction,
        engine=getattr(args, "engine", "godot") or "godot",
        asset_type=getattr(args, "asset_type", "prop-3d") or "prop-3d",
        backend=getattr(args, "backend", "colab") or "colab",
        gate=True, poly_budget=getattr(args, "poly_budget", None),
        negative=getattr(args, "negative", None),
        push_peer=getattr(args, "push_peer", None) or None,
        set_overrides=set_overrides or None)
    flows_dir = os.path.join(c.PIX_COLAB_DIR, "flows")
    os.makedirs(flows_dir, exist_ok=True)
    flow_path = os.path.join(flows_dir, f"{flow_doc['name']}.json")
    with open(flow_path, "w") as f:
        json.dump(flow_doc, f, indent=2)
    flow_mod = _mod("flow", colab_mod)
    job = flow_mod.enqueue_job(
        flow_path, instruction or url,
        name=getattr(args, "name", None),
        seed=getattr(args, "seed", 42) or 42,
        backend=getattr(args, "backend", "colab") or "colab")
    # --no-drive recorded on the job: stages must prefer VM-local /tmp/pixos_out
    # and backhaul over SSH instead of assuming Drive is mounted.
    if getattr(args, "no_drive", False) or getattr(args, "ndjson", False):
        try:
            job["no_drive"] = True
            flow_mod.save_job(job)
        except Exception:
            pass
    if getattr(args, "json", False) or getattr(args, "ndjson", False):
        emit_event("job.enqueued",
                   {"job_id": job["job_id"], "flow": flow_path},
                   ndjson=getattr(args, "ndjson", False))
    if not getattr(args, "enqueue_only", False):
        try:
            from colab.colab_tui import tui_ctl_send
        except ImportError:
            try:
                from cli.src.colab.colab_tui import tui_ctl_send
            except ImportError:
                tui_ctl_send = None
        if tui_ctl_send is not None:
            try:
                tui_ctl_send({"cmd": "job", "job_id": job["job_id"]})
            except Exception:
                pass
        try:
            flow_mod.run_job(
                job["job_id"],
                port=getattr(args, "port", 8188) or 8188,
                fictional_only=getattr(args, "fictional_only", False),
                on_gate=getattr(args, "on_gate", "exit") or "exit",
                ndjson=getattr(args, "ndjson", False))
        finally:
            if getattr(args, "auto_down", False):
                try:
                    c.cmd_down(type("N", (), {"name": job["job_id"],
                                              "account": None, "all": False,
                                              "idle": None})())
                except Exception:
                    pass
        job = flow_mod.load_job(job["job_id"])
        waiting = [s for s in job.get("stages", [])
                   if s.get("status") == "waiting_approval"]
        if waiting:
            sys.exit(EXIT_GATE_PAUSED)
    return job


def export_tool_schema(colab_mod=None, fmt="json"):
    """Introspect colab.build_parser subcommands into a tool schema."""
    if hasattr(colab_mod, "colab_cmd") or hasattr(colab_mod, "format"):
        ns = colab_mod
        fmt = getattr(ns, "format", fmt or "json")
        colab_mod = getattr(ns, "colab_mod", None)
    c = _resolve_colab(colab_mod)
    parser = c.build_parser()
    tools = []
    groups = getattr(getattr(parser, "_subparsers", None), "_group_actions",
                     None)
    if not isinstance(groups, (list, tuple)):
        groups = []
    for action in groups:
        for name, sub in (getattr(action, "choices", None) or {}).items():
            props, required = {}, []
            for a in getattr(sub, "_actions", None) or []:
                if not getattr(a, "option_strings", None) or \
                        getattr(a, "dest", None) in ("help", "func"):
                    continue
                key = a.dest
                props[key] = {"type": "string",
                              "description": a.help or ""}
                if a.required:
                    required.append(key)
            tools.append({"name": name,
                          "description": sub.description or "",
                          "parameters": {"type": "object",
                                        "properties": props,
                                        "required": required}})
    if fmt == "openai":
        schema = [{"type": "function",
                   "function": {"name": t["name"],
                                "description": t["description"],
                                "parameters": t["parameters"]}}
                  for t in tools]
    else:
        schema = {"tools": tools}
    if isinstance(colab_mod, argparse.Namespace) or (
            hasattr(colab_mod, "format") if colab_mod is not None else False):
        pass
    return schema


def bundle_job(job_id, out_dir=None):
    """Copy job manifest, artifacts + sidecars; write executable replay.sh."""
    if hasattr(job_id, "job_id"):
        ns = job_id
        out_dir = out_dir or getattr(ns, "out", None)
        job_id = ns.job_id
    if not out_dir:
        sys.exit(EXIT_BAD_INPUT)
    flow_mod = _mod("flow")
    job = flow_mod.load_job(job_id)
    os.makedirs(out_dir, exist_ok=True)
    shutil.copy2(flow_mod._manifest_path(job_id),
                 os.path.join(out_dir, "manifest.json"))
    lines = ["#!/bin/bash", "set -e",
             f"# replay bundle for job {job_id}",
             "cd \"$(dirname \"$0\")\""]
    for st in job.get("stages", []):
        art = st.get("artifact")
        if not art or not os.path.exists(art):
            continue
        if os.path.isdir(art):
            dest = os.path.join(out_dir, st["id"] + ".d")
            shutil.copytree(art, dest, dirs_exist_ok=True)
            lines.append(f"# stage {st['id']}: directory {st['id']}.d")
            continue
        dest = os.path.join(out_dir, os.path.basename(art))
        shutil.copy2(art, dest)
        for side in (art + ".meta.json", art + ".provenance.json"):
            if os.path.exists(side):
                shutil.copy2(side, os.path.join(
                    out_dir, os.path.basename(side)))
        lines.append(f"# stage {st['id']}: {os.path.basename(art)} "
                     f"sha256={st.get('sha256', '')}")
    lines.append("echo replay: artifacts restored from bundle")
    rp = os.path.join(out_dir, "replay.sh")
    with open(rp, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(rp, 0o755)
    return {"job_id": job_id, "out_dir": out_dir,
            "stages": len(job.get("stages", []))}
