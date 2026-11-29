#!/usr/bin/env python3
"""Centralized cross-application workflow scaffolding & adapter dispatch engine.

Validates stage data-type compatibility against schema.APP_MATRIX and dispatches
PhotoCraft, Blender, ArtCraft, and custom app runners with unbroken .pixos.json
lineage and local/Waypipe interactive handoffs. Stdlib only.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

try:
    from colab.schema import (
        APP_MATRIX,
        classify_file,
        evolve_envelope,
        matrix_report,
        read_envelope,
    )
except ImportError:
    from cli.src.colab.schema import (
        APP_MATRIX,
        classify_file,
        evolve_envelope,
        matrix_report,
        read_envelope,
    )

WAYPIPE_LAUNCHER = os.environ.get(
    "PIXOS_WAYPIPE_LAUNCH",
    os.path.expanduser("~/pixos/runtime/waypipe/waypipe-launch.sh"),
)
BRIDGES_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "bridges")

ADAPTERS = {}


def _load_manifests(search_dirs=None):
    try:
        from colab.schema import load_app_manifests
    except ImportError:
        from cli.src.colab.schema import load_app_manifests
    return load_app_manifests(search_dirs)


def _resolve_bin(manifest):
    bins = [manifest.get("gui_binary")] + list(manifest.get("binaries", []))
    bins = [b for b in bins if b]
    for b in bins:
        found = shutil.which(b)
        if found:
            return found
    return None


def _format_template(template, ctx):
    out = []
    for tok in template:
        try:
            out.append(str(tok).format(**ctx))
        except (KeyError, IndexError, ValueError):
            out.append(str(tok))
    return [t for t in out if t != ""]


def launch_app(app_name, target_path="", waypipe_host=None, detached=True,
               search_dirs=None):
    """Launch any manifest-declared app locally or via waypipe-launch.sh.

    Purely manifest-driven: binary + argv come from manifest.json
    (gui_binary/binaries, launch_args/launch_args_empty with {target}).
    No app-name branches.
    """
    manifests = _load_manifests(search_dirs)
    if app_name not in manifests:
        raise ValueError(f"unknown app '{app_name}'")
    m = manifests[app_name]
    exe = _resolve_bin(m)
    if not exe and not waypipe_host:
        raise FileNotFoundError(
            f"no binary found for '{app_name}' (tried {m.get('binaries')})")
    bin_cmd = exe or m.get("gui_binary") or (m.get("binaries") or [app_name])[0]

    if target_path:
        app_cmd = [bin_cmd] + _format_template(
            m.get("launch_args", ["{target}"]), {"target": target_path})
    else:
        app_cmd = [bin_cmd] + _format_template(
            m.get("launch_args_empty", []), {"target": target_path})

    if target_path and os.path.isfile(target_path):
        try:
            from colab.schema import envelope_path, read_envelope, write_envelope
        except ImportError:
            from cli.src.colab.schema import envelope_path, read_envelope, write_envelope
        if not os.path.isfile(envelope_path(target_path)):
            env = read_envelope(target_path)
            env.app_binding.primary_app = app_name
            write_envelope(target_path, env)

    if waypipe_host:
        if os.path.isfile(WAYPIPE_LAUNCHER) and os.access(WAYPIPE_LAUNCHER, os.X_OK):
            cmd = [WAYPIPE_LAUNCHER, waypipe_host] + app_cmd
        elif shutil.which("waypipe"):
            cmd = ["waypipe", "ssh", waypipe_host] + app_cmd
        else:
            raise FileNotFoundError(f"no waypipe launcher for host '{waypipe_host}'")
    else:
        cmd = app_cmd

    if detached:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    else:
        subprocess.run(cmd, check=True)
    return {"app": app_name, "cmd": cmd, "waypipe_host": waypipe_host}


def register_adapter(name):
    def _wrap(fn):
        ADAPTERS[name] = fn
        return fn
    return _wrap


def _launch_gui_and_wait(cmd, watch_path, waypipe_host=None, timeout_s=3600):
    """Open native app (local or via waypipe-launch.sh) and wait for file save."""
    before_mtime = os.path.getmtime(watch_path) if os.path.isfile(watch_path) else 0.0
    if waypipe_host:
        if os.path.isfile(WAYPIPE_LAUNCHER) and os.access(WAYPIPE_LAUNCHER, os.X_OK):
            full_cmd = [WAYPIPE_LAUNCHER, waypipe_host] + cmd
        elif shutil.which("waypipe"):
            full_cmd = ["waypipe", "ssh", waypipe_host] + cmd
        else:
            raise FileNotFoundError(f"no waypipe launcher for host {waypipe_host}")
    else:
        full_cmd = cmd
    proc = subprocess.Popen(full_cmd)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if os.path.isfile(watch_path) and os.path.getmtime(watch_path) > before_mtime:
            return watch_path
        if proc.poll() is not None:
            return watch_path
        time.sleep(1.0)
    raise TimeoutError(f"timed out waiting for save on {watch_path}")


@register_adapter("photocraft")
def run_photocraft(job, st, prev_artifact, out_file, env):
    """First-class PhotoCraft runner: mask extract, layer composite, grade, live edit."""
    op = st.get("op", "grade")
    cli = shutil.which("photocraft-cli")
    gui = shutil.which("photocraft")

    if op == "interactive_mask":
        if not gui:
            raise RuntimeError("`photocraft` binary not found on PATH")
        src = prev_artifact or st["input"]
        _launch_gui_and_wait([gui, "--control", src], src, st.get("waypipe_host"))
        shutil.copy2(src, out_file)
        return out_file, {"editable_source": out_file}

    if not cli:
        raise RuntimeError("`photocraft-cli` binary not found on PATH")

    if op == "extract_mask":
        # Export flattened base PNG + named mask layer PNG for ComfyUI inpainting
        mask_layer = st.get("mask_layer", "inpaint_mask")
        mask_out = out_file + ".mask.png"
        subprocess.run([
            cli, "run", prev_artifact,
            "--cmd", "layer.exportMask",
            "--params", json.dumps({"layer": mask_layer, "out": mask_out}),
            "--out", out_file,
        ], check=True)
        return out_file, {"editable_source": prev_artifact, "mask_path": mask_out}

    if op == "composite_layer":
        # Insert AI-generated inpaint pass back into the original layered .psd/.pcraft
        master = st.get("master") or (env.app_binding.editable_source if env else "")
        if not master or not os.path.isfile(master):
            raise RuntimeError("composite_layer requires editable_source (.psd/.pcraft)")
        layer_name = st.get("layer_name", f"ai_{st['id']}")
        subprocess.run([
            cli, "run", master,
            "--cmd", "layer.place",
            "--params", json.dumps({"path": prev_artifact, "name": layer_name}),
            "--out", out_file,
        ], check=True)
        return out_file, {"editable_source": out_file}

    # Generic headless command list (e.g. curves, smartSharpen, LUT, export)
    cmd = [cli, "run", prev_artifact]
    for step in st.get("commands") or []:
        cmd += ["--cmd", step["cmd"]]
        if step.get("params") is not None:
            cmd += ["--params", json.dumps(step["params"])]
    cmd += ["--out", out_file]
    subprocess.run(cmd, check=True)
    return out_file, {}


@register_adapter("blender")
def run_blender(job, st, prev_artifact, out_file, env):
    """First-class Blender runner: decimate, auto-rig, retarget, control passes, live rig."""
    blender = shutil.which("blender")
    if not blender:
        raise RuntimeError("local `blender` binary not found on PATH")
    op = st.get("op", "decimate_glb")

    if op == "interactive_rig":
        _launch_gui_and_wait([blender, prev_artifact], prev_artifact, st.get("waypipe_host"))
        shutil.copy2(prev_artifact, out_file)
        return out_file, {"editable_source": out_file}

    script_map = {
        "decimate_glb":          "prep_godot_glb.py",
        "auto_rig":              "auto_rig_biped.py",
        "retarget_anim":         "retarget_anim.py",
        "render_control_passes": "render_control_passes.py",
    }
    script = st.get("script") or script_map.get(op, "prep_godot_glb.py")
    if not os.path.isabs(script):
        script = os.path.join(BRIDGES_DIR, script)
    extra = [f"--{k}={v}" for k, v in (st.get("args") or {}).items()]
    subprocess.run(
        [blender, "--background", "--python", script, "--", prev_artifact, out_file] + extra,
        check=True,
    )
    return out_file, {"editable_source": out_file if out_file.endswith(".blend") else ""}


@register_adapter("godot")
def run_godot(job, st, prev_artifact, out_file, env):
    """First-class Godot runner: import, export, promo capture, live editor."""
    exe = shutil.which("godot") or shutil.which("godot4")
    if not exe:
        raise RuntimeError("`godot` binary not found on PATH")
    op = st.get("op", "headless_import")
    project_dir = st.get("project_dir") or st.get("project") or os.getcwd()

    if op == "headless_import":
        subprocess.run([exe, "--headless", "--path", project_dir, "--import"],
                       check=True)
        with open(out_file, "w") as f:
            f.write(project_dir)
        return out_file, {"editable_source": project_dir}

    if op == "build_export":
        preset = st.get("preset", "Linux")
        subprocess.run([exe, "--headless", "--path", project_dir,
                        "--export-release", preset, out_file], check=True)
        return out_file, {"editable_source": project_dir}

    if op == "render_promo":
        try:
            from colab.port_audit import generate_godot_promo_scene
        except ImportError:
            from cli.src.colab.port_audit import generate_godot_promo_scene
        fps = int(st.get("fps", 60))
        duration = float(st.get("duration_s", 6.0))
        scene_dir = st.get("scene_dir") or os.path.join(
            os.path.dirname(os.path.abspath(out_file)), "promo_stage")
        gen = generate_godot_promo_scene(prev_artifact, scene_dir,
                                         duration, fps)
        movie = out_file if out_file.endswith(".avi") else out_file + ".avi"
        frames = int(duration * fps)
        subprocess.run([exe, "--path", scene_dir, "--write-movie", movie,
                        "--fixed-fps", str(fps), "--quit-after", str(frames)],
                       check=True)
        final = movie
        if out_file.endswith(".mp4") or st.get("to_mp4", True):
            mp4 = out_file if out_file.endswith(".mp4") else os.path.splitext(movie)[0] + ".mp4"
            ffmpeg = shutil.which("ffmpeg")
            if ffmpeg:
                subprocess.run([ffmpeg, "-y", "-i", movie, mp4], check=True)
                final = mp4
        return final, {"editable_source": gen["tscn"]}

    if op == "interactive_editor":
        _launch_gui_and_wait([exe, "--path", project_dir, "--editor"],
                             project_dir, st.get("waypipe_host"))
        with open(out_file, "w") as f:
            f.write(project_dir)
        return out_file, {"editable_source": project_dir}

    raise RuntimeError(f"godot runner does not support op '{op}'")


@register_adapter("assetripper")
def run_assetripper(job, st, prev_artifact, out_file, env):
    """AssetRipper bridge: extract Unity builds + audit for Godot porting."""
    exe = shutil.which("AssetRipper") or shutil.which("assetripper")
    if not exe:
        raise RuntimeError("`AssetRipper` binary not found on PATH")
    try:
        from colab.port_audit import audit_unity_export
    except ImportError:
        from cli.src.colab.port_audit import audit_unity_export
    op = st.get("op", "audit_port")

    if op == "extract":
        src = st.get("input") or prev_artifact
        if not src:
            raise RuntimeError("assetripper extract needs input Unity build/data dir")
        os.makedirs(out_file, exist_ok=True)
        subprocess.run([exe, src, "-o", out_file], check=True)
        audit = audit_unity_export(out_file,
                                   os.path.join(out_file, "port_audit.json"))
        return out_file, {"editable_source": audit.get("root", out_file)}

    if op == "audit_port":
        src = st.get("input") or prev_artifact or os.getcwd()
        audit_path = out_file if out_file.endswith(".json") else out_file + ".json"
        audit_unity_export(src, audit_path)
        return audit_path, {"editable_source": src}

    raise RuntimeError(f"assetripper runner does not support op '{op}'")


@register_adapter("inkscape")
def run_inkscape(job, st, prev_artifact, out_file, env):
    exe = shutil.which("inkscape")
    if not exe:
        raise RuntimeError("`inkscape` binary not found on PATH")
    op = st.get("op", "export_png")
    if op == "interactive_edit":
        _launch_gui_and_wait([exe, prev_artifact], prev_artifact, st.get("waypipe_host"))
        shutil.copy2(prev_artifact, out_file)
        return out_file, {"editable_source": out_file}
    if op == "vectorize":
        subprocess.run([
            exe, prev_artifact, "--batch-process",
            "--actions=select-all;object-trace;export-filename:" + out_file + ";export-do",
        ], check=True)
        return out_file, {"editable_source": out_file}
    dpi = str((st.get("args") or {}).get("dpi", 192))
    subprocess.run([exe, prev_artifact, "--export-type=png", f"--export-dpi={dpi}",
                    f"--export-filename={out_file}"], check=True)
    return out_file, {}


@register_adapter("krita")
def run_krita(job, st, prev_artifact, out_file, env):
    exe = shutil.which("krita")
    if not exe:
        raise RuntimeError("`krita` binary not found on PATH")
    op = st.get("op", "export_flat")
    if op == "interactive_paint":
        _launch_gui_and_wait([exe, prev_artifact], prev_artifact, st.get("waypipe_host"))
        shutil.copy2(prev_artifact, out_file)
        return out_file, {"editable_source": out_file}
    subprocess.run([exe, prev_artifact, "--export", "--export-filename", out_file], check=True)
    return out_file, {"editable_source": prev_artifact}


@register_adapter("gimp")
def run_gimp(job, st, prev_artifact, out_file, env):
    op = st.get("op", "batch_convert")
    if op == "interactive_edit":
        exe = shutil.which("gimp")
        if not exe:
            raise RuntimeError("`gimp` binary not found on PATH")
        _launch_gui_and_wait([exe, prev_artifact], prev_artifact, st.get("waypipe_host"))
        shutil.copy2(prev_artifact, out_file)
        return out_file, {"editable_source": out_file}
    exe = shutil.which("gimp-console") or shutil.which("gimp")
    if not exe:
        raise RuntimeError("`gimp` binary not found on PATH")
    expr = (f'(let* ((img (car (gimp-file-load RUN-NONINTERACTIVE "{prev_artifact}" "{prev_artifact}"))) '
            f'(drw (car (gimp-image-merge-visible-layers img CLIP-TO-IMAGE)))) '
            f'(gimp-file-save RUN-NONINTERACTIVE img drw "{out_file}" "{out_file}") (gimp-quit 0))')
    subprocess.run([exe, "-i", "-b", expr], check=True)
    return out_file, {}


@register_adapter("material_maker")
def run_material_maker(job, st, prev_artifact, out_file, env):
    exe = shutil.which("material_maker") or shutil.which("material-maker")
    if not exe:
        raise RuntimeError("`material_maker` binary not found on PATH")
    op = st.get("op", "export_pbr")
    if op == "interactive_mat":
        _launch_gui_and_wait([exe, prev_artifact], prev_artifact, st.get("waypipe_host"))
        shutil.copy2(prev_artifact, out_file)
        return out_file, {"editable_source": out_file}
    target = (st.get("args") or {}).get("target", "Godot/Godot 4 Standard")
    size = str((st.get("args") or {}).get("size", 1024))
    subprocess.run([exe, "--export", "-t", target, "-s", size, "-o", out_file, prev_artifact], check=True)
    return out_file, {}


@register_adapter("openscad")
def run_openscad(job, st, prev_artifact, out_file, env):
    exe = shutil.which("openscad")
    if not exe:
        raise RuntimeError("`openscad` binary not found on PATH")
    op = st.get("op", "compile_scad")
    if op == "interactive_cad":
        _launch_gui_and_wait([exe, prev_artifact], prev_artifact, st.get("waypipe_host"))
        shutil.copy2(prev_artifact, out_file)
        return out_file, {"editable_source": out_file}
    defs = []
    for k, v in (st.get("args") or {}).items():
        defs += ["-D", f"{k}={v}"]
    subprocess.run([exe, "-o", out_file, *defs, prev_artifact], check=True)
    return out_file, {"editable_source": prev_artifact}


@register_adapter("kdenlive")
def run_kdenlive(job, st, prev_artifact, out_file, env):
    op = st.get("op", "render_timeline")
    if op == "interactive_edit":
        exe = shutil.which("kdenlive")
        if not exe:
            raise RuntimeError("`kdenlive` binary not found on PATH")
        _launch_gui_and_wait([exe, prev_artifact], prev_artifact, st.get("waypipe_host"))
        shutil.copy2(prev_artifact, out_file)
        return out_file, {"editable_source": out_file}
    melt = shutil.which("melt")
    if not melt:
        raise RuntimeError("`melt` (MLT) binary not found on PATH")
    subprocess.run([melt, prev_artifact, "-consumer", f"avformat:{out_file}"], check=True)
    return out_file, {"editable_source": prev_artifact}


@register_adapter("sox")
def run_sox(job, st, prev_artifact, out_file, env):
    op = st.get("op", "sfx_prep")
    if op == "render_midi":
        fs = shutil.which("fluidsynth")
        if not fs:
            raise RuntimeError("`fluidsynth` binary not found on PATH")
        sf2 = (st.get("args") or {}).get("soundfont", "/usr/share/soundfonts/FluidR3_GM.sf2")
        subprocess.run([fs, "-ni", sf2, prev_artifact, "-F", out_file, "-r", "48000"], check=True)
        return out_file, {}
    sox = shutil.which("sox")
    if not sox:
        raise RuntimeError("`sox` binary not found on PATH")
    fx = (st.get("args") or {}).get("effects") or ["norm", "-1"]
    subprocess.run([sox, prev_artifact, out_file, *fx], check=True)
    return out_file, {}


@register_adapter("artcraft")
def run_artcraft(job, st, prev_artifact, out_file, env):
    """First-class ArtCraft Studio bridge: live 3D/2D staging + export capture."""
    op = st.get("op", "import_render")
    if op == "interactive_stage":
        exe = shutil.which("artcraft")
        if not exe:
            raise RuntimeError("`artcraft` binary not found on PATH")
        src = prev_artifact or st["input"]
        _launch_gui_and_wait([exe, src], src, st.get("waypipe_host"))
        shutil.copy2(src, out_file)
        return out_file, {"editable_source": out_file}
    src = st.get("render_path") or prev_artifact
    shutil.copy2(src, out_file)
    return out_file, {"editable_source": st.get("project_path", "")}


def _run_declarative_op(job, st, prev_artifact, out_file, prev_env):
    """Run a manifest-declared {op: template} headless op (zero Python code).

    Template vars: {bin}, {input}, {output}, plus stage args as {arg_key}.
    """
    runner, op = st.get("runner"), st.get("op")
    manifests = _load_manifests()
    m = manifests.get(runner) or {}
    ops = m.get("operations") or {}
    if not isinstance(ops, dict) or op not in ops:
        raise RuntimeError(f"no scaffold adapter registered for runner '{runner}'")
    exe = _resolve_bin(m)
    if not exe:
        raise RuntimeError(f"no binary found for '{runner}'")
    ctx = {"bin": exe, "input": prev_artifact or "", "output": out_file}
    ctx.update({k: v for k, v in (st.get("args") or {}).items()})
    cmd = _format_template(ops[op], ctx)
    subprocess.run(cmd, check=True)
    return out_file, {}


def dispatch_stage(job, st, prev_artifact, out_file):
    """Execute any registered app adapter (or manifest-declared op) + evolve sidecar."""
    runner = st.get("runner")
    prev_env = read_envelope(prev_artifact) if prev_artifact else None
    if runner in ADAPTERS:
        result_path, binding_updates = ADAPTERS[runner](job, st, prev_artifact, out_file, prev_env)
    else:
        result_path, binding_updates = _run_declarative_op(
            job, st, prev_artifact, out_file, prev_env)
    evolve_envelope(
        prev_artifact,
        result_path,
        app=runner,
        operation=st.get("op", ""),
        job_id=job.get("job_id", ""),
        stage_id=st.get("id", ""),
        instruction=job.get("prompt", ""),
        mask_path=(binding_updates or {}).get("mask_path", ""),
        editable_source=(binding_updates or {}).get("editable_source", ""),
    )
    return result_path


def validate_workflow(flow_spec, search_dirs=None):
    """Compile-time check of runners, operations, and data-type edges (0 CU)."""
    try:
        from colab.schema import get_app_matrix
    except ImportError:
        from cli.src.colab.schema import get_app_matrix
    matrix = get_app_matrix(search_dirs)
    errors = []
    stages = flow_spec.get("stages") or []
    prev_types = None
    if flow_spec.get("input"):
        first = classify_file(flow_spec["input"])[0]
        prev_types = {first} if first != "unknown" else None
    for i, st in enumerate(stages):
        runner = st.get("runner")
        if runner in ("media", "export"):
            continue
        cap = matrix.get(runner)
        if not cap:
            errors.append(f"stage[{i}] '{st.get('id')}': unknown runner '{runner}'")
            continue
        op = st.get("op")
        if op and op not in cap.operations:
            errors.append(f"stage[{i}] '{st.get('id')}': runner '{runner}' does not support op '{op}'")
        if prev_types and not (prev_types & set(cap.input_types)):
            errors.append(
                f"stage[{i}] '{st.get('id')}': type mismatch — upstream {sorted(prev_types)} "
                f"not in {runner}.input_types {list(cap.input_types)}"
            )
        prev_types = set(cap.output_types)
    return {"valid": not errors, "errors": errors, "stage_count": len(stages)}


def route_hf_task(pipeline_tag):
    """Resolve GPU tier, runtime, apps, and batch vs. on-demand fast lane from hf_model_graph.json."""
    from colab.hf_graph import resolve_task_route
    route = resolve_task_route(pipeline_tag)
    try:
        from compute.queue_ctl import resolve_fast_lane
        mode = "llm" if route["runtime"] == "vllm" else "inpaint"
        route["warm_service"] = resolve_fast_lane(mode) if route["exec_mode"] == "on-demand" else None
    except Exception:
        route["warm_service"] = None
    return route


def scaffold_workflow(goal, input_path="", engine="godot", waypipe_host=None):
    """Generate a type-checked cross-app workflow template for common creative loops."""
    if goal == "inpaint-roundtrip":
        return {
            "name": "photocraft-inpaint-roundtrip",
            "input": input_path,
            "stages": [
                {"id": "mask_edit", "runner": "photocraft", "op": "interactive_mask",
                 "waypipe_host": waypipe_host, "out": "masked.psd"},
                {"id": "extract", "runner": "photocraft", "op": "extract_mask",
                 "mask_layer": "inpaint_mask", "out": "base.png"},
                {"id": "inpaint", "runner": "comfy", "op": "inpaint",
                 "workflow": "flux_asset.json", "out": "inpainted.png", "gate": "approve"},
                {"id": "composite", "runner": "photocraft", "op": "composite_layer",
                 "layer_name": "ai_inpaint", "out": "final.psd"},
                {"id": "stage", "runner": "media", "bucket": "approved"},
            ],
        }
    if goal == "rig-and-animate":
        return {
            "name": f"{engine}-rig-and-animate",
            "input": input_path,
            "stages": [
                {"id": "mesh_3d", "runner": "comfy", "op": "img23d",
                 "workflow": "prop_3d_glb.json", "out": "raw_char.glb"},
                {"id": "auto_rig", "runner": "blender", "op": "auto_rig",
                 "args": {"skeleton": "rigify_biped"}, "out": "rigged.blend", "gate": "approve"},
                {"id": "weight_fix", "runner": "blender", "op": "interactive_rig",
                 "waypipe_host": waypipe_host, "out": "rigged_clean.blend"},
                {"id": "retarget", "runner": "blender", "op": "retarget_anim",
                 "args": {"export-glb": "1"}, "out": "animated.glb"},
                {"id": "stage", "runner": "media", "bucket": "3d"},
                {"id": "export", "runner": "export", "dest": f"~/pixos/exports/{engine}/characters"},
            ],
        }
    if goal == "artcraft-to-video":
        return {
            "name": "artcraft-staged-cutscene",
            "input": input_path,
            "stages": [
                {"id": "stage_scene", "runner": "artcraft", "op": "interactive_stage",
                 "waypipe_host": waypipe_host, "out": "staged_frame.png"},
                {"id": "render_ai", "runner": "comfy", "op": "controlnet",
                 "workflow": "2d_concept.json", "out": "hero_frame.png", "gate": "approve"},
                {"id": "animate", "runner": "comfy", "op": "img2vid",
                 "workflow": "cutscene_i2v.json", "out": "cutscene.mp4"},
                {"id": "audio_norm", "runner": "ffmpeg", "op": "loudnorm", "out": "cutscene_norm.mp4"},
                {"id": "stage", "runner": "media", "bucket": "video"},
            ],
        }
    if goal == "unity-to-godot":
        return {
            "name": f"{engine}-unity-to-godot",
            "input": input_path,
            "stages": [
                {"id": "audit", "runner": "assetripper", "op": "audit_port",
                 "input": input_path, "out": "port_audit.json"},
                {"id": "normalize", "runner": "blender", "op": "decimate_glb",
                 "script": "unity_fbx_to_godot_glb.py", "out": "ported.glb"},
                {"id": "import", "runner": "godot", "op": "headless_import",
                 "project_dir": input_path or os.getcwd(), "out": "import.ok"},
                {"id": "promo", "runner": "godot", "op": "render_promo",
                 "out": "promo.mp4", "gate": "approve"},
                {"id": "stage", "runner": "media", "bucket": "3d"},
            ],
        }
    if goal == "godot-promo-reel":
        return {
            "name": f"{engine}-godot-promo-reel",
            "input": input_path,
            "stages": [
                {"id": "promo", "runner": "godot", "op": "render_promo",
                 "out": "promo.mp4"},
                {"id": "audio_norm", "runner": "ffmpeg", "op": "loudnorm",
                 "out": "promo_norm.mp4"},
                {"id": "stage", "runner": "media", "bucket": "video"},
            ],
        }
    if goal == "prop-3d-godot":
        return {
            "name": f"{engine}-prop-3d",
            "input": input_path,
            "stages": [
                {"id": "concept", "runner": "comfy", "op": "generate",
                 "workflow": "2d_concept.json", "out": "concept.png", "gate": "approve"},
                {"id": "mesh_3d", "runner": "comfy", "op": "img23d",
                 "workflow": "prop_3d_glb.json", "out": "raw_prop.glb"},
                {"id": "prep_engine", "runner": "blender", "op": "decimate_glb",
                 "script": "prep_godot_glb.py", "out": "prop.glb"},
                {"id": "stage", "runner": "media", "bucket": "3d"},
                {"id": "export", "runner": "export", "dest": f"~/pixos/exports/{engine}/props"},
            ],
        }
    if goal == "ai-icon-to-svg":
        return {
            "name": "ai-icon-to-svg",
            "input": input_path,
            "stages": [
                {"id": "concept", "runner": "comfy", "op": "generate",
                 "workflow": "2d_concept.json", "out": "icon.png", "gate": "approve"},
                {"id": "vectorize", "runner": "inkscape", "op": "vectorize",
                 "out": "icon.svg"},
                {"id": "polish", "runner": "inkscape", "op": "interactive_edit",
                 "waypipe_host": waypipe_host, "out": "icon_final.svg"},
                {"id": "stage", "runner": "media", "bucket": "approved"},
            ],
        }
    if goal == "llm-scad-to-godot":
        return {
            "name": f"{engine}-scad-to-godot",
            "input": input_path,
            "stages": [
                {"id": "compile", "runner": "openscad", "op": "compile_scad",
                 "out": "part.stl"},
                {"id": "mesh", "runner": "blender", "op": "decimate_glb",
                 "script": "prep_godot_glb.py", "out": "part.glb"},
                {"id": "import", "runner": "godot", "op": "headless_import",
                 "project_dir": input_path or os.getcwd(), "out": "import.ok"},
                {"id": "stage", "runner": "media", "bucket": "3d"},
            ],
        }
    if goal == "ai-texture-to-pbr":
        return {
            "name": f"{engine}-texture-to-pbr",
            "input": input_path,
            "stages": [
                {"id": "albedo", "runner": "comfy", "op": "generate",
                 "workflow": "sdxl_tileable_texture.json", "out": "albedo.png", "gate": "approve"},
                {"id": "pbr", "runner": "material_maker", "op": "export_pbr",
                 "out": "pbr.tscn"},
                {"id": "import", "runner": "godot", "op": "headless_import",
                 "project_dir": input_path or os.getcwd(), "out": "import.ok"},
                {"id": "stage", "runner": "media", "bucket": "approved"},
            ],
        }
    sys.exit(f"error: unknown scaffold goal '{goal}' (use inpaint-roundtrip|rig-and-animate|artcraft-to-video|prop-3d-godot|unity-to-godot|godot-promo-reel|ai-icon-to-svg|llm-scad-to-godot|ai-texture-to-pbr)")


def main(argv=None):
    p = argparse.ArgumentParser(prog="pixos colab scaffold",
                                description="Cross-app schema matrix & workflow scaffolding engine.")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("matrix", help="Show app capability & local availability matrix.")
    ins = sub.add_parser("inspect", help="Read or synthesize .pixos.json envelope for any file.")
    ins.add_argument("path")
    val = sub.add_parser("validate", help="Type-check a flow.json against APP_MATRIX (0 CU).")
    val.add_argument("flow_file")
    ini = sub.add_parser("init", help="Scaffold a typed multi-app flow.json.")
    ini.add_argument("goal", choices=["inpaint-roundtrip", "rig-and-animate", "artcraft-to-video", "prop-3d-godot", "unity-to-godot", "godot-promo-reel", "ai-icon-to-svg", "llm-scad-to-godot", "ai-texture-to-pbr"])
    ini.add_argument("--input", default="")
    ini.add_argument("--engine", default="godot")
    ini.add_argument("--waypipe-host", default=None)
    ini.add_argument("--out", required=True)
    ln = sub.add_parser("launch", help="Launch a creative app locally or over Waypipe with .pixos.json tracking.")
    ln.add_argument("app")
    ln.add_argument("target", nargs="?", default="")
    ln.add_argument("--waypipe-host", default=None)
    a = p.parse_args(argv)
    if a.cmd == "matrix":
        print(json.dumps({"apps": matrix_report()}, indent=2))
    elif a.cmd == "inspect":
        print(json.dumps(read_envelope(a.path).to_dict(), indent=2))
    elif a.cmd == "validate":
        with open(a.flow_file) as f:
            res = validate_workflow(json.load(f))
        print(json.dumps(res, indent=2))
        if not res["valid"]:
            sys.exit(2)
    elif a.cmd == "launch":
        print(json.dumps(launch_app(a.app, a.target, a.waypipe_host), indent=2))
    elif a.cmd == "init":
        spec = scaffold_workflow(a.goal, a.input, a.engine, a.waypipe_host)
        with open(a.out, "w") as f:
            json.dump(spec, f, indent=2)
            f.write("\n")
        print(json.dumps({"written": a.out, "validation": validate_workflow(spec)}, indent=2))


if __name__ == "__main__":
    main()
