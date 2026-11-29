#!/usr/bin/env python3
"""Default Colab bridge executor for compute.queue_ctl.flush_queue().

Stdlib only. Uploads the matching bridge script + inputs to a warm Colab
session, runs it, fetches outputs + run_report.json, and stages lineage.
Budget gate via compute.cost_guard.check_budget (soft-skip if absent).
"""
import base64
import os
import subprocess
import time

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..",
                                          "..", ".."))
BRIDGES_DIR = os.path.join(REPO_ROOT, "cli", "src", "colab", "bridges")

OP_BRIDGES = {
    "inpaint": "run_diffusers_inpaint.py",
    "text-to-image": "run_diffusers_turbo.py",
    "concept-2d": "run_diffusers_turbo.py",
}


def _sh(cmd, timeout=300, check=True):
    return subprocess.run(cmd, text=True, capture_output=True,
                          timeout=timeout, check=check)


def _upload_b64(acct_args, session, local_path, remote_path, runner=_sh):
    b64 = base64.b64encode(open(local_path, "rb").read()).decode()
    runner(["pixos", "colab", "exec", *acct_args, session, "--",
            "bash", "-lc", f"echo {b64} | base64 -d > {remote_path}"],
           timeout=90)


def execute_batch_item(item, *, session="studio-batch", gpu="T4",
                       account=None, out_dir=None, max_daily_cu=5.0,
                       runner=_sh, uploader=_upload_b64):
    """Execute one queued item on a Colab session and fetch outputs."""
    op = item.get("op", "text-to-image")
    bridge_name = OP_BRIDGES.get(op)
    if not bridge_name:
        raise ValueError(f"unsupported batch op '{op}' "
                         f"(supported: {sorted(OP_BRIDGES)})")
    bridge_path = os.path.join(BRIDGES_DIR, bridge_name)
    if not os.path.isfile(bridge_path):
        raise FileNotFoundError(f"missing bridge: {bridge_path}")

    # 1. Hard budget gate before touching any GPU (soft-skip if absent)
    try:
        from compute.cost_guard import check_budget
    except ImportError:
        try:
            from cost_guard import check_budget  # noqa
        except ImportError:
            check_budget = None
    if check_budget is not None:
        chk = check_budget(0.08, account=account,
                           max_daily_cu=max_daily_cu)
        if not chk.get("allowed"):
            raise RuntimeError(f"budget blocked: {chk.get('reason')}")

    acct_args = ["-a", account] if account else []
    inbox = os.path.expanduser(out_dir or "~/pixos/media/inbox")
    os.makedirs(inbox, exist_ok=True)
    remote_out = f"/tmp/pixos_out/{item['id']}"

    # 2. Upload bridge (+ base/mask for inpaint)
    uploader(acct_args, session, bridge_path, f"/tmp/{bridge_name}",
             runner=runner)
    meta = item.get("meta") or {}
    cmd = ["pixos", "colab", "exec", *acct_args, session, "--",
           "python3", f"/tmp/{bridge_name}",
           "--prompt", item.get("prompt") or "stylized game asset",
           "--out", remote_out]
    if item.get("model"):
        cmd += ["--model", item["model"]]
    if op == "inpaint":
        base_local = item["path"]
        mask_local = meta.get("mask_path") or (base_local + ".mask.png")
        uploader(acct_args, session, base_local, "/tmp/inpaint_base.png",
                 runner=runner)
        uploader(acct_args, session, mask_local, "/tmp/inpaint_mask.png",
                 runner=runner)
        cmd += ["--image", "/tmp/inpaint_base.png",
                "--mask", "/tmp/inpaint_mask.png",
                "--strength", str(meta.get("strength", 0.85)),
                "--steps", str(meta.get("steps", 20)), "--seeds", "42"]
    else:
        cmd += ["--steps", str(meta.get("steps", 4)), "--seeds", "42"]

    # 3. Execute on VM
    t0 = time.monotonic()
    runner(cmd, timeout=600, check=True)

    # 4. Fetch output PNG + run_report.json
    out_fname = "inpaint_seed42.png" if op == "inpaint" else "seed42.png"
    local_png = os.path.join(inbox, f"{item['id']}_{out_fname}")
    local_rep = os.path.join(inbox, f"{item['id']}_run_report.json")
    runner(["pixos", "colab", "fetch", *acct_args, session,
            f"{remote_out}/{out_fname}", local_png],
           timeout=90, check=True)
    runner(["pixos", "colab", "fetch", *acct_args, session,
            f"{remote_out}/run_report.json", local_rep],
           timeout=60, check=False)

    # 5. Stage with .pixos.json lineage + ingest timing (best-effort)
    try:
        from colab.media import stage_asset
        from colab.schema import evolve_envelope
        staged = stage_asset(local_png, bucket="inbox")
        evolve_envelope(item.get("path") if op == "inpaint" else "",
                        staged["path"], app="colab", operation=op,
                        model=item.get("model", ""),
                        instruction=item.get("prompt", ""))
        local_png = staged["path"]
    except Exception:
        pass
    try:
        if os.path.isfile(local_rep):
            from compute.eval_runner import ingest_run_report
            from compute.catalog_db import connect_db
            ingest_run_report(connect_db(), local_rep, pipeline_name=op)
    except Exception:
        pass

    return {"artifact": local_png, "report": local_rep,
            "elapsed_s": round(time.monotonic() - t0, 2)}


def make_colab_executor(session="studio-batch", gpu="T4", account=None,
                        max_daily_cu=5.0):
    """Session executor: boots once, runs packed items, teardown in finally."""
    state = {"booted": False, "t0": 0.0}
    acct_args = ["-a", account] if account else []

    def _exec(item):
        if not state["booted"]:
            _sh(["pixos", "colab", "up", session, "--gpu", gpu, "--no-drive",
                 *acct_args], timeout=300)
            state["booted"] = True
            state["t0"] = time.monotonic()
        return execute_batch_item(item, session=session, gpu=gpu,
                                  account=account,
                                  max_daily_cu=max_daily_cu)

    def _teardown():
        if not state["booted"]:
            return
        try:
            from compute.queue_ctl import is_protected
        except ImportError:
            try:
                from queue_ctl import is_protected  # noqa
            except ImportError:
                is_protected = lambda s: False  # noqa
        if is_protected(session):
            return
        _sh(["pixos", "colab", "down", *acct_args, session],
            timeout=60, check=False)
        dur = round(time.monotonic() - state["t0"], 1)
        try:
            from compute.cost_guard import log_spend
            log_spend(account or "default", session, gpu, dur,
                      round((dur / 3600.0) * 1.10, 4), task="batch-flush")
        except Exception:
            pass
        state["booted"] = False

    _exec.teardown = _teardown
    return _exec
