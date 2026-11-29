#!/usr/bin/env python3
"""Paste any HF model, HF Space, or Civitai URL -> live Colab runtime / notebook."""
import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request


def classify_url(url):
    s = (url or "").strip()
    m_img = re.match(r"https?://(?:www\.)?civitai\.(?:com|red)/images/(\d+)", s)
    if m_img:
        return ("civitai_image", m_img.group(1))
    if "civitai.com/" in s or "civitai.red/" in s or s.startswith("civitai:"):
        return ("civitai", s)
    m = re.match(r"https?://(?:www\.)?huggingface\.co/spaces/([^/]+/[^/?#\s]+)", s)
    if m:
        return ("hf_space", m.group(1))
    return ("hf_model", s)


SPACE_GPU_MAP = (
    (("a100", "h100", "h200"), "A100"),
    (("a10g", "l4", "zero"),   "L4"),
    (("t4",),                  "T4"),
)

ZEROGPU_SHIM = (
    "def GPU(*args, **kwargs):\n"
    "    if len(args) == 1 and callable(args[0]) and not kwargs:\n"
    "        return args[0]\n"
    "    return lambda fn: fn\n"
)


def fetch_hf_space_meta(space_id, colab_mod):
    req = urllib.request.Request(
        f"https://huggingface.co/api/spaces/{space_id}",
        headers={"User-Agent": "pixos-colab/1.0"},
    )
    tok = colab_mod._hf_token()
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode())
    card = d.get("cardData") or {}
    hw = ((d.get("runtime") or {}).get("hardware") or {}).get("requested") or ""
    rec_gpu = next((g for keys, g in SPACE_GPU_MAP if any(k in hw.lower() for k in keys)), "L4")
    tags = d.get("tags") or []
    return {
        "id": space_id,
        "sdk": d.get("sdk") or card.get("sdk") or "gradio",
        "sdk_version": card.get("sdk_version") or "",
        "app_file": card.get("app_file") or "app.py",
        "models": d.get("models") or [],
        "nsfw": "not-for-all-audiences" in tags,
        "recommended_gpu": rec_gpu,
    }


def make_ipynb(title, cells):
    """Build a valid nbformat 4.5 .ipynb dict from code strings or (cell_type, src) tuples."""
    nb_cells = []
    for item in cells:
        ctype, src = item if isinstance(item, tuple) else ("code", item)
        cell = {"cell_type": ctype, "metadata": {}, "source": [ln + "\n" for ln in src.splitlines()]}
        if ctype == "code":
            cell["execution_count"] = None
            cell["outputs"] = []
        nb_cells.append(cell)
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "colab": {"name": title, "provenance": []},
            "kernelspec": {"name": "python3", "display_name": "Python 3"},
            "accelerator": "GPU",
        },
        "cells": nb_cells,
    }


def build_agent_notebook(kind, ref, meta, raw_url, slug):
    """Generate a real 4-cell agent-ready notebook: metadata, setup, hydrate, run."""
    markers = meta.get("markers") or (["red{nsfw}"] if meta.get("nsfw") else ["standard"])
    policy = (
        "\n> **POLICY:** Strictly imaginary/fictional subjects and safety testing only. "
        "No real-person likenesses or deepfakes (Colab ToS)."
        if (meta.get("nsfw") or set(markers) & {"red{nsfw}", "abliterated"}) else ""
    )
    md_header = (
        f"# PixOS Colab Draft: `{slug}`\n\n"
        f"- **Source:** {raw_url}\n"
        f"- **Kind:** `{kind}` (`{ref}`)\n"
        f"- **Pipeline / Runtime:** `{meta.get('pipeline', meta.get('sdk', 'comfyui'))}`\n"
        f"- **License:** `{meta.get('license', 'check')}` | **Markers:** `{', '.join(markers)}`\n"
        f"- **Target GPU:** `{meta.get('recommended_gpu', 'L4')}`\n"
        f"- **Agent Run:** `colab exec -s <session> -f {slug}.ipynb`"
        f"{policy}"
    )
    setup_cell = (
        "import os\n"
        f"SLUG = '{slug}'\n"
        "try:\n"
        "    from google.colab import drive\n"
        "    drive.mount('/content/drive', force_remount=False)\n"
        f"    OUT_DIR = '/content/drive/MyDrive/collab creative/outputs/{slug}'\n"
        "except Exception as e:\n"
        "    print(f'Drive mount skipped ({e}); using VM-local /tmp/pixos_out')\n"
        f"    OUT_DIR = '/tmp/pixos_out/{slug}'\n"
        "os.makedirs(OUT_DIR, exist_ok=True)\n"
        "os.environ['HF_HOME'] = '/tmp/hf_cache'\n"
        "!nvidia-smi --query-gpu=name,memory.total --format=csv,noheader"
    )
    if kind == "hf_space":
        sdk_ver = meta.get("sdk_version") or ""
        gradio_pkg = f"gradio=={sdk_ver}" if sdk_ver else "gradio"
        app_file = meta.get("app_file") or "app.py"
        hydrate_cell = (
            f"!rm -rf /content/space && git clone --depth 1 https://huggingface.co/spaces/{ref} /content/space\n"
            "with open('/content/space/spaces.py', 'w') as f:\n"
            "    f.write('def GPU(*a, **kw):\\n    return a[0] if len(a)==1 and callable(a[0]) and not kw else (lambda fn: fn)\\n')\n"
            f"!pip install -q {gradio_pkg}\n"
            "!test -f /content/space/requirements.txt && pip install -q -r /content/space/requirements.txt || true"
        )
        run_cell = (
            f"%cd /content/space\n"
            f"!GRADIO_SERVER_NAME=127.0.0.1 GRADIO_SERVER_PORT=7860 python3 {app_file}"
        )
    elif kind == "hf_model" and meta.get("pipeline") == "text-generation":
        hydrate_cell = "!pip install -q vllm"
        run_cell = (
            f"!nohup vllm serve '{ref}' --port 8000 --enforce-eager "
            "--enable-auto-tool-choice --tool-call-parser qwen3_coder > /tmp/vllm.log 2>&1 &\n"
            "!sleep 5 && tail -n 20 /tmp/vllm.log"
        )
    elif kind == "hf_model":
        hydrate_cell = (
            "!pip install -q -U diffusers transformers accelerate safetensors\n"
            f"!hf download '{ref}' --include '*.safetensors' --local-dir /tmp/hf_cache/{ref.replace('/', '__')}"
        )
        run_cell = (
            "import torch, json\n"
            "from diffusers import AutoPipelineForText2Image\n"
            f"pipe = AutoPipelineForText2Image.from_pretrained('{ref}', torch_dtype=torch.bfloat16).to('cuda')\n"
            "prompt = 'stylized low-poly game environment concept art, crisp lighting'\n"
            "img = pipe(prompt, num_inference_steps=8, generator=torch.Generator('cuda').manual_seed(42)).images[0]\n"
            "out_path = f'{OUT_DIR}/sample_seed42.png'\n"
            "img.save(out_path)\n"
            "print('Saved:', out_path)"
        )
    else:  # civitai / civitai_image
        resources = meta.get("resources") or [meta]
        lines = ["# Hydrate Civitai checkpoint(s) & LoRA(s) using Authorization: Bearer $CIVITAI_TOKEN"]
        for r in resources:
            if r.get("download_url") and r.get("filename"):
                dest = ("/content/drive/MyDrive/collab creative/comfy/loras/"
                        if (r.get("type") or "").upper() == "LORA" else "/tmp/hf_cache/") + r["filename"]
                lines.append(f"!curl -fsSL -H \"Authorization: Bearer $CIVITAI_TOKEN\" -o '{dest}' '{r['download_url']}'")
        hydrate_cell = "\n".join(lines)
        prompt = (meta.get("prompt") or "stylized fictional game character concept art")[:300]
        run_cell = (
            f"# Ready for ComfyUI on :8188 (or replay via `pixos colab comfy replay`)\n"
            f"PROMPT = {prompt!r}\n"
            f"SEED = {meta.get('seed') or 42}\n"
            "!ls -lh '/content/drive/MyDrive/collab creative/comfy/loras' /tmp/hf_cache"
        )
    return make_ipynb(f"{slug}.ipynb", [
        ("markdown", md_header),
        ("code", setup_cell),
        ("code", hydrate_cell),
        ("code", run_cell),
    ])


def draft_notebook(raw_url, colab_mod, out_dir=None, fictional_only=False):
    """0-CU offline draft: inspect URL, enforce safety/poi policy, write 4-cell .ipynb locally."""
    kind, ref = classify_url(raw_url)
    if kind == "civitai":
        from colab import red
        mid, vid = red.parse_civitai_ref(ref)
        meta = red.fetch_civitai_meta(mid, vid)
        red.enforce_fictional_policy(meta, fictional_only=fictional_only)
        slug = re.sub(r"[^a-zA-Z0-9_-]", "-", meta.get("name", f"civitai-{mid}").lower())[:32]
    elif kind == "civitai_image":
        from colab import red
        meta = red.fetch_civitai_image_recipe(ref)
        for r in meta.get("resources") or []:
            red.enforce_fictional_policy(r, fictional_only=fictional_only)
        meta["nsfw"] = True
        slug = f"civitai-img-{ref}"
    elif kind == "hf_space":
        meta = fetch_hf_space_meta(ref, colab_mod)
        if meta["nsfw"] or "not-for-all-audiences=true" in raw_url:
            from colab import red
            red.enforce_fictional_policy({"name": ref, "poi": False, "nsfw": True}, fictional_only=fictional_only)
        slug = re.sub(r"[^a-zA-Z0-9_-]", "-", ref.split("/")[-1].lower())[:28]
    else:
        from colab import registry
        meta = registry.import_hf_model(colab_mod, ref)
        slug = re.sub(r"[^a-zA-Z0-9_-]", "-", meta["repo"].split("/")[-1].lower())[:28]

    dest_dir = out_dir or os.path.join(colab_mod.PIX_COLAB_DIR, "drafts")
    os.makedirs(dest_dir, exist_ok=True)
    out_path = os.path.join(dest_dir, f"{slug}.ipynb")
    with open(out_path, "w") as f:
        json.dump(build_agent_notebook(kind, ref, meta, raw_url, slug), f, indent=2)
        f.write("\n")
    print(f"Drafted 0-CU agent-ready notebook: {out_path}")
    return {"kind": kind, "ref": ref, "slug": slug, "notebook_path": out_path}


def save_notebook_to_vm_drive(colab_mod, sess, slug, nb_dict, acct=None):
    """Write `<slug>.ipynb` into Drive `collab creative/notebooks/` via colab upload."""
    import tempfile
    remote_dir = f"{colab_mod.DRIVE_DIR}/notebooks"
    env = colab_mod._account_env(acct)
    colab_mod._run(
        colab_mod._colab_cmd(["ssh", "-s", sess, "--", "bash", "-lc", f"mkdir -p '{remote_dir}'"], acct),
        env=env, check=False,
    )
    with tempfile.NamedTemporaryFile("w", suffix=".ipynb", delete=False) as tf:
        json.dump(nb_dict, tf, indent=2)
        tmp_path = tf.name
    try:
        remote_path = f"{remote_dir}/{slug}.ipynb"
        colab_mod._run(colab_mod._colab_cmd(["upload", "-s", sess, tmp_path, remote_path], acct), env=env)
        print(f"Saved notebook: {remote_path}")
    finally:
        os.remove(tmp_path)


def launch_url(raw_url, colab_mod, gpu=None, notebook=False, fictional_only=False,
               open_browser=True, assume_yes=False, account=None, mount_drive=False):
    kind, ref = classify_url(raw_url)
    acct = account or colab_mod.read_active_profile()
    env = colab_mod._account_env(acct)

    if kind == "civitai":
        from colab import red
        mid, vid = red.parse_civitai_ref(ref)
        meta = red.fetch_civitai_meta(mid, vid)
        red.enforce_fictional_policy(meta, fictional_only=fictional_only)
        sess = "comfyui"
        colab_mod.cmd_serve(argparse.Namespace(
            target="comfyui", session=sess, gpu=(gpu or "L4"), port=8188,
            yes=assume_yes, account=acct))
        # NOTE: mount_drive threaded via cmd_serve --mount-drive when needed
        red.main(["pull", sess, ref, "--fictional-only"] + (["-a", acct] if acct else []))
        port = 8188
        slug = re.sub(r"[^a-zA-Z0-9_-]", "-", meta.get("name", f"civitai-{mid}").lower())[:32]
        nb_meta = dict(meta)

    elif kind == "civitai_image":
        from colab import red
        recipe = red.fetch_civitai_image_recipe(ref)
        if not recipe["resources"]:
            sys.exit(f"error: Civitai image {ref} has no public resource metadata.")
        for res in recipe["resources"]:
            red.enforce_fictional_policy(res, fictional_only=fictional_only)
        sess, port, slug = "comfyui", 8188, f"civitai-img-{ref}"
        colab_mod.cmd_serve(argparse.Namespace(
            target="comfyui", session=sess, gpu=(gpu or "L4"), port=port,
            yes=assume_yes, account=acct))
        lora_flags = []
        for res in recipe["resources"]:
            red.main(["pull", sess, f"https://civitai.com/models/{res['id']}?modelVersionId={res['version_id']}",
                      "--fictional-only"] + (["-a", acct] if acct else []))
            if res.get("type", "").upper() == "LORA":
                lora_flags.append(f"--lora '{res['filename']}:{res.get('weight', 0.8)}'")
        print("Hydrated full image recipe! Replay headlessly with:")
        print(f"  pixos colab comfy run cli/src/colab/comfy_workflows/sdxl_tileable_texture.json "
              f"--seed {recipe.get('seed') or 42} {' '.join(lora_flags)}")
        nb_meta = dict(recipe)

    elif kind == "hf_space":
        smeta = fetch_hf_space_meta(ref, colab_mod)
        if smeta["sdk"] == "docker":
            sys.exit("error: Docker Spaces cannot run directly on Colab managed runtimes.")
        if smeta["nsfw"] or "not-for-all-audiences=true" in raw_url:
            from colab import red
            red.enforce_fictional_policy({"name": ref, "poi": False, "nsfw": True},
                                          fictional_only=fictional_only)
        slug = re.sub(r"[^a-zA-Z0-9_-]", "-", ref.split("/")[-1].lower())[:20]
        sess = f"space-{slug}"[:20]
        use_gpu = (gpu or smeta["recommended_gpu"]).upper()
        colab_mod.burn_gate(use_gpu, assume_yes)
        colab_mod.cmd_up(argparse.Namespace(
            name=sess, gpu=use_gpu, high_mem=False, mount_drive=mount_drive,
            account=acct))
        port = 7860
        gradio_pin = f"gradio=={smeta['sdk_version']} " if (smeta["sdk"] == "gradio" and smeta["sdk_version"]) else ""
        app = smeta["app_file"].replace("'", "")
        shim = ZEROGPU_SHIM.replace("'", "\\'")
        steps = [
            "rm -rf /content/space",
            f"git clone --depth 1 https://huggingface.co/spaces/{ref} /content/space",
            "cd /content/space",
            f"printf '{shim}' > spaces.py",
        ]
        if gradio_pin:
            steps.append(f"pip install -q {gradio_pin.strip()}")
        steps.append("(test -f requirements.txt && pip install -q -r requirements.txt || true)")
        steps.append(
            f"{colab_mod._ssh_env_prefix()}GRADIO_SERVER_NAME=127.0.0.1 GRADIO_SERVER_PORT={port} "
            f"nohup python3 {app} > /tmp/space.log 2>&1 &")
        clone_cmd = " && ".join(steps)
        colab_mod._run(colab_mod._colab_cmd(["ssh", "-s", sess, "--", "bash", "-lc", clone_cmd], acct),
                       timeout=600, env=env)
        colab_mod.start_detached_tunnel(sess, port, port, account=acct)
        nb_meta = dict(smeta)

    else:  # hf_model
        from colab import registry
        entry = registry.import_hf_model(colab_mod, ref)
        slug = re.sub(r"[^a-zA-Z0-9_-]", "-", entry["repo"].split("/")[-1].lower())[:20]
        port = 8000 if entry["pipeline"] == "text-generation" else 8188
        sess = "comfyui" if port == 8188 else slug
        colab_mod.cmd_serve(argparse.Namespace(
            target=entry["repo"], session=sess, gpu=gpu, port=port,
            yes=assume_yes, account=acct))
        nb_meta = dict(entry)

    if notebook:
        save_notebook_to_vm_drive(colab_mod, sess, slug,
                                   build_agent_notebook(kind, ref, nb_meta, raw_url, slug),
                                   acct=acct)
        out = subprocess.run(colab_mod._colab_cmd(["url", "-s", sess], acct),
                             capture_output=True, text=True, env=env)
        m = re.search(r"https?://\S+", (out.stdout or "") + " " + (out.stderr or ""))
        if m and open_browser:
            colab_mod._chromebox(["open", f"colab_{acct or 'default'}", m.group(0)])

    if open_browser and port != 8000:
        colab_mod._chromebox(["open", f"colab_{acct or 'default'}", f"http://localhost:{port}"])
    print(f"Launched {kind} '{ref}' on '{sess}' -> http://localhost:{port}" + ("/v1" if port == 8000 else ""))
    return {"kind": kind, "ref": ref, "session": sess, "port": port}


VM_OUT_FALLBACK = "/tmp/pixos_out"


def pull_vm_outputs(sess, colab_mod, remote_dir, local_dir, account=None, patterns=("*.png", "*.jpg", "*.webp", "*.mp4")):
    """SCP generated outputs from the VM over the existing SSH tunnel.

    Used when Drive mount failed: VM wrote to /tmp/pixos_out/<slug> and we
    backhaul straight into ~/pixos/media/inbox/ with .pixos.json sidecars.
    Returns list of local paths. Never raises (logs + returns partial).
    """
    import glob as _glob
    os.makedirs(local_dir, exist_ok=True)
    pulled = []
    try:
        for pat in patterns:
            ls = colab_mod._run(
                colab_mod._colab_cmd(["ssh", "-s", sess, "--", "bash", "-lc",
                                      f"ls -1 {remote_dir}/{pat} 2>/dev/null"], account),
                capture=True, check=False)
            remote_files = [l.strip() for l in (ls.stdout or "").splitlines() if l.strip()]
            for rf in remote_files:
                base = os.path.basename(rf)
                local = os.path.join(local_dir, base)
                # Binary-safe: bypass text-mode _run, subprocess directly.
                import subprocess as _sp
                env = colab_mod._account_env(account)
                cmd = colab_mod._colab_cmd(["ssh", "-s", sess, "--", "cat", rf], account)
                try:
                    raw = _sp.run(cmd, capture_output=True, timeout=300, env=env)
                except Exception as e:
                    print(f"warn: pull failed for {rf}: {e}")
                    continue
                class _R: pass
                r = _R()
                r.returncode, r.stdout, r.stderr = raw.returncode, raw.stdout, raw.stderr
                if r.returncode != 0 or not r.stdout:
                    try:
                        txt = r.stderr.decode() if isinstance(r.stderr, bytes) else (r.stderr or "")
                    except Exception:
                        txt = ""
                    print(f"warn: pull failed for {rf}: {txt[:160]}")
                    continue
                data = r.stdout if isinstance(r.stdout, bytes) else r.stdout.encode()
                with open(local, "wb") as f:
                    f.write(data)
                sidecar = local + ".pixos.json"
                if not os.path.isfile(sidecar):
                    import hashlib as _hl
                    with open(sidecar, "w") as f:
                        f.write(json.dumps({
                            "source": "colab-vm", "session": sess,
                            "remote_path": rf,
                            "sha256": _hl.sha256(data).hexdigest(),
                            "pulled_at": __import__("datetime").datetime.now(
                                __import__("datetime").timezone.utc).isoformat(timespec="seconds"),
                        }, indent=2))
                pulled.append(local)
                print(f"pulled {rf} -> {local}")
    except Exception as e:
        print(f"warn: pull_vm_outputs partial ({e}); kept {len(pulled)} files")
    return pulled


def main(argv=None):
    from colab import colab as colab_mod
    p = argparse.ArgumentParser(prog="pixos colab launch",
                                description="Paste any HF model, HF Space, or Civitai URL -> live Colab runtime/notebook.")
    p.add_argument("url", help="HF model URL/id, HF Space URL, or Civitai model URL")
    p.add_argument("--gpu", default=None, choices=list(colab_mod.GPUS))
    p.add_argument("--notebook", action="store_true", help="also save .ipynb to Drive & open Colab notebook URL")
    p.add_argument("--fictional-only", action="store_true", help="attest fictional-only for Civitai/red models")
    p.add_argument("--no-browser", action="store_true", help="do not auto-open chrome-box")
    p.add_argument("--no-drive", action="store_true",
                   help="skip Drive mount; VM writes to /tmp/pixos_out and pulls back over SSH")
    p.add_argument("--mount-drive", action="store_true",
                   help="explicitly mount Drive (default off for headless runs)")
    p.add_argument("--draft-only", action="store_true",
                   help="draft a 4-cell agent-ready .ipynb locally with 0 CU spent (no GPU allocated)")
    p.add_argument("--out", default=None, help="output directory for --draft-only notebooks")
    p.add_argument("-y", "--yes", action="store_true")
    p.add_argument("-a", "--account", default=None)
    args = p.parse_args(argv)
    if args.draft_only:
        draft_notebook(args.url, colab_mod, out_dir=args.out,
                       fictional_only=args.fictional_only)
        return
    launch_url(
        args.url, colab_mod, gpu=args.gpu, notebook=args.notebook,
        fictional_only=args.fictional_only, open_browser=not args.no_browser,
        assume_yes=args.yes, account=args.account,
        mount_drive=args.mount_drive and not args.no_drive,
    )


if __name__ == "__main__":
    main()
