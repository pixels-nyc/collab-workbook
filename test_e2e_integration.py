#!/usr/bin/env python3
"""test_e2e_integration.py — full offline 3-agent E2E smoke test.

Zero live network/GPU/TTY. Catalog isolated via temp PIXOS_CATALOG_DB,
queues via temp PIX_COLAB_DIR, models via temp PIXOS_MODEL_DIRS.
Proves Agent 1 (queue/model/cli), Agent 2 (scaffold/catalog), and
Agent 3 (safety/eval/notebook) layers connect cleanly.
"""
import importlib.util
import json
import os
import sqlite3
import sys

import pytest

COMPUTE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, COMPUTE_DIR)
sys.path.insert(0, os.path.dirname(COMPUTE_DIR))  # cli/src for colab package


def _load_computed(name):
    spec = importlib.util.spec_from_file_location(
        f"e2e_{name}", os.path.join(COMPUTE_DIR, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"compute.{name}"] = mod
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PIX_COLAB_DIR", str(tmp_path / "colab"))
    monkeypatch.setenv("PIXOS_MODEL_DIRS", str(tmp_path / "models"))
    monkeypatch.setenv("PIXOS_CATALOG_DB", str(tmp_path / "catalog.db"))
    (tmp_path / "models").mkdir()
    mods = {}
    for name in ("queue_ctl", "model_mgr", "catalog_db", "eval_tracker",
                 "safety_classifier", "capsule_state", "cli"):
        mods[name] = _load_computed(name)
    try:
        mods["notebook_kit"] = _load_computed("notebook_kit")
    except FileNotFoundError:
        mods["notebook_kit"] = None
    try:
        import colab.scaffold as _sc
        mods["scaffold"] = _sc
    except ImportError:
        sys.path.insert(0, os.path.join(COMPUTE_DIR, "..", ".."))
        import colab.scaffold as _sc2
        mods["scaffold"] = _sc2
    return mods


def _db(env):
    return env["catalog_db"].connect_db(os.environ["PIXOS_CATALOG_DB"])


def _model_row(mid, **kw):
    row = {"id": mid, "source": "hf", "kind": "Checkpoint",
           "name": mid, "base_model": "", "library": "",
           "license": "apache-2.0", "sha256": "0" * 64,
           "trained_words": "", "downloads": 100, "likes": 5,
           "nsfw": 0, "poi": 0, "gated": 0, "url": "",
           "quant_format": "", "est_vram_gb": 8.0}
    row.update(kw)
    return row


def test_ingest_safety_lineage(env):
    cat, safety = env["catalog_db"], env["safety_classifier"]
    con = _db(env)
    cat.upsert_model(con, _model_row("base-1"))
    con.commit()
    cat.upsert_model(con, _model_row("abl-1", base_model="base-1",
                                     trained_words="abliterated uncensored"))
    con.commit()
    # Untagged GGUF child quant of the abliterated model.
    cat.upsert_model(con, _model_row("child-q", base_model="abl-1",
                                     quant_format="Q4_K_M"))
    con.execute("INSERT OR REPLACE INTO model_edges VALUES "
                "('child-q', 'abl-1', 'quant_of', 1.0, 0)")
    con.commit()
    cat.upsert_model(con, _model_row("real-person", poi=1))
    con.commit()
    n = safety.propagate_lineage_markers(con)
    con.commit()
    child = con.execute(
        "SELECT refusal_posture, safety_basis FROM models WHERE id='child-q'"
    ).fetchone()
    assert child["refusal_posture"] in ("abliterated", "uncensored"), child
    assert child["safety_basis"] == "inherited"
    names = [r["name"] if "name" in r.keys() else r[0]
             for r in cat.search_catalog(con)]
    assert "real-person" not in names
    assert n >= 1


def test_triage_and_promotion(env):
    cat, ev = env["catalog_db"], env["eval_tracker"]
    con = _db(env)
    cat.upsert_model(con, _model_row("fast-riser", downloads=99999,
                                     trained_words="abliterated"))
    con.commit()
    cands = ev.identify_deep_test_candidates(con)
    assert any(c["id"] == "fast-riser" if isinstance(c, dict)
               else c[0] == "fast-riser" for c in cands)
    res = ev.record_eval_outcome(con, "fast-riser", "flux_asset",
                                 "pass", user_rating=5)
    assert res["new_status"] == "promoted"
    active = ev.list_active_models(con)
    ids = [m["id"] if isinstance(m, dict) else m[0] for m in active]
    assert "fast-riser" in ids


def test_notebook_scaffolding(env, tmp_path):
    nk = env["notebook_kit"]
    if nk is None:
        pytest.skip("notebook_kit not merged yet")
    cat = env["catalog_db"]
    con = _db(env)
    cat.upsert_model(con, _model_row("flux-dev"))
    con.commit()
    for mode in ("on-demand", "batch"):
        out = tmp_path / f"nb-{mode}.ipynb"
        res = nk.scaffold_notebook("flux-dev", mode=mode,
                                   out_path=str(out),
                                   db_path=os.environ["PIXOS_CATALOG_DB"])
        nb = json.load(open(res["notebook_path"]))
        assert nb["nbformat"] == 4 and nb["nbformat_minor"] == 5
        assert "pixos" in nb["metadata"]
        auto = res["profile"].get("auto_unassign")
        if mode == "batch":
            assert auto is True
        else:
            assert auto is not True


def test_queue_vram_pack_warm_protection(env):
    qc, mm = env["queue_ctl"], env["model_mgr"]
    qc.enqueue_item("/w/a.glb", "decimate", model="trellis")
    qc.enqueue_item("/w/b.glb", "decimate", model="trellis")
    qc.pin_service("inpaint-1", "inpaint", port=8188)
    packed = mm.plan_vram_pack(qc.build_batch_plan(), gpu="L4")
    assert packed["model_loads"] == 1 and packed["total_items"] == 2
    dry = qc.flush_queue(dry_run=True)
    assert dry["dry_run"] is True and dry["cu_spent"] == 0.0
    assert qc.is_protected("inpaint-1") is True


def test_cross_app_workflow_validation(env):
    sc = env["scaffold"]
    for goal in ("inpaint-roundtrip", "rig-and-animate", "artcraft-to-video",
                 "unity-to-godot", "godot-promo-reel", "ai-icon-to-svg",
                 "llm-scad-to-godot", "ai-texture-to-pbr"):
        wf = sc.scaffold_workflow(goal, input_path="/tmp/in")
        assert wf and wf.get("stages"), goal
        for st in wf["stages"]:
            # Sink shapes vary by runner: op/out, media {bucket},
            # export {dest}. Require identity + a target of some kind.
            assert {"id", "runner"} <= set(st), (goal, st)
            assert ({"op", "out"} <= set(st) or "bucket" in st
                    or "dest" in st), (goal, st)


def test_unified_cli_doctor(env):
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = env["cli"].main(["doctor", "--json"])
    assert rc == 0
    rep = json.loads(buf.getvalue())
    for key in ("modules", "schemas", "apps"):
        assert key in rep
