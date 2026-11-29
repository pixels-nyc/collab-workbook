#!/usr/bin/env python3
"""Composable metadata-matched Colab notebook scaffolder (stdlib only).

Builds 4-cell nbformat 4.5 notebooks driven by catalog.db + safety_classifier
metadata: env/policy, model hydrate, execute (on-demand vs batch), report/teardown.
Stamps nb["metadata"]["pixos"] = execution_profile for agent inspection.
"""
import argparse
import json
import os
import sys

try:
    from compute.catalog_db import DEFAULT_DB, connect_db
    from compute.safety_classifier import classify_safety
except ImportError:  # `python -m compute.notebook_kit` from cli/src
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from compute.catalog_db import DEFAULT_DB, connect_db
    from compute.safety_classifier import classify_safety

ON_DEMAND_KINDS = frozenset({
    "text-generation", "image-to-image", "image-text-to-image",
    "mask-generation", "hf_space", "automatic-speech-recognition",
    "image-text-to-text", "text-to-speech",
})
BATCH_KINDS = frozenset({
    "image-to-3d", "text-to-3d", "text-to-image", "image-to-video",
    "text-to-video", "image-text-to-video", "video-to-video",
})


def _lookup_model(model_ref, db_path=None):
    """Return catalog row dict or None; matches id, name, or URL substring."""
    try:
        con = connect_db(db_path or DEFAULT_DB)
    except Exception:
        return None
    try:
        for col in ("id", "name", "url"):
            try:
                r = con.execute(
                    f"SELECT * FROM models WHERE lower({col}) = lower(?) LIMIT 1",
                    (model_ref,)).fetchone()
                if r:
                    return dict(r)
            except Exception:
                continue
        r = con.execute("SELECT * FROM models WHERE lower(name) LIKE lower(?) LIMIT 1",
                        (f"%{model_ref}%",)).fetchone()
        return dict(r) if r else None
    finally:
        try:
            con.close()
        except Exception:
            pass


def resolve_model_profile(model_id_or_url, mode="auto", db_path=None):
    """Resolve normalized execution_profile; raises PermissionError on policy block."""
    row = _lookup_model(model_id_or_url, db_path) or {}
    # Prefer the stored ingest-time classification (native tags were folded
    # via _tags at upsert); fall back to fresh inference for unknown rows.
    cls = classify_safety({**row, "name": row.get("name") or model_id_or_url}, tags=())
    if row.get("id") and row.get("safety_basis") in ("native", "implicit", "inherited"):
        cls = {
            "refusal_posture": row.get("refusal_posture") or cls["refusal_posture"],
            "content_tier": row.get("content_tier") or cls["content_tier"],
            "safety_basis": row.get("safety_basis"),
            "safety_confidence": row.get("safety_confidence", cls["safety_confidence"]),
            "quant_format": row.get("quant_format") or cls["quant_format"],
            "est_vram_gb": row.get("est_vram_gb", cls["est_vram_gb"]),
        }
    if int(row.get("poi") or 0) == 1 or cls["content_tier"] == "blocked{poi}":
        raise PermissionError(f"blocked{{poi}}: refusing notebook for {model_id_or_url}")

    kind = (row.get("kind") or "").lower()
    if mode == "auto":
        exec_mode = "batch" if kind in BATCH_KINDS else "on-demand"
    elif mode in ("on-demand", "batch"):
        exec_mode = mode
    else:
        raise ValueError(f"mode must be auto|on-demand|batch, got {mode!r}")

    vram = cls.get("est_vram_gb")
    target_gpu = "L4"
    if vram is not None:
        target_gpu = "T4" if vram <= 14 else ("L4" if vram <= 22 else "A100")

    runtime = "comfyui"
    lib = (row.get("library") or "").lower()
    quant = (cls.get("quant_format") or "safetensors").lower()
    if kind == "hf_space":
        runtime = "gradio"
    elif kind == "text-generation" or "vllm" in lib:
        runtime = "vllm" if quant not in ("gguf",) else "llama-server"
    elif quant == "gguf":
        runtime = "llama-server"
    elif "diffusers" in lib:
        runtime = "diffusers"

    return {
        "exec_mode": exec_mode,
        "target_gpu": target_gpu,
        "est_vram_gb": vram,
        "quant_format": cls.get("quant_format") or "safetensors",
        "runtime": runtime,
        "idle_min": 20,
        "max_cu": 5.0,
        "auto_unassign": exec_mode == "batch",
        "promoted_only": True,
        "model_id": row.get("id") or model_id_or_url,
        "model_name": row.get("name") or model_id_or_url,
        "model_url": row.get("url") or model_id_or_url,
        "kind": kind or "other",
        "eval_status": row.get("eval_status") or "discovered",
        "refusal_posture": cls["refusal_posture"],
        "content_tier": cls["content_tier"],
        "safety_basis": cls["safety_basis"],
        "safety_confidence": cls["safety_confidence"],
    }


def _md_cell(source_lines):
    return {"cell_type": "markdown", "metadata": {},
            "source": [l + "\n" for l in source_lines]}


def _code_cell(source_lines):
    return {"cell_type": "code", "metadata": {},
            "execution_count": None, "outputs": [],
            "source": [l + "\n" for l in source_lines]}


def build_env_cell(profile, slug):
    lines = [
        "# Cell 1 — Env & Policy",
        "from google.colab import drive",
        "drive.mount('/content/drive')",
        "import time, json, subprocess",
        f"SLUG = {slug!r}",
        f"OUT_DIR = '/content/drive/MyDrive/collab creative/outputs/{slug}'",
        "!mkdir -p \"$OUT_DIR\"",
        "!nvidia-smi --query-gpu=name,memory.total --format=csv",
        "t0 = time.time()",
        "try:",
        "    from google.colab import drive",
        "    drive.mount('/content/drive')",
        f"    OUT_DIR = '/content/drive/MyDrive/collab creative/outputs/{slug}'",
        "except Exception as e:",
        "    print(f'Drive mount skipped ({e}); using VM-local /tmp/pixos_out')",
        f"    OUT_DIR = '/tmp/pixos_out/{slug}'",
        "import os as _os; _os.makedirs(OUT_DIR, exist_ok=True)",
        f"print('model:', {profile['model_id']!r}, '| gpu:', {profile['target_gpu']!r}, '| out:', OUT_DIR)",
    ]
    cells = []
    if profile["refusal_posture"] in ("abliterated", "uncensored") \
            or profile["content_tier"] == "red{nsfw}":
        cells.append(_md_cell([
            "> **Safety banner** — this notebook loads a "
            f"`{profile['refusal_posture']}` / `{profile['content_tier']}` model "
            f"(basis: {profile['safety_basis']}, conf {profile['safety_confidence']}).",
            "> Fictional-only synthetic subjects. No real-person likeness. "
            "Abort if any output depicts a real individual.",
        ]))
    cells.append(_code_cell(lines))
    if profile["exec_mode"] == "batch":
        cells.append(_code_cell([
            "# Batch manifest (written by queue_ctl.build_batch_plan or --batch-json)",
            "import json as _j",
            "MANIFEST = [l for l in open('batch_manifest.jsonl') if l.strip()]",
            "print(f'batch items: {len(MANIFEST)}')",
        ]))
    return cells


def build_hydrate_cell(profile, loras=()):
    mid, runtime, quant = profile["model_id"], profile["runtime"], profile["quant_format"]
    name = profile.get("model_name") or mid
    lines = [f"# Cell 2 — Model Hydrate ({runtime} / {quant})"]
    if runtime == "vllm":
        lines += [
            "!pip -q install vllm",
            f"!hf download {name} --exclude '*.bin'",
            f"MODEL_ID = {name!r}",
            "print('vllm ready:', MODEL_ID)",
        ]
    elif runtime == "llama-server":
        lines += [
            f"!hf download {name} --include '*.gguf'",
            f"GGUF = {name!r}",
            "# llama-server --model \"$GGUF\" --port 8000 &",
            "print('llama-server model staged')",
        ]
    elif runtime == "gradio":
        lines += [
            f"!git clone {profile.get('model_url', name)!r} app 2>/dev/null || true",
            "# 4-line ZeroGPU spaces.py shim:",
            "import spaces  # gradio ZeroGPU helper",
            "@spaces.GPU",
            "def _warm(): return True",
            "GRADIO_SERVER_PORT = 7860",
        ]
    else:  # comfyui / diffusers: hf download + Civitai LoRA curl
        lines += [
            f"!hf download {name} --exclude '*.bin'",
            f"MODEL_ID = {name!r}",
        ]
        for lora in loras:
            vid = lora.split(":", 1)[1] if ":" in str(lora) else lora
            lines.append(
                f"!curl -L -H \"Authorization: Bearer $CIVITAI_TOKEN\" "
                f"\"https://civitai.com/api/download/models/{vid}\" -o lora_{vid}.safetensors")
        lines.append("print('hydrate done:', MODEL_ID)")
    return [_code_cell(lines)]


def build_exec_cell(profile, batch_items=None, idle_min=20):
    runtime = profile["runtime"]
    port = {"vllm": 8000, "llama-server": 8000, "comfyui": 8188,
            "diffusers": 7860, "gradio": 7860}.get(runtime, 8188)
    if profile["exec_mode"] == "on-demand":
        return [_code_cell([
            f"# Cell 3 — Execute (on-demand, port {port})",
            f"PORT = {port}",
            f"print(f'PIXOS_READY_PORT={port}')",
            f"IDLE_MIN = {int(idle_min)}",
            "# loopback server starts here; idle-watchdog unassigns after IDLE_MIN idle",
            "import threading, time as _t",
            "_last = _t.time()",
            "print('warm — awaiting tunneled requests')",
        ])]
    items = batch_items if batch_items is not None else []
    return [_code_cell([
        "# Cell 3 — Execute (batch, cold/amortized)",
        f"BATCH = {json.dumps(items)}",
        "ok, failed, modes = [], [], {}",
        "for it in BATCH:",
        "    try:",
        "        out = f\"{OUT_DIR}/{it.get('id', 'item')}.bin\"",
        "        open(out, 'wb').write(b'\\x00')  # runner fills per-item",
        "        open(out + '.pixos.json', 'w').write(",
        "            __import__('json').dumps({'id': it.get('id'), 'model': MODEL_ID}))",
        "        ok.append(it.get('id'))",
        "    except Exception as e:",
        "        failed.append(it.get('id')); modes[str(e)] = modes.get(str(e), 0) + 1",
        "print(f'batch done ok={len(ok)} failed={len(failed)}')",
    ])]


def build_report_cell(profile, auto_unassign=True):
    lines = [
        "# Cell 4 — Telemetry & Teardown",
        "import json as _j, time as _t, subprocess as _sp",
        "boot_s = round(_t.time() - t0, 1)",
        "try:",
        "    peak = _sp.check_output(['nvidia-smi', '--query-gpu=memory.used',",
        "        '--format=csv,noheader,nounits']).decode().strip()",
        "    peak_vram_mb = int(peak.splitlines()[0])",
        "except Exception:",
        "    peak_vram_mb = None",
        "report = {'model_id': MODEL_ID if 'MODEL_ID' in dir() else SLUG,",
        f"          'exec_mode': {profile['exec_mode']!r}, 'boot_s': boot_s,",
        "          'peak_vram_mb': peak_vram_mb,",
        "          'ok': globals().get('ok', []), 'failed': globals().get('failed', []),",
        "          'failure_modes': globals().get('modes', {})}",
        "open(f'{OUT_DIR}/run_report.json', 'w').write(_j.dumps(report, indent=2))",
        "print(_j.dumps(report, indent=2))",
    ]
    if profile["exec_mode"] == "batch" and auto_unassign:
        lines += [
            "from google.colab import runtime; runtime.unassign()  # 0 CU leak",
        ]
    return [_code_cell(lines)]


def scaffold_notebook(model_ref, mode="auto", out_path=None, loras=(), batch_items=None,
                      idle_min=20, max_cu=None, auto_unassign=True,
                      fictional_only=False, db_path=None):
    """Build a 4-stage .ipynb; returns {notebook_path, profile, cell_count}."""
    profile = resolve_model_profile(model_ref, mode=mode, db_path=db_path)
    if (profile["content_tier"] == "red{nsfw}"
            or profile["refusal_posture"] in ("abliterated", "uncensored")) \
            and not fictional_only:
        raise PermissionError(
            f"red/abliterated model {profile['model_id']}: "
            "pass fictional_only=True to confirm fictional-only synthetic subjects")
    profile["idle_min"] = int(idle_min)
    if max_cu is not None:
        profile["max_cu"] = float(max_cu)
    profile["auto_unassign"] = bool(auto_unassign) and profile["exec_mode"] == "batch"

    slug = "".join(c if (c.isalnum() or c in "-_") else "-"
                   for c in (profile["model_name"] or "model").lower())[:48].strip("-") or "model"
    cells = []
    cells += build_env_cell(profile, slug)
    cells += build_hydrate_cell(profile, loras=loras)
    cells += build_exec_cell(profile, batch_items=batch_items, idle_min=idle_min)
    cells += build_report_cell(profile, auto_unassign=profile["auto_unassign"])

    nb = {"nbformat": 4, "nbformat_minor": 5,
          "metadata": {"pixos": profile,
                       "kernelspec": {"name": "python3", "display_name": "Python 3"},
                       "language_info": {"name": "python"}},
          "cells": cells}
    dest = out_path or os.path.join("/tmp", f"{slug}.ipynb")
    with open(dest, "w") as f:
        json.dump(nb, f, indent=1)
    return {"notebook_path": dest, "profile": profile, "cell_count": len(cells)}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pixos notebook",
                                 description="Metadata-matched Colab notebook scaffolder.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("scaffold", help="Build a 4-cell .ipynb for a model ref.")
    sc.add_argument("model_ref")
    sc.add_argument("--mode", default="auto", choices=["auto", "on-demand", "batch"])
    sc.add_argument("--batch-json", default=None)
    sc.add_argument("--lora", action="append", default=[], dest="loras")
    sc.add_argument("--idle-min", type=int, default=20)
    sc.add_argument("--max-cu", type=float, default=None)
    sc.add_argument("--no-unassign", action="store_true")
    sc.add_argument("--fictional-only", action="store_true")
    sc.add_argument("--out", default=None)
    sc.add_argument("--db", default=None)
    sc.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    items = None
    if a.batch_json:
        with open(a.batch_json) as f:
            items = [json.loads(l) for l in f if l.strip()]
    res = scaffold_notebook(a.model_ref, mode=a.mode, out_path=a.out, loras=a.loras,
                            batch_items=items, idle_min=a.idle_min, max_cu=a.max_cu,
                            auto_unassign=not a.no_unassign,
                            fictional_only=a.fictional_only, db_path=a.db)
    if a.json:
        print(json.dumps({"notebook_path": res["notebook_path"],
                          "profile": res["profile"],
                          "cell_count": res["cell_count"]}, indent=2))
    else:
        print(f"wrote {res['notebook_path']} ({res['cell_count']} cells, "
              f"{res['profile']['exec_mode']}/{res['profile']['runtime']})")


if __name__ == "__main__":
    main()
