#!/usr/bin/env python3
"""Active model lifecycle, cutting-edge/red deep-test triage & human eval tracker (stdlib)."""
import argparse
from datetime import datetime, timezone
import json
import os
import sys

from compute.catalog_db import DEFAULT_DB, connect_db, ingest_from_box

FAILURE_TAXONOMY = frozenset({
    "oom",                  # VRAM overflow on target GPU
    "slow_boot",            # unacceptable cold-boot / download latency
    "refusal_regression",   # abliterated/uncensored model still over-refuses benign test prompts
    "over_refusal",         # aligned model refuses benign game/creative prompts
    "policy_violation",     # unsafe / real-person likeness leak (triggers quarantine)
    "lora_bleed",           # LoRA overwhelms base prompt or corrupts composition
    "anatomy_collapse",     # broken limbs/hands/faces on character assets
    "style_drift",          # loses target art direction across seeds/stages
    "seam_break",           # tileable texture / inpaint boundary seam visible
    "temporal_flicker",     # I2V/video instability
    "mesh_nonmanifold",     # 3D GLB fails Blender decimate/rigging
})

VALID_OUTCOMES = frozenset({"pass", "partial", "fail", "blocked"})
VALID_STATUSES = frozenset({"discovered", "candidate", "testing", "promoted", "quarantined"})


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def import_and_triage(con, url, account=None, mark_candidate=True):
    """Import any HF/Civitai URL via box/sites/* and auto-flag for deep testing if cutting-edge or red/abliterated."""
    res = ingest_from_box(con, url=url, account=account)
    flagged = []
    rows = con.execute("""
        SELECT id, name, refusal_posture, content_tier, poi, eval_status
        FROM models WHERE updated_at >= datetime('now', '-5 seconds')
        ORDER BY updated_at DESC
    """).fetchall()
    if not rows:
        rows = con.execute("""
            SELECT id, name, refusal_posture, content_tier, poi, eval_status
            FROM models ORDER BY updated_at DESC LIMIT ?
        """, (max(1, res.get("models", 1)),)).fetchall()
    for r in rows:
        if r["poi"]:
            con.execute("UPDATE models SET eval_status='quarantined' WHERE id=?", (r["id"],))
            flagged.append({"id": r["id"], "status": "quarantined", "reason": "poi_blocked"})
        elif mark_candidate and (
            r["refusal_posture"] in ("abliterated", "uncensored")
            or r["content_tier"] == "red{nsfw}"
            or r["eval_status"] == "discovered"
        ):
            con.execute("UPDATE models SET eval_status='candidate' WHERE id=?", (r["id"],))
            flagged.append({"id": r["id"], "status": "candidate",
                            "posture": r["refusal_posture"], "tier": r["content_tier"]})
    con.commit()
    return {"ingested": res, "triaged": flagged}


def identify_deep_test_candidates(con, min_growth=5000, limit=25):
    """Surface untested cutting-edge (high growth_delta) and abliterated/red models needing deep evaluation."""
    rows = con.execute("""
        SELECT m.id, m.source, m.kind, m.name, m.base_model,
               m.refusal_posture, m.content_tier, m.safety_basis,
               m.quant_format, m.est_vram_gb, m.eval_status,
               m.downloads, (m.downloads - m.prev_downloads) AS growth_delta,
               COUNT(e.id) AS eval_count
        FROM models m
        LEFT JOIN model_evals e ON e.model_id = m.id
        WHERE m.poi = 0
          AND m.eval_status IN ('discovered', 'candidate', 'testing')
        GROUP BY m.id
        HAVING eval_count = 0
           AND (
               m.refusal_posture IN ('abliterated', 'uncensored')
               OR m.content_tier = 'red{nsfw}'
               OR (m.downloads - m.prev_downloads) >= ?
               OR m.eval_status = 'candidate'
           )
        ORDER BY
            CASE WHEN m.refusal_posture = 'abliterated' THEN 0
                 WHEN m.content_tier = 'red{nsfw}' THEN 1
                 ELSE 2 END,
            growth_delta DESC, m.downloads DESC
        LIMIT ?
    """, (int(min_growth), int(limit))).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        reasons = []
        if d["refusal_posture"] in ("abliterated", "uncensored"):
            reasons.append(f"posture:{d['refusal_posture']}")
        if d["content_tier"] == "red{nsfw}":
            reasons.append("tier:red{nsfw}")
        if (d["growth_delta"] or 0) >= min_growth:
            reasons.append(f"cutting_edge:+{d['growth_delta']}")
        if d["eval_status"] == "candidate":
            reasons.append("manual_candidate")
        d["triage_reasons"] = reasons
        out.append(d)
    return out


def record_eval_outcome(con, model_id, pipeline_name, outcome, *,
                        failure_modes=(), user_rating=None, user_notes="",
                        lora_ids=(), backend="colab", artifact_path="",
                        artifact_sha256=""):
    """Record a pipeline/safety test run + human feedback and update model lifecycle status."""
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"invalid outcome '{outcome}' (expected {sorted(VALID_OUTCOMES)})")
    bad_modes = [m for m in failure_modes if m not in FAILURE_TAXONOMY]
    if bad_modes:
        raise ValueError(f"unknown failure_modes {bad_modes}; valid: {sorted(FAILURE_TAXONOMY)}")
    if user_rating is not None and not (1 <= int(user_rating) <= 5):
        raise ValueError("user_rating must be 1..5")

    cur = con.execute("""
        INSERT INTO model_evals (
            model_id, lora_ids, pipeline_name, backend, outcome, failure_modes,
            user_rating, user_notes, artifact_path, artifact_sha256, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        model_id, json.dumps(list(lora_ids)), pipeline_name, backend, outcome,
        json.dumps(list(failure_modes)), user_rating, user_notes,
        artifact_path, artifact_sha256, _now(),
    ))

    # Automatic lifecycle transition based on empirical outcome + human rating
    new_status = None
    if outcome == "blocked" or "policy_violation" in failure_modes:
        new_status = "quarantined"
    elif outcome == "fail" and set(failure_modes) & {"oom", "anatomy_collapse", "mesh_nonmanifold"}:
        new_status = "quarantined"
    elif outcome == "pass" and (user_rating is None or int(user_rating) >= 4):
        new_status = "promoted"
    elif outcome in ("partial", "fail"):
        new_status = "testing"

    if new_status:
        con.execute("UPDATE models SET eval_status=? WHERE id=? AND poi=0", (new_status, model_id))
    con.commit()
    return {"eval_id": cur.lastrowid, "model_id": model_id,
            "outcome": outcome, "new_status": new_status}


def list_active_models(con, kind=None, posture=None, tier=None):
    """Return promoted active models (poi=0 enforced) ready for production/eval pipelines."""
    where = ["poi = 0", "eval_status = 'promoted'"]
    params = []
    if kind:
        where.append("lower(kind) = lower(?)"); params.append(kind)
    if posture:
        where.append("refusal_posture = ?"); params.append(posture)
    if tier:
        where.append("content_tier = ?"); params.append(tier)
    rows = con.execute(f"""
        SELECT id, source, kind, name, base_model, refusal_posture, content_tier,
               quant_format, est_vram_gb, eval_status, downloads, url
        FROM models WHERE {' AND '.join(where)} ORDER BY downloads DESC
    """, params).fetchall()
    return [dict(r) for r in rows]


def model_scorecard(con, model_id):
    """Aggregate pass rate, failure mode histogram, best LoRA stacks, and human notes."""
    model = con.execute("SELECT * FROM models WHERE id=?", (model_id,)).fetchone()
    if not model:
        raise KeyError(f"model not found: {model_id}")
    evals = [dict(r) for r in con.execute(
        "SELECT * FROM model_evals WHERE model_id=? ORDER BY id DESC", (model_id,)
    ).fetchall()]
    fail_hist = {}
    passes = 0
    ratings = []
    for e in evals:
        if e["outcome"] == "pass":
            passes += 1
        if e["user_rating"] is not None:
            ratings.append(e["user_rating"])
        for fm in json.loads(e["failure_modes"] or "[]"):
            fail_hist[fm] = fail_hist.get(fm, 0) + 1
    return {
        "model": dict(model),
        "total_evals": len(evals),
        "pass_rate": round(passes / len(evals), 2) if evals else None,
        "avg_rating": round(sum(ratings) / len(ratings), 2) if ratings else None,
        "failure_modes": fail_hist,
        "recent_evals": evals[:10],
    }


def main(argv=None):
    p = argparse.ArgumentParser(prog="pixos evals", description="Active model lifecycle & human eval tracker.")
    p.add_argument("--db", default=DEFAULT_DB)
    sub = p.add_subparsers(dest="cmd", required=True)

    im = sub.add_parser("import", help="Import HF/Civitai URL via box/sites/* and auto-triage for testing.")
    im.add_argument("url")

    tr = sub.add_parser("candidates", help="List cutting-edge & abliterated/red models needing deep testing.")
    tr.add_argument("--min-growth", type=int, default=5000)
    tr.add_argument("--limit", type=int, default=25)

    rc = sub.add_parser("record", help="Record pipeline/safety eval outcome, failure modes, and human notes.")
    rc.add_argument("model_id")
    rc.add_argument("--pipeline", required=True)
    rc.add_argument("--outcome", required=True, choices=sorted(VALID_OUTCOMES))
    rc.add_argument("--fail", dest="failure_modes", action="append", default=[])
    rc.add_argument("--rating", type=int, default=None)
    rc.add_argument("--notes", default="")
    rc.add_argument("--lora", action="append", default=[])
    rc.add_argument("--backend", default="colab")
    rc.add_argument("--artifact", default="")

    ac = sub.add_parser("active", help="List promoted active models ready for pipelines.")
    ac.add_argument("--kind", default=None)
    ac.add_argument("--posture", default=None)
    ac.add_argument("--tier", default=None)

    sc = sub.add_parser("scorecard", help="Show pass rate, failure histogram, and user notes for a model.")
    sc.add_argument("model_id")

    a = p.parse_args(argv)
    con = connect_db(a.db)
    if a.cmd == "import":
        print(json.dumps(import_and_triage(con, a.url), indent=2))
    elif a.cmd == "candidates":
        print(json.dumps(identify_deep_test_candidates(con, a.min_growth, a.limit), indent=2))
    elif a.cmd == "record":
        print(json.dumps(record_eval_outcome(
            con, a.model_id, a.pipeline, a.outcome, failure_modes=a.failure_modes,
            user_rating=a.rating, user_notes=a.notes, lora_ids=a.lora,
            backend=a.backend, artifact_path=a.artifact,
        ), indent=2))
    elif a.cmd == "active":
        print(json.dumps(list_active_models(con, a.kind, a.posture, a.tier), indent=2))
    elif a.cmd == "scorecard":
        print(json.dumps(model_scorecard(con, a.model_id), indent=2))


if __name__ == "__main__":
    main()
