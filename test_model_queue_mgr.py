#!/usr/bin/env python3
"""test_model_queue_mgr.py — weight lifecycle + queue executor + TUI controls.

Zero live GPU/network/TTY. State isolated per-test via PIX_COLAB_DIR and
PIXOS_MODEL_DIRS env vars.
"""
import ast
import importlib.util
import json
import os
import sys

import pytest

COLAB_DIR = os.path.join(os.path.dirname(__file__))
sys.path.insert(0, os.path.join(COLAB_DIR, "..", ".."))


def _load_compute(name):
    spec = importlib.util.spec_from_file_location(
        f"compute_{name}", os.path.join(COLAB_DIR, "..", "compute",
                                        f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"compute.{name}"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def mods(tmp_path, monkeypatch):
    monkeypatch.setenv("PIX_COLAB_DIR", str(tmp_path / "colab"))
    monkeypatch.setenv("PIXOS_MODEL_DIRS", str(tmp_path / "models"))
    (tmp_path / "models").mkdir(parents=True)
    qc = _load_compute("queue_ctl")
    sys.modules["compute.queue_ctl"] = qc
    sys.modules["queue_ctl"] = qc
    mm = _load_compute("model_mgr")
    sys.modules["compute.model_mgr"] = mm
    sys.modules["model_mgr"] = mm
    return qc, mm


def _write_weight(d, name, gb=0.001):
    p = d / name
    p.write_bytes(b"\0" * int(gb * 1e6))
    return str(p)


def test_scan_weights_locks(mods, tmp_path):
    qc, mm = mods
    mdir = tmp_path / "models"
    w1 = _write_weight(mdir, "flux-inpaint.safetensors")
    w2 = _write_weight(mdir, "freemodel.gguf")
    qc.enqueue_item("/w/a.png", "grade", model="flux-inpaint")
    qc.pin_service("llm-1", "llm")
    rows = {r["path"]: r for r in mm.scan_weights()}
    assert rows[w1]["locked_by"] is not None
    assert rows[w2]["locked_by"] is None
    assert rows[w1]["format"] == "safetensors"


def test_plan_vram_pack_grouping_and_oom(mods):
    qc, mm = mods
    qc.enqueue_item("/w/a.glb", "decimate", model="flux")
    qc.enqueue_item("/w/b.glb", "decimate", model="flux")
    qc.enqueue_item("/w/c.glb", "decimate", model="trellis")
    packed = mm.plan_vram_pack(qc.build_batch_plan(), gpu="L4")
    assert packed["model_loads"] == 2
    assert packed["total_items"] == 3
    mm.MODEL_VRAM_HINTS["zqx-huge-48gb"] = 48.0
    big = mm.plan_vram_pack(
        {"groups": [{"model": "zqx-huge-48gb", "file_type": "mesh_3d",
                     "count": 1, "item_ids": []}]}, gpu="T4")
    assert big["groups"][0]["oom_risk"] is True
    assert big["warnings"]
    del mm.MODEL_VRAM_HINTS["zqx-huge-48gb"]


def test_prune_never_touches_locked(mods, tmp_path):
    qc, mm = mods
    mdir = tmp_path / "models"
    w1 = _write_weight(mdir, "old-free.gguf")
    w2 = _write_weight(mdir, "queued-model.safetensors")
    os.utime(w1, (1, 1))
    qc.enqueue_item("/w/q.glb", "decimate", model="queued-model")
    res = mm.prune_candidates(max_total_gb=0.0, apply=False)
    assert w2 not in res["candidates"]
    assert res["candidates"] == [w1]
    assert os.path.isfile(w1) and os.path.isfile(w2)  # dry-run: no deletes
    assert res["locked_kept"] >= 1


def test_flush_executor_order_and_max_cu(mods):
    qc, mm = mods
    qc.enqueue_item("/w/a.glb", "decimate", model="zzz-model")
    qc.enqueue_item("/w/b.glb", "decimate", model="aaa-model")
    qc.enqueue_item("/w/c.glb", "decimate", model="aaa-model")
    seen = []
    res = qc.flush_queue(executor=lambda it: seen.append(it["model"]))
    models = [i["model"] for i in qc.list_queue(status="done")]
    assert seen[:2] == ["aaa-model", "aaa-model"]  # packed: biggest group first
    assert res["cu_spent"] == pytest.approx(1.5)
    # max_cu cap stops cleanly (pass executor: without one the merged
    # flush builds a real colab executor, which must not boot GPUs in tests)
    qc.enqueue_item("/w/d.glb", "decimate", model="m1")
    qc.enqueue_item("/w/e.glb", "decimate", model="m2")
    res2 = qc.flush_queue(executor=lambda it: seen.append(it["model"]),
                          max_cu=0.5)
    assert res2["stopped"] == "max_cu"
    assert len(res2["done"]) == 1


def test_flush_skips_protected_on_autodown(mods):
    qc, mm = mods
    qc.pin_service("inpaint-1", "inpaint", port=8188)
    qc.enqueue_item("/w/a.png", "grade", model="m")
    res = qc.flush_queue()
    assert "inpaint-1" in res["protected_skipped"]
    assert qc.is_protected("inpaint-1") is True


def test_reap_only_expired(mods):
    qc, mm = mods
    qc.pin_service("active-1", "llm", idle_min=60)
    qc.pin_service("stale-1", "rig", idle_min=0)
    import time as _t
    _t.sleep(0.05)
    dry = qc.reap_expired_services(dry_run=True)
    assert "stale-1" in dry["reaped"] and "active-1" in dry["kept_protected"]
    assert qc.is_protected("stale-1") is False  # already expired
    real = qc.reap_expired_services(dry_run=False)
    assert "stale-1" in real["reaped"]
    assert qc.is_protected("active-1") is True


def test_tui_ast_and_safe_addnstr():
    src = open(os.path.join(COLAB_DIR, "colab_tui.py")).read()
    ast.parse(src)  # syntax check
    assert "meas}{" not in src
    assert "reap_expired" in src and "ord(\"W\")" in src
    assert 'ord("X")' in src
