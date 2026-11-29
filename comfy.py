#!/usr/bin/env python3
"""pixos colab comfy — first-class ComfyUI game-asset control (stdlib only).

Uses stdlib urllib.request + json only. Talks to a ComfyUI server on the
Colab VM via SSH-forwarded localhost port (default 8188).
"""

import argparse
import hashlib
import io
import json
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

COMFY_PORT = 8188
COMFY_DIR = "/content/ComfyUI"
COMFY_LOG = "/tmp/comfyui.log"
HF_CACHE = "/tmp/hf_cache"
LORA_MANIFEST = os.path.expanduser("~/.config/pix/colab/loras_manifest.json")


def _get(url, timeout=10):
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def _post(url, payload, timeout=30):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


def comfy_status(port=COMFY_PORT):
    """Return dict with running flag + system_stats ({} when down)."""
    try:
        status, body = _get(f"http://127.0.0.1:{port}/system_stats", timeout=5)
        if status == 200:
            return {"running": True, "stats": json.loads(body.decode() or "{}")}
    except Exception:
        pass
    return {"running": False, "stats": {}}


def comfy_bootstrap_cmd(drive_dir, port=COMFY_PORT):
    """Return bash command string that installs + starts ComfyUI on the VM."""
    d = drive_dir.rstrip("/")
    return f"""set -e
[ -d {COMFY_DIR} ] || git clone https://github.com/comfyanonymous/ComfyUI.git {COMFY_DIR}
mkdir -p {HF_CACHE} "{d}/loras" "{d}/outputs" "{d}/workflows"
cat > {COMFY_DIR}/extra_model_paths.yaml <<'EOF'
comfyui:
  base_path: {HF_CACHE}
  checkpoints: checkpoints
  diffusion_models: diffusion_models
  text_encoders: text_encoders
  vae: vae
  loras: {d}/loras
EOF
ln -sfn "{d}/outputs" {COMFY_DIR}/output
ln -sfn "{d}/workflows" {COMFY_DIR}/workflows_custom
cd {COMFY_DIR} && nohup python3 main.py --listen 127.0.0.1 --port {port} > {COMFY_LOG} 2>&1 &
echo started; sleep 2; tail -5 {COMFY_LOG} || true"""


def _upload_image(port, image_path):
    import uuid
    boundary = uuid.uuid4().hex
    with open(image_path, "rb") as f:
        blob = f.read()
    name = os.path.basename(image_path)
    body = io.BytesIO()
    body.write(f"--{boundary}\r\n".encode())
    body.write(f'Content-Disposition: form-data; name="image"; filename="{name}"\r\n'.encode())
    body.write(b"Content-Type: application/octet-stream\r\n\r\n")
    body.write(blob)
    body.write(f"\r\n--{boundary}--\r\n".encode())
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/upload/image", data=body.getvalue(),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        resp = json.loads(r.read().decode() or "{}")
    return resp.get("name", name)


def _parse_lora(spec):
    name, _, strength = (spec or "").partition(":")
    try:
        s = float(strength) if strength else 0.8
    except ValueError:
        s = 0.8
    return name.strip(), s


def _stack_loras(wf, loras):
    """Patch LoraLoader nodes (or insert before first KSampler) for --lora specs."""
    specs = [s for s in (loras or []) if s]
    if not specs:
        return
    loaders = [nid for nid, n in wf.items() if n.get("class_type") == "LoraLoader"]
    for i, spec in enumerate(specs):
        lora_name, strength = _parse_lora(spec)
        if i < len(loaders):
            inp = wf[loaders[i]].setdefault("inputs", {})
            inp["lora_name"] = lora_name
            inp["strength_model"] = strength
            inp["strength_clip"] = strength
        else:
            ksampler = next((nid for nid, n in wf.items()
                             if n.get("class_type") == "KSampler"), None)
            if ksampler is None:
                continue
            new_id = str(max([int(x) for x in wf if x.isdigit()] + [0]) + 1 + i)
            seed_in = dict(wf[ksampler].get("inputs", {}))
            wf[new_id] = {"class_type": "LoraLoader",
                          "inputs": {"lora_name": lora_name,
                                     "strength_model": strength,
                                     "strength_clip": strength,
                                     "model": seed_in.get("model"),
                                     "clip": seed_in.get("clip")}}
            wf[ksampler]["inputs"]["model"] = [new_id, 0]
            wf[ksampler]["inputs"]["clip"] = [new_id, 0]


def apply_loras(graph, loras):
    """Alias: stack LoRA specs onto graph (see _stack_loras)."""
    return _stack_loras(graph, loras)


def _sha256_file(path, chunk=65536):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def apply_node_overrides(graph, overrides):
    """Patch nodes by ClassName.field or node-id.field (e.g. KSampler.cfg=6.5)."""
    if not overrides:
        return
    if isinstance(overrides, dict):
        items = list(overrides.items())
    else:
        items = []
        for o in overrides:
            k, _, v = str(o).partition("=")
            items.append((k.strip(), v.strip()))
    for key, val in items:
        if "." not in key:
            continue
        target, field = key.split(".", 1)
        try:
            num = float(val)
            value = int(num) if num.is_integer() else num
        except (ValueError, TypeError):
            value = val
        for nid, node in (graph or {}).items():
            if node.get("class_type") == target or str(nid) == target:
                node.setdefault("inputs", {})[field] = value


def apply_checkpoint(graph, ckpt_name):
    """Patch CheckpointLoaderSimple.ckpt_name + UNETLoader.unet_name in place."""
    if not ckpt_name:
        return
    for node in (graph or {}).values():
        cls = node.get("class_type", "")
        inp = node.setdefault("inputs", {})
        if cls == "CheckpointLoaderSimple" and "ckpt_name" in inp:
            inp["ckpt_name"] = ckpt_name
        elif cls == "UNETLoader" and "unet_name" in inp:
            inp["unet_name"] = ckpt_name


def detect_graph_safety_markers(workflow_path, graph, loras):
    """Collect basename + node ckpt/unet/lora names + loras list, run registry.detect_markers."""
    from colab.registry import detect_markers
    hay = [os.path.basename(workflow_path or "")]
    for node in (graph or {}).values():
        inp = node.get("inputs", {}) or {}
        for key in ("ckpt_name", "unet_name", "lora_name"):
            v = inp.get(key)
            if v:
                hay.append(str(v))
    hay.extend([str(s) for s in (loras or []) if s])
    return detect_markers(" ".join(h for h in hay if h))


def enforce_comfy_red_gate(workflow_path, graph, loras, fictional_only,
                           force_red):
    """Return (markers, is_red); enforce fictional policy on red graphs."""
    from colab.red import enforce_fictional_policy
    markers = detect_graph_safety_markers(workflow_path, graph, loras)
    is_red = bool(force_red) or bool(set(markers) & {"red{nsfw}", "abliterated"})
    if is_red:
        enforce_fictional_policy({"name": os.path.basename(workflow_path or ""),
                                  "poi": False, "nsfw": True}, fictional_only)
    return markers, is_red


def comfy_interrupt(port=COMFY_PORT):
    """POST /interrupt to free the GPU."""
    try:
        status, _ = _post(f"http://127.0.0.1:{port}/interrupt", {})
        return status == 200
    except Exception:
        return False


def comfy_lora_manifest(name, source_url, license):
    """Append/update an entry in ~/.config/pix/colab/loras_manifest.json."""
    manifest = {}
    try:
        if os.path.exists(LORA_MANIFEST):
            with open(LORA_MANIFEST) as f:
                manifest = json.load(f) or {}
    except Exception:
        manifest = {}
    manifest[name] = {"source_url": source_url, "license": license}
    os.makedirs(os.path.dirname(LORA_MANIFEST), exist_ok=True)
    with open(LORA_MANIFEST, "w") as f:
        json.dump(manifest, f, indent=2)
    return manifest[name]


def _patch_controlnet(wf, image_name, strength=0.75):
    for node in wf.values():
        if node.get("class_type") in ("ControlNetApply", "ControlNetApplyAdvanced"):
            inp = node.setdefault("inputs", {})
            inp["strength"] = strength
            img_ref = inp.get("image")
            if isinstance(img_ref, list) and len(img_ref) == 2:
                tgt = wf.get(img_ref[0])
                if tgt is not None and tgt.get("class_type") == "LoadImage":
                    tgt.setdefault("inputs", {})["image"] = image_name


def comfy_lora_ls(port=COMFY_PORT):
    """List LoRAs available on the ComfyUI server."""
    status, raw = _get(f"http://127.0.0.1:{port}/object_info/LoraLoader", timeout=10)
    if status != 200:
        return []
    try:
        info = json.loads(raw.decode())
        node = info.get("LoraLoader", info)
        inp = node.get("input", {}).get("required", {})
        lora_in = inp.get("lora_name", [[], {}])
        return list(lora_in[0]) if isinstance(lora_in, list) and lora_in else []
    except Exception:
        return []


def comfy_run(workflow_path, out_dir=".", prompt=None, seed=None,
              steps=None, image=None, port=COMFY_PORT, timeout=600, loras=None,
              batch=1, seeds=None, controlnet=None, cn_strength=0.75,
              preview=False, negative=None, checkpoint=None,
              fictional_only=False, force_red=False, node_overrides=None):
    """Queue an API-format workflow, poll history, download outputs."""
    if seeds:
        seed_list = [int(s) for s in seeds] if isinstance(seeds, (list, tuple)) else [int(seeds)]
    elif seed is not None:
        seed_list = [seed]
    elif (batch or 1) > 1:
        seed_list = [random.randint(0, 2 ** 32 - 1) for _ in range(batch)]
    else:
        seed_list = [None]
    multi = len(seed_list) > 1
    all_outputs = []
    first_wf_name = os.path.basename(workflow_path)
    with open(workflow_path) as f:
        _gate_wf = json.load(f)
    apply_checkpoint(_gate_wf, checkpoint)
    apply_node_overrides(_gate_wf, node_overrides)
    _gate_markers, _gate_red = enforce_comfy_red_gate(
        workflow_path, _gate_wf, loras,
        fictional_only, force_red)
    for s in seed_list:
        with open(workflow_path) as f:
            wf = json.load(f)
        apply_checkpoint(wf, checkpoint)
        apply_node_overrides(wf, node_overrides)
        _stack_loras(wf, loras)
        cn_name = None
        if controlnet:
            cn_name = _upload_image(port, controlnet)
        for node in wf.values():
            cls = node.get("class_type", "")
            inp = node.setdefault("inputs", {})
            if cls == "KSampler":
                if s is not None and "seed" in inp:
                    inp["seed"] = s
                if steps is not None and "steps" in inp:
                    inp["steps"] = steps
            if cls == "LoadImage" and image and "image" in inp:
                # ControlNet image patched separately; only patch non-CN loaders here
                inp["image"] = _upload_image(port, image)
        # positive/negative: first CLIPTextEncode gets prompt, others negative
        encs = [n for n in wf.values() if n.get("class_type") == "CLIPTextEncode"]
        if prompt and encs:
            encs[0]["inputs"]["text"] = prompt
        if negative and len(encs) > 1:
            encs[1]["inputs"]["text"] = negative
        elif negative and encs:
            pass
        if cn_name:
            _patch_controlnet(wf, cn_name, cn_strength)
            # if controlnet given but no CN nodes, point first LoadImage at it
            if not any(n.get("class_type") in ("ControlNetApply", "ControlNetApplyAdvanced") for n in wf.values()):
                for n in wf.values():
                    if n.get("class_type") == "LoadImage" and not image:
                        n["inputs"]["image"] = cn_name
                        break
        _, raw = _post(f"http://127.0.0.1:{port}/prompt", {"prompt": wf})
        pid = json.loads(raw.decode())["prompt_id"]
        deadline = time.time() + timeout
        outputs = []
        start = time.time()
        try:
            while time.time() < deadline:
                try:
                    status, hraw = _get(f"http://127.0.0.1:{port}/history/{pid}", timeout=10)
                    hist = json.loads(hraw.decode() or "{}")
                    if pid in hist:
                        for node_out in hist[pid].get("outputs", {}).values():
                            for kind in ("images", "gifs"):
                                for item in node_out.get(kind, []):
                                    fn, sub, typ = item["filename"], item.get("subfolder", ""), item.get("type", "output")
                                    q = f"filename={fn}&subfolder={sub}&type={typ}"
                                    _, data = _get(f"http://127.0.0.1:{port}/view?{q}", timeout=60)
                                    os.makedirs(out_dir, exist_ok=True)
                                    if multi:
                                        fn = f"seed{s}_{fn}"
                                    dest = os.path.join(out_dir, fn)
                                    with open(dest, "wb") as f:
                                        f.write(data)
                                    meta = {"workflow": first_wf_name, "prompt": prompt,
                                            "negative": negative, "seed": s,
                                            "loras": loras or [],
                                            "controlnet": bool(controlnet),
                                            "checkpoint": checkpoint,
                                            "safety_markers": _gate_markers,
                                            "fictional_only_attested": bool(fictional_only),
                                            "output_sha256": _sha256_file(dest)}
                                    with open(dest + ".meta.json", "w") as f:
                                        json.dump(meta, f, indent=2)
                                    outputs.append(dest)
                        break
                except Exception:
                    pass
                print(f"\r[{int(time.time() - start)}s] waiting for {pid}...", end="", flush=True)
                time.sleep(2)
            else:
                raise TimeoutError(f"ComfyUI prompt {pid} not done after {timeout}s")
        except KeyboardInterrupt:
            comfy_interrupt(port)
            print("\ninterrupted — GPU freed via POST /interrupt")
            raise SystemExit(130)
        print()
        all_outputs.extend(outputs)
    if preview and all_outputs:
        opener = shutil.which("smart-open") or shutil.which("imv") or shutil.which("xdg-open")
        if opener:
            try:
                subprocess.Popen([opener, all_outputs[0]],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except Exception:
                pass
    return {"prompt_id": pid, "outputs": all_outputs}


def comfy_replay(civitai_image_url, out_dir=".", workflow=None,
                 port=COMFY_PORT, fictional_only=False, preview=False):
    """Replay a Civitai image recipe: enforce policy per resource, queue run."""
    from colab.red import (enforce_fictional_policy, fetch_civitai_image_recipe,
                           parse_civitai_image_id)
    image_id = parse_civitai_image_id(civitai_image_url)
    if not image_id:
        sys.exit(f"error: invalid Civitai image URL: {civitai_image_url!r}")
    recipe = fetch_civitai_image_recipe(image_id)
    resources = recipe.get("resources", []) or []
    if not resources and not fictional_only:
        sys.exit("error: pass --fictional-only to attest all usage is strictly imaginary/fictional.")
    for res in resources:
        enforce_fictional_policy(res, fictional_only=fictional_only)
    ckpt = None
    lora_specs = []
    for res in recipe.get("resources", []) or []:
        fn = res.get("filename", "")
        rtype = str(res.get("type", "")).lower()
        if rtype == "lora":
            lora_specs.append(f"{fn}:{res.get('weight', 0.8)}")
        elif ckpt is None and fn:
            ckpt = fn
    wf = workflow or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "comfy_workflows", "chroma_uncensored.json")
    return comfy_run(wf, out_dir,
                     prompt=recipe.get("prompt"), seed=recipe.get("seed"),
                     steps=recipe.get("steps"), port=port, loras=lora_specs,
                     preview=preview, negative=recipe.get("negative"),
                     checkpoint=ckpt, fictional_only=fictional_only,
                     force_red=True)


WAYPIPE_LAUNCHER = os.environ.get(
    "PIXOS_WAYPIPE_LAUNCH",
    os.path.expanduser("~/pixos/runtime/waypipe/waypipe-launch.sh"))

VIEWER_MAP = {
    (".png", ".jpg", ".jpeg", ".webp"): ["imv"],
    (".mp4", ".webm"): ["mpv", "--loop=inf"],
    (".glb", ".obj"): ["f3d"],
}


def _pick_viewer(path):
    ext = os.path.splitext(str(path))[1].lower()
    for exts, base in VIEWER_MAP.items():
        if ext in exts:
            exe = base[0]
            if shutil.which(exe):
                return list(base) + [str(path)]
            break
    else:
        exe = None
    if ext in (".glb", ".obj"):
        if shutil.which("blender"):
            return ["blender", str(path)]
    opener = shutil.which("smart-open") or shutil.which("xdg-open")
    if opener:
        return [opener, str(path)]
    raise FileNotFoundError(f"no viewer available for {path}")


def comfy_inspect(path, waypipe_host=None, inline=False):
    if inline:
        ext = os.path.splitext(str(path))[1].lower()
        if ext in (".png", ".jpg", ".jpeg", ".webp"):
            try:
                from magic.pixel_preview import render_preview
            except ImportError:
                try:
                    from colab.magic.pixel_preview import render_preview
                except ImportError:
                    render_preview = None
            if render_preview is not None:
                render_preview(str(path), 80, 24)
                return ["pixel_preview", str(path)]
    if waypipe_host:
        if os.path.isfile(WAYPIPE_LAUNCHER) and os.access(WAYPIPE_LAUNCHER, os.X_OK):
            cmd = [WAYPIPE_LAUNCHER, waypipe_host] + _pick_viewer(path)
        elif shutil.which("waypipe"):
            cmd = ["waypipe", "ssh", waypipe_host] + _pick_viewer(path)
        else:
            raise FileNotFoundError(
                f"no waypipe launcher ({WAYPIPE_LAUNCHER}) and no waypipe on PATH")
    else:
        cmd = _pick_viewer(path)
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return cmd


def _history_snapshot(port):
    try:
        status, raw = _get(f"http://127.0.0.1:{port}/history", timeout=10)
        if status != 200:
            return {}
        return json.loads(raw.decode() or "{}")
    except Exception:
        return {}


def comfy_watch(out_dir="assets", port=COMFY_PORT, preview=False,
                waypipe_host=None, poll_s=2.0, once=False):
    os.makedirs(out_dir, exist_ok=True)
    seen = set(_history_snapshot(port).keys())
    print(f"watching port {port} -> {out_dir} (known: {len(seen)})")
    try:
        while True:
            hist = _history_snapshot(port)
            for pid, entry in hist.items():
                if pid in seen:
                    continue
                seen.add(pid)
                prompt = (entry.get("prompt") or entry.get("meta") or {})
                for node_out in (entry.get("outputs") or {}).values():
                    for kind in ("images", "gifs", "videos", "meshes", "3d",
                                 "models"):
                        for item in node_out.get(kind, []) or []:
                            fn = item.get("filename", "out.bin")
                            sub = item.get("subfolder", "")
                            typ = item.get("type", "output")
                            q = urllib.parse.urlencode(
                                {"filename": fn, "subfolder": sub, "type": typ})
                            try:
                                _, data = _get(
                                    f"http://127.0.0.1:{port}/view?{q}",
                                    timeout=60)
                            except Exception as e:
                                print(f"skip {fn}: {e}")
                                continue
                            dest = os.path.join(out_dir, f"{pid[:8]}_{fn}")
                            with open(dest, "wb") as f:
                                f.write(data)
                            with open(dest + ".meta.json", "w") as f:
                                json.dump({"prompt_id": pid, "prompt": prompt,
                                           "filename": fn}, f, indent=2)
                            print(f"Synced {dest}")
                            if preview:
                                try:
                                    comfy_inspect(dest, waypipe_host)
                                except Exception as e:
                                    print(f"preview failed: {e}")
            if once:
                return sorted(seen)
            time.sleep(poll_s)
    except KeyboardInterrupt:
        print("\nwatch stopped")
        return sorted(seen)


def comfy_open(port=COMFY_PORT, account="default"):
    """Verify /system_stats then open UI in chrome-box profile colab_<account>."""
    st = comfy_status(port)
    if not st["running"]:
        return {"opened": False, "reason": f"ComfyUI not up on port {port}"}
    url = f"http://localhost:{port}"
    prof = f"colab_{account}"
    try:
        subprocess.run(["chrome-box", "--profile", prof, url], check=False,
                       timeout=30)
    except Exception as e:
        return {"opened": False, "reason": str(e)}
    return {"opened": True, "url": url, "profile": prof}


def build_parser():
    p = argparse.ArgumentParser(prog="comfy",
                                description="ComfyUI game-asset control")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status", help="check ComfyUI server")
    s.add_argument("--port", type=int, default=COMFY_PORT)
    b = sub.add_parser("bootstrap", help="print VM bootstrap script")
    b.add_argument("drive_dir")
    r = sub.add_parser("run", help="run a workflow JSON")
    r.add_argument("workflow")
    r.add_argument("--out-dir", default=".")
    r.add_argument("--prompt")
    r.add_argument("--seed", type=int)
    r.add_argument("--steps", type=int)
    r.add_argument("--image")
    r.add_argument("--port", type=int, default=COMFY_PORT)
    r.add_argument("--lora", action="append", default=None,
                   help="repeatable LoRA spec name[:strength] (default strength 0.8)")
    r.add_argument("--batch", type=int, default=1)
    r.add_argument("--seeds", default=None, help="comma-separated seeds")
    r.add_argument("--controlnet", default=None)
    r.add_argument("--cn-strength", type=float, default=0.75)
    r.add_argument("--preview", action="store_true")
    r.add_argument("--negative", default=None)
    r.add_argument("--checkpoint", default=None)
    r.add_argument("--set", action="append", default=None, dest="set_overrides",
                   help="repeatable node override ClassOrId.field=value")
    r.add_argument("--fictional-only", action="store_true")
    r.add_argument("--red", action="store_true",
                   help="force red gate (dest force_red)")
    ll = sub.add_parser("lora", help="LoRA management")
    ll_sub = ll.add_subparsers(dest="lora_cmd", required=True)
    ll_ls = ll_sub.add_parser("ls", help="list LoRAs available on the server")
    ll_ls.add_argument("--port", type=int, default=COMFY_PORT)
    ll_m = ll_sub.add_parser("manifest", help="record a LoRA in the local manifest")
    ll_m.add_argument("name")
    ll_m.add_argument("source_url")
    ll_m.add_argument("license")
    o = sub.add_parser("open", help="open ComfyUI in chrome-box")
    o.add_argument("--port", type=int, default=COMFY_PORT)
    o.add_argument("--account", default="default")
    o.add_argument("--via", default=None,
                   help="SSH host: forward port via ssh -f -N -L first")
    i = sub.add_parser("inspect", help="open asset in native viewer")
    i.add_argument("path")
    i.add_argument("--waypipe-host", default=None)
    i.add_argument("--inline", action="store_true")
    w = sub.add_parser("watch", help="poll /history and sync new outputs")
    w.add_argument("--out", default="./assets", dest="out_dir")
    w.add_argument("--port", type=int, default=COMFY_PORT)
    w.add_argument("--preview", action="store_true")
    w.add_argument("--waypipe-host", default=None)
    w.add_argument("--poll", type=float, default=2.0, dest="poll_s")
    w.add_argument("--once", action="store_true",
                   help="single poll pass then exit")
    rp = sub.add_parser("replay", help="replay a Civitai image recipe")
    rp.add_argument("image_url")
    rp.add_argument("--out", default=".", dest="out_dir")
    rp.add_argument("--workflow", default=None)
    rp.add_argument("--port", type=int, default=COMFY_PORT)
    rp.add_argument("--fictional-only", action="store_true")
    rp.add_argument("--preview", action="store_true")
    return p


def main(argv=None):
    p = build_parser()
    a = p.parse_args(argv)
    if a.cmd == "status":
        print(json.dumps(comfy_status(a.port), indent=2))
    elif a.cmd == "bootstrap":
        print(comfy_bootstrap_cmd(a.drive_dir))
    elif a.cmd == "run":
        seeds = [int(x) for x in a.seeds.split(",")] if a.seeds else None
        print(json.dumps(comfy_run(a.workflow, a.out_dir, a.prompt, a.seed,
                                   a.steps, a.image, a.port,
                                   loras=a.lora, batch=a.batch, seeds=seeds,
                                   controlnet=a.controlnet,
                                   cn_strength=a.cn_strength,
                                   preview=a.preview,
                                   negative=a.negative,
                                   checkpoint=a.checkpoint,
                                   fictional_only=a.fictional_only,
                                   force_red=a.red,
                                   node_overrides=a.set_overrides), indent=2))
    elif a.cmd == "replay":
        print(json.dumps(comfy_replay(a.image_url, a.out_dir, a.workflow,
                                      a.port, a.fictional_only,
                                      a.preview), indent=2))
    elif a.cmd == "lora" and a.lora_cmd == "ls":
        print(json.dumps({"loras": comfy_lora_ls(a.port)}, indent=2))
    elif a.cmd == "lora" and a.lora_cmd == "manifest":
        print(json.dumps(comfy_lora_manifest(a.name, a.source_url, a.license), indent=2))
    elif a.cmd == "open":
        if getattr(a, "via", None):
            # Port hop only (no GUI on the far end): plain ssh -L is the
            # right tool. Use `pixos waypipe open <host> <app>` when you
            # want the remote app's windows streamed locally instead.
            subprocess.run(["ssh", "-f", "-N", "-L",
                            f"{a.port}:localhost:{a.port}", a.via],
                           check=False)
        print(json.dumps(comfy_open(a.port, a.account), indent=2))
    elif a.cmd == "inspect":
        print(json.dumps({"cmd": comfy_inspect(a.path, a.waypipe_host, a.inline)}))
    elif a.cmd == "watch":
        comfy_watch(a.out_dir, a.port, a.preview, a.waypipe_host,
                    a.poll_s, once=a.once)


if __name__ == "__main__":
    main()
