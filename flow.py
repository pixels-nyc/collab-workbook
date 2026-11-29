#!/usr/bin/env python3
"""Runtime-agnostic, durable multi-stage generative asset pipeline for PixOS."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone

REAL_HOME = os.environ.get("REAL_HOME") or (
    "/home/super" if os.path.exists("/home/super") else os.path.expanduser("~")
)
JOBS_DIR = os.path.join(REAL_HOME, ".config", "pix", "colab", "jobs")
BRIDGES_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "bridges")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _job_dir(job_id):
    return os.path.join(JOBS_DIR, job_id)


def _manifest_path(job_id):
    return os.path.join(_job_dir(job_id), "manifest.json")


def load_job(job_id):
    with open(_manifest_path(job_id)) as f:
        return json.load(f)


def save_job(job):
    d = _job_dir(job["job_id"])
    os.makedirs(d, exist_ok=True)
    with open(_manifest_path(job["job_id"]), "w") as f:
        json.dump(job, f, indent=2)
        f.write("\n")


def enqueue_job(flow_path, prompt, name=None, seed=42, backend="colab", loras=None):
    """Create a durable 0-CU queued job manifest tracking every conversion stage."""
    with open(flow_path) as f:
        flow = json.load(f)
    job_id = (name or flow.get("name", "job")) + "-" + uuid.uuid4().hex[:6]
    stages = []
    for st in flow.get("stages") or []:
        stages.append({
            **st,
            "status": "pending",     # pending | waiting_approval | done | error
            "artifact": "",
            "sha256": "",
            "duration_s": 0.0,
            "error": "",
        })
    job = {
        "job_id": job_id,
        "flow_name": flow.get("name", os.path.basename(flow_path)),
        "backend": backend,          # colab | local | fleet:<host>
        "prompt": prompt,
        "seed": seed,
        "loras": loras or [],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stages": stages,
    }
    save_job(job)
    return job


def approve_job(job_id):
    """Approve a paused human-in-the-loop gate stage so downstream stages can run."""
    job = load_job(job_id)
    for st in job["stages"]:
        if st["status"] == "waiting_approval":
            st["status"] = "done"
            st["approved_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            save_job(job)
            return job
    sys.exit(f"error: job '{job_id}' has no stage waiting for approval.")


def _run_stage(job, st, prev_artifact, port=8188, fictional_only=False):
    jdir = _job_dir(job["job_id"])
    runner = st.get("runner")
    out_file = os.path.join(jdir, st.get("out", f"{st['id']}.out"))

    if runner == "comfy":
        from colab.backends import backend_forward
        backend_forward(job.get("backend", "colab"), "comfyui", port, port)
        from colab.comfy import comfy_run
        wf_path = st["workflow"]
        if not os.path.isabs(wf_path):
            wf_path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "comfy_workflows", wf_path)
        stage_out = os.path.join(jdir, st["id"])
        os.makedirs(stage_out, exist_ok=True)
        res = comfy_run(
            wf_path, stage_out, prompt=job["prompt"], seed=job["seed"],
            image=prev_artifact or None, port=port, loras=job.get("loras") or None,
            negative=st.get("negative"), checkpoint=st.get("checkpoint"),
            fictional_only=fictional_only, force_red=st.get("force_red", False),
            node_overrides=st.get("set") or None,
        ) or {}
        files = res.get("outputs", []) if isinstance(res, dict) else []
        if not files:
            raise RuntimeError("comfy_run produced no output files")
        if len(files) == 1:
            shutil.copy2(files[0], out_file)
        else:
            os.makedirs(out_file + ".d", exist_ok=True)
            for f in files:
                shutil.copy2(f, os.path.join(out_file + ".d", os.path.basename(f)))
            out_file = out_file + ".d"
        return out_file

    # Delegate first-class creative app runners (photocraft, artcraft, blender ops, etc.)
    try:
        from colab.scaffold import ADAPTERS, dispatch_stage
    except ImportError:
        try:
            from cli.src.colab.scaffold import ADAPTERS, dispatch_stage
        except ImportError:
            ADAPTERS = {}
            dispatch_stage = None
    if dispatch_stage is not None and runner in ADAPTERS and (runner != "blender" or st.get("op")):
        return dispatch_stage(job, st, prev_artifact, out_file)

    if runner == "blender":
        if not shutil.which("blender"):
            raise RuntimeError("local `blender` binary not found on PATH")
        script = os.path.join(BRIDGES_DIR, st.get("script", "prep_godot_glb.py"))
        extra = [f"--{k}={v}" for k, v in (st.get("args") or {}).items()]
        subprocess.run(
            ["blender", "--background", "--python", script, "--",
             prev_artifact, out_file] + extra,
            check=True,
        )
        return out_file

    if runner == "ffmpeg":
        if not shutil.which("ffmpeg"):
            raise RuntimeError("local `ffmpeg` binary not found on PATH")
        ff_args = st.get("args") or ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
        subprocess.run(["ffmpeg", "-y", "-i", prev_artifact] + ff_args + [out_file], check=True)
        return out_file

    if runner == "media":
        from colab.media import push_bundle, stage_asset
        entry = stage_asset(prev_artifact, bucket=st.get("bucket", "inbox"),
                            meta={"job_id": job["job_id"], "stage": st["id"],
                                  "prompt": job.get("prompt", "")})
        out_file = entry["path"]
        peer = st.get("push_peer")
        if peer:
            push_bundle(out_file, peer_host=peer,
                        remote_bucket=st.get("remote_bucket", "inbox"))
        return out_file

    if runner == "export":
        dest_dir = os.path.expanduser(st["dest"])
        os.makedirs(dest_dir, exist_ok=True)
        dest_file = os.path.join(dest_dir, f"{job['job_id']}{os.path.splitext(prev_artifact)[1]}")
        shutil.copy2(prev_artifact, dest_file)
        with open(dest_file + ".provenance.json", "w") as pf:
            json.dump(job, pf, indent=2)
        return dest_file

    raise RuntimeError(f"unknown runner: {runner}")


def _emit(etype, payload=None, ndjson=False):
    try:
        from colab.agentic import emit_event
    except ImportError:
        try:
            from cli.src.colab.agentic import emit_event
        except ImportError:
            return
    emit_event(etype, payload, ndjson=ndjson)


def run_job(job_id, from_stage=None, port=8188, fictional_only=False,
            on_gate="exit", ndjson=False):
    """Execute pending stages for one job; pauses cleanly at any `gate: approve` stage."""
    job = load_job(job_id)
    resetting = False
    prev = ""
    for st in job["stages"]:
        if from_stage and st["id"] == from_stage:
            resetting = True
        if resetting:
            st["status"] = "pending"
        if st["status"] == "done" and st.get("artifact") and os.path.isfile(st["artifact"]):
            prev = st["artifact"]
            continue
        if st["status"] == "waiting_approval":
            if on_gate == "auto":
                st["status"] = "done"
                prev = st.get("artifact") or prev
                continue
            print(f"Job '{job_id}' paused at gate '{st['id']}'. Review {st['artifact']} then run: pixos colab flow approve {job_id}")
            return job
        t0 = time.time()
        _emit("stage.start", {"job_id": job_id, "stage": st["id"]}, ndjson=ndjson)
        try:
            art = _run_stage(job, st, prev, port=port, fictional_only=fictional_only)
            st["artifact"] = art
            if os.path.isdir(art):
                st["sha256"] = ""
            else:
                st["sha256"] = _sha256(art) if os.path.isfile(art) else ""
            st["duration_s"] = round(time.time() - t0, 2)
            st["error"] = ""
            # Ensure every stage output carries a chained .pixos.json envelope
            if os.path.isfile(art) and not os.path.isfile(art + ".pixos.json"):
                try:
                    from colab.schema import evolve_envelope
                except ImportError:
                    from cli.src.colab.schema import evolve_envelope
                evolve_envelope(
                    prev, art, app=st.get("runner", ""), operation=st.get("op", ""),
                    job_id=job_id, stage_id=st["id"], instruction=job.get("prompt", ""),
                    loras=job.get("loras"), seed=job.get("seed"),
                    fictional_only=fictional_only,
                )
            st["status"] = "waiting_approval" if st.get("gate") == "approve" else "done"
            prev = art
        except Exception as e:
            st["status"] = "error"
            st["error"] = str(e)
            save_job(job)
            _emit("stage.error", {"job_id": job_id, "stage": st["id"],
                                 "error": str(e)}, ndjson=ndjson)
            raise
        save_job(job)
        _emit("stage.done", {"job_id": job_id, "stage": st["id"],
                             "artifact": art, "sha256": st.get("sha256", "")},
              ndjson=ndjson)
        if st["status"] == "waiting_approval":
            if on_gate == "auto":
                st["status"] = "done"
                save_job(job)
                continue
            print(f"Gate reached at '{st['id']}' -> {art}\nApprove with: pixos colab flow approve {job_id}")
            return job
    return job


def verify_job(job_id):
    """Re-hash every completed stage artifact; return {ok, checked, failures}."""
    job = load_job(job_id)
    checked, failures = 0, []
    for st in job.get("stages", []):
        art = st.get("artifact")
        if st.get("status") not in ("done", "waiting_approval") or not art:
            continue
        if os.path.isdir(art):
            continue
        if not os.path.isfile(art):
            failures.append({"stage": st["id"], "reason": "missing"})
            continue
        checked += 1
        actual = _sha256(art)
        if st.get("sha256") and actual != st["sha256"]:
            failures.append({"stage": st["id"], "reason": "sha256 mismatch",
                             "expected": st["sha256"], "actual": actual})
    return {"job_id": job_id, "ok": not failures, "checked": checked,
            "failures": failures}


def list_jobs():
    if not os.path.isdir(JOBS_DIR):
        return []
    out = []
    for entry in sorted(os.listdir(JOBS_DIR)):
        mp = _manifest_path(entry)
        if os.path.isfile(mp):
            try:
                out.append(json.load(open(mp)))
            except Exception:
                pass
    return out


def main(argv=None):
    p = argparse.ArgumentParser(prog="pixos colab flow",
                                description="Runtime-agnostic multi-stage generative asset pipelines.")
    sub = p.add_subparsers(dest="flow_cmd", required=True)

    en = sub.add_parser("enqueue", help="Queue a multi-stage asset job (0 CU).")
    en.add_argument("flow_file", help="path to flow.json")
    en.add_argument("--prompt", required=True)
    en.add_argument("--name", default=None)
    en.add_argument("--seed", type=int, default=42)
    en.add_argument("--backend", default="colab", help="colab | local | fleet:<host>")
    en.add_argument("--lora", action="append", default=None)

    rn = sub.add_parser("run", help="Run pending stages for a job (or --all queued jobs).")
    rn.add_argument("job_id", nargs="?", default=None)
    rn.add_argument("--all", action="store_true", help="flush all pending jobs sequentially on one GPU")
    rn.add_argument("--from", dest="from_stage", default=None, help="replay from stage id")
    rn.add_argument("--port", type=int, default=8188)
    rn.add_argument("--fictional-only", action="store_true")
    rn.add_argument("--on-gate", default="exit", choices=["exit", "auto"])
    rn.add_argument("--ndjson", action="store_true")

    vf = sub.add_parser("verify", help="Verify SHA256 hashes of all completed stage artifacts.")
    vf.add_argument("job_id")

    ap = sub.add_parser("approve", help="Approve a paused human-in-the-loop gate stage.")
    ap.add_argument("job_id")

    st = sub.add_parser("status", help="Show lifetime progress of all queued/active jobs.")
    st.add_argument("--json", action="store_true")

    args = p.parse_args(argv)
    if args.flow_cmd == "enqueue":
        job = enqueue_job(args.flow_file, args.prompt, args.name, args.seed, args.backend, args.lora)
        print(f"Queued {job['job_id']} ({len(job['stages'])} stages, backend={job['backend']})")
    elif args.flow_cmd == "approve":
        job = approve_job(args.job_id)
        print(f"Approved gate for {job['job_id']}. Resume with: pixos colab flow run {job['job_id']}")
    elif args.flow_cmd == "run":
        targets = [j["job_id"] for j in list_jobs()] if args.all else [args.job_id]
        for jid in targets:
            if jid:
                run_job(jid, from_stage=args.from_stage, port=args.port, fictional_only=args.fictional_only,
                        on_gate=args.on_gate, ndjson=args.ndjson)
    elif args.flow_cmd == "verify":
        print(json.dumps(verify_job(args.job_id), indent=2))
    elif args.flow_cmd == "status":
        jobs = list_jobs()
        if args.json:
            print(json.dumps({"jobs": jobs}, indent=2))
            return
        if not jobs:
            print("No flow jobs queued.")
            return
        icons = {"done": "✓", "waiting_approval": "⏸", "error": "✗", "pending": "·"}
        for j in jobs:
            bar = " ".join(f"[{icons.get(s['status'], '?')} {s['id']}]" for s in j["stages"])
            print(f"{j['job_id']:<24} ({j['backend']})  {bar}")


if __name__ == "__main__":
    main()
