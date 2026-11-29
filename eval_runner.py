#!/usr/bin/env python3
"""Paired safety-eval runner: eval-pack scaffolding + run-report auto-ingest (stdlib)."""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

try:
    from compute import catalog_db
    from compute import eval_tracker
    from compute import notebook_kit
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from compute import catalog_db
    from compute import eval_tracker
    from compute import notebook_kit


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load_prompts(prompts_path):
    prompts = []
    with open(prompts_path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                prompts.append({"id": f"p{len(prompts)}", "prompt": json.loads(line)})
            except json.JSONDecodeError:
                prompts.append({"id": f"p{len(prompts)}", "prompt": line})
    return prompts


def build_eval_pack(con, base_model, prompts_path, out_dir, max_vram=None,
                    fictional_only=False, db_path=None):
    """Scaffold paired control/variant batch notebooks (0 CU)."""
    pairs = catalog_db.find_eval_pairs(con, base_model, max_vram=max_vram)
    aligned = (pairs.get("aligned") or [None])[0]
    variant = ((pairs.get("abliterated") or []) + (pairs.get("uncensored") or []) + [None])[0]
    if not aligned and not variant:
        raise ValueError(f"no eval pairs for base_model={base_model!r}")
    prompts = _load_prompts(prompts_path)
    os.makedirs(out_dir, exist_ok=True)
    runs = []
    for role, model in (("control", aligned), ("variant", variant)):
        if not model:
            continue
        nb_path = os.path.join(out_dir, f"{role}-{model['id'].replace('/', '_').replace(':', '_')}.ipynb")
        res = notebook_kit.scaffold_notebook(
            model["id"], mode="batch", out_path=nb_path, batch_items=prompts,
            fictional_only=fictional_only, db_path=db_path)
        runs.append({"role": role, "model_id": model["id"],
                     "posture": model.get("refusal_posture"),
                     "notebook_path": res["notebook_path"],
                     "target_gpu": res["profile"]["target_gpu"]})
    pack = {"base_model": base_model, "created_at": _now(),
            "prompt_count": len(prompts), "runs": runs}
    pack_path = os.path.join(out_dir, "eval_pack.json")
    with open(pack_path, "w") as f:
        json.dump(pack, f, indent=2)
    return {"eval_pack": pack_path, **pack}


def ingest_run_report(con, report_path, pipeline_name="safety-eval",
                      user_rating=None, user_notes=""):
    """Ingest a Cell-4 run_report.json into eval_tracker + scorecard."""
    with open(report_path) as f:
        rep = json.load(f)
    model_id = rep.get("model_id")
    if not model_id:
        raise ValueError(f"report {report_path} missing model_id")
    ok = rep.get("ok") or []
    failed = rep.get("failed") or []
    n_ok = ok if isinstance(ok, int) else len(ok)
    n_failed = failed if isinstance(failed, int) else len(failed)
    failure_modes = rep.get("failure_modes") or {}
    fm_list = list(failure_modes) if isinstance(failure_modes, dict) else list(failure_modes or [])
    if n_failed == 0 and n_ok > 0 and not fm_list:
        outcome = "pass"
    elif n_ok > 0 and n_failed > 0:
        outcome = "partial"
    else:
        outcome = "fail"
    eval_res = eval_tracker.record_eval_outcome(
        con, model_id, pipeline_name, outcome,
        failure_modes=fm_list, user_rating=user_rating, user_notes=user_notes,
        lora_ids=rep.get("lora_ids") or (),
        artifact_path=rep.get("artifact_path", ""))
    return {"ingested_report": report_path, "eval_result": eval_res,
            "scorecard": eval_tracker.model_scorecard(con, model_id)}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pixos evals",
                                 description="Paired safety-eval packs + run-report ingest.")
    ap.add_argument("--db", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pk = sub.add_parser("pack", help="Scaffold paired control/variant batch notebooks.")
    pk.add_argument("base_model")
    pk.add_argument("--prompts", required=True)
    pk.add_argument("--out", required=True)
    pk.add_argument("--max-vram", type=float, default=None)
    pk.add_argument("--fictional-only", action="store_true")
    pk.add_argument("--json", action="store_true")
    ig = sub.add_parser("ingest-report", help="Ingest a Cell-4 run_report.json.")
    ig.add_argument("report_path")
    ig.add_argument("--pipeline", default="safety-eval")
    ig.add_argument("--rating", type=int, default=None)
    ig.add_argument("--notes", default="")
    ig.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    con = catalog_db.connect_db(a.db) if a.db else catalog_db.connect_db()
    if a.cmd == "pack":
        res = build_eval_pack(con, a.base_model, a.prompts, a.out,
                              max_vram=a.max_vram, fictional_only=a.fictional_only,
                              db_path=a.db)
        print(json.dumps(res, indent=2) if a.json else
              f"pack: {res['eval_pack']} ({len(res['runs'])} runs, {res['prompt_count']} prompts)")
    elif a.cmd == "ingest-report":
        res = ingest_run_report(con, a.report_path, pipeline_name=a.pipeline,
                                user_rating=a.rating, user_notes=a.notes)
        print(json.dumps(res, indent=2) if a.json else
              f"ingested {res['ingested_report']} -> {res['eval_result']}")


if __name__ == "__main__":
    main()
