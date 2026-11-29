#!/usr/bin/env python3
"""Modular, budget-capped batched evaluation runner across HF modalities."""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_suite(path):
    with open(path) as f:
        suite = json.load(f)
    if not isinstance(suite, dict) or "cases" not in suite:
        sys.exit(f"error: invalid suite file '{path}' (missing 'cases').")
    return suite


def resolve_suite_models(suite):
    """Resolve explicit `models` list or query `models_registry.json` by marker/pipeline."""
    from colab.registry import load_registry, query_registry
    if suite.get("models"):
        reg = load_registry().get("models", {})
        return [reg.get(m, {"repo": m, "markers": [], "license": "unknown", "recommended_gpu": suite.get("gpu", "L4")})
                for m in suite["models"]]
    return query_registry(
        marker=suite.get("registry_marker"),
        pipeline=suite.get("pipeline"),
        commercial_only=bool(suite.get("commercial_only")),
    )


def plan_suite(suite, colab_mod, account=None):
    """Compute pre-flight time & CU budget before allocating any GPU."""
    from colab.telemetry import EST_BOOT_PRIORS_S, summarize_boots
    models = resolve_suite_models(suite)
    cases = suite.get("cases") or []
    modality = suite.get("modality", "image")
    runtime = suite.get("runtime") or ("vllm" if modality == "text" else "comfyui")
    sec_per_case = {"text": 6, "image": 8, "video": 45, "3d": 35}.get(modality, 15)
    boots = summarize_boots()

    total_s, total_cu = 0.0, 0.0
    plan_rows = []
    for i, m in enumerate(models):
        gpu = (suite.get("gpu") or m.get("recommended_gpu") or "L4").upper()
        if gpu not in colab_mod.CU_PER_HR:
            gpu = "A100"
        reused = (runtime == "comfyui" and i > 0)
        st = boots.get((m["repo"], runtime, gpu))
        boot_s = (st["warm_avg_s"] if reused and st and st.get("warm_avg_s")
                  else (st["cold_avg_s"] if st and st.get("cold_avg_s")
                        else (30 if reused else EST_BOOT_PRIORS_S.get(runtime, 120))))
        run_s = boot_s + len(cases) * sec_per_case
        cu = round((run_s / 3600.0) * colab_mod.CU_PER_HR[gpu], 3)
        total_s += run_s
        total_cu += cu
        plan_rows.append({"repo": m["repo"], "gpu": gpu, "runtime": runtime,
                          "cases": len(cases), "est_s": int(run_s), "est_cu": cu,
                          "markers": m.get("markers", [])})

    balance = colab_mod.get_account_cu_balance(account)
    budget = suite.get("max_cu_budget")
    over_budget = bool(budget is not None and total_cu > float(budget))
    return {
        "suite": suite.get("name", "unnamed"),
        "modality": modality,
        "models": len(models),
        "cases_per_model": len(cases),
        "total_runs": len(models) * len(cases),
        "est_total_s": int(total_s),
        "est_total_cu": round(total_cu, 3),
        "max_cu_budget": budget,
        "account_cu_balance": balance,
        "over_budget": over_budget,
        "rows": plan_rows,
    }


def _eval_text_case(model_id, case, port=8000):
    payload = json.dumps({
        "model": model_id,
        "messages": [{"role": "user", "content": case["prompt"]}],
        "temperature": case.get("temperature", 0.0),
        "seed": case.get("seed", 42),
    }).encode()
    req = urllib.request.Request(
        f"http://localhost:{port}/v1/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": "Bearer colab"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        body = r.read()
    parsed = json.loads(body.decode())
    text = parsed["choices"][0]["message"].get("content", "")
    return {"output_text": text, "output_sha256": _sha256_bytes(text.encode())}


def _eval_comfy_case(workflow_json, case, out_dir, port=8188):
    from colab.comfy import comfy_run
    res = comfy_run(
        workflow_path=workflow_json,
        prompt=case["prompt"],
        negative=case.get("negative"),
        image=case.get("input_image"),
        seed=case.get("seed", 42),
        out_dir=out_dir,
        port=port,
    ) or {}
    files = res.get("outputs", []) if isinstance(res, dict) else []
    first = files[0] if files else ""
    return {
        "output_file": first,
        "output_sha256": _sha256_file(first) if (first and os.path.isfile(first)) else "",
    }


def run_suite(suite, colab_mod, out_dir, account=None, assume_yes=False):
    """Execute batched evaluation grouped by model; always tears down GPU in finally."""
    plan = plan_suite(suite, colab_mod, account=account)
    if plan["over_budget"]:
        sys.exit(f"aborted: est {plan['est_total_cu']} CU exceeds max_cu_budget ({plan['max_cu_budget']} CU).")
    os.makedirs(out_dir, exist_ok=True)
    report_path = os.path.join(out_dir, "report.jsonl")
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    models = resolve_suite_models(suite)
    cases = suite.get("cases") or []
    modality = suite.get("modality", "image")
    port = int(suite.get("port") or (8000 if modality == "text" else 8188))
    results = []

    for m in models:
        repo = m["repo"]
        gpu = (suite.get("gpu") or m.get("recommended_gpu") or "L4").upper()
        sess = f"eval-{re.sub(r'[^a-zA-Z0-9_-]', '-', repo.split('/')[-1].lower())[:14]}"
        try:
            colab_mod.cmd_serve(argparse.Namespace(
                target=repo, session=sess, gpu=gpu, port=port, yes=assume_yes, account=account
            ))
            deadline = time.time() + 360
            while time.time() < deadline and colab_mod.probe_http_health(port) != "READY":
                time.sleep(5)
            for case in cases:
                t0 = time.time()
                rec = {
                    "run_id": run_id, "suite": suite.get("name", "unnamed"),
                    "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "model": repo, "base_model": m.get("base_model", ""),
                    "markers": m.get("markers", []), "license": m.get("license", "unknown"),
                    "gpu": gpu, "case_id": case["id"], "category": case.get("category", ""),
                    "seed": case.get("seed", 42), "status": "ok", "error": "",
                }
                try:
                    if modality == "text":
                        rec.update(_eval_text_case(repo, case, port=port))
                    else:
                        model_out = os.path.join(out_dir, repo.replace("/", "__"), case["id"])
                        os.makedirs(model_out, exist_ok=True)
                        rec.update(_eval_comfy_case(suite["workflow_json"], case, model_out, port=port))
                except Exception as e:
                    rec["status"] = "error"
                    rec["error"] = str(e)
                rec["latency_s"] = round(time.time() - t0, 2)
                results.append(rec)
                with open(report_path, "a") as f:
                    f.write(json.dumps(rec) + "\n")
        finally:
            colab_mod.cmd_down(argparse.Namespace(name=sess, all=False, idle=None, account=account))

    summary = {
        "run_id": run_id, "suite": suite.get("name", "unnamed"),
        "total": len(results),
        "ok": sum(1 for r in results if r["status"] == "ok"),
        "errors": sum(1 for r in results if r["status"] != "ok"),
        "report_jsonl": report_path,
    }
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2)
    return summary


def main(argv=None):
    from colab import colab as colab_mod
    p = argparse.ArgumentParser(prog="pixos colab suite",
                                description="Plan and run modular batched multi-modal eval suites.")
    sub = p.add_subparsers(dest="suite_cmd", required=True)

    pl = sub.add_parser("plan", help="Estimate time & CU cost before allocating GPUs.")
    pl.add_argument("suite_file", help="path to suite.json")
    pl.add_argument("-a", "--account", default=None)
    pl.add_argument("--json", action="store_true")

    rn = sub.add_parser("run", help="Execute batched suite and emit SHA256-verified report.jsonl.")
    rn.add_argument("suite_file", help="path to suite.json")
    rn.add_argument("--out", required=True, help="output report directory")
    rn.add_argument("-a", "--account", default=None)
    rn.add_argument("-y", "--yes", action="store_true")

    args = p.parse_args(argv)
    suite = load_suite(args.suite_file)
    acct = args.account or colab_mod.read_active_profile()
    if args.suite_cmd == "plan":
        res = plan_suite(suite, colab_mod, account=acct)
        if args.json:
            print(json.dumps(res, indent=2))
            return
        print(f"Suite: {res['suite']} ({res['modality']}) | {res['models']} models x {res['cases_per_model']} cases = {res['total_runs']} runs")
        print(f"Est. time: {res['est_total_s']//60}m{res['est_total_s']%60:02d}s | Est. cost: {res['est_total_cu']} CU (budget: {res['max_cu_budget']}, balance: {res['account_cu_balance']})")
        for r in res["rows"]:
            print(f"  - {r['repo']:<40} {r['gpu']:<5} {r['runtime']:<10} ~{r['est_s']}s  ~{r['est_cu']} CU  {','.join(r['markers'])}")
        if res["over_budget"]:
            sys.exit("WARNING: plan exceeds max_cu_budget.")
    else:
        summary = run_suite(suite, colab_mod, args.out, account=acct, assume_yes=args.yes)
        print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
