"""Unit tests for capsule_state emitter + popover syntax (no GTK/network)."""
import ast
import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "cli" / "src"))
sys.path.insert(0, str(Path(__file__).parent.parent))
import compute.capsule_state as CS


@pytest.fixture()
def fake_home(tmp_path, monkeypatch):
    colab = tmp_path / ".config" / "pix" / "colab"
    (colab / "default").mkdir(parents=True)
    (colab / "default" / "sessions.json").write_text(json.dumps([
        {"name": "coder", "gpu": "L4"},
    ]))
    (colab / "services.json").write_text(json.dumps([
        {"name": "coder", "mode": "interactive"},
    ]))
    (colab / "queues.jsonl").write_text(
        '{"file_type": "raster_layered"}\n{"file_type": "mesh_3d"}\n')
    jobs = colab / "jobs" / "job1"
    jobs.mkdir(parents=True)
    (jobs / "manifest.json").write_text(json.dumps({
        "job_id": "job1", "stages": [
            {"id": "concept", "status": "waiting_approval",
             "artifact": "/tmp/a.png"},
            {"id": "mesh", "status": "done", "artifact": "/tmp/b.glb"},
        ]}))
    monkeypatch.setenv("PIX_COLAB_DIR", str(colab))
    monkeypatch.setenv("REAL_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    return colab


def test_gate_class_counts_and_speed(fake_home):
    assert not hasattr(CS, "subprocess") and not hasattr(CS, "socket")
    t0 = time.monotonic()
    st = CS.collect_capsule_state()
    dt_ms = (time.monotonic() - t0) * 1000
    assert st["class"] == ["studio-capsule", "gate"]
    assert st["alt"] == "gate"
    assert st["counts"] == {"active_gpus": 1, "pinned": 1, "queued": 2,
                            "gates": 1, "candidates": 0,
                            "promoted_models": 0, "recent_evals": 0}
    assert st["burn_cu_hr"] == 2.0
    assert st["gates"][0]["job_id"] == "job1"
    assert "job1·concept" in st["tooltip"]
    assert dt_ms < 100


def test_idle_and_queued_classes(tmp_path, monkeypatch):
    colab = tmp_path / "c"
    colab.mkdir()
    monkeypatch.setenv("PIX_COLAB_DIR", str(colab))
    assert CS.collect_capsule_state()["class"] == ["studio-capsule", "idle"]
    (colab / "queues.jsonl").write_text('{"file_type": "video_clip"}\n')
    st = CS.collect_capsule_state()
    assert st["class"] == ["studio-capsule", "queued"]
    assert "0 CU" in st["text"]


def test_write_snapshot_atomic(tmp_path):
    dest = tmp_path / "sub" / "studio-capsule.json"
    out = CS.write_capsule_snapshot(str(dest))
    assert out == str(dest)
    data = json.loads(dest.read_text())
    assert "text" in data and "counts" in data
    assert not list(tmp_path.glob("*.tmp-*"))


def test_popover_syntax_and_actions():
    here = Path(__file__).parent.parent.parent.parent
    pop = here / "gtk" / "views" / "studio_capsule_popover.py"
    ast.parse(pop.read_text())
    sys.path.insert(0, str(here / "gtk" / "views"))
    import studio_capsule_popover as P
    assert P.load_snapshot("/nonexistent/x.json") == {}
    assert P.CapsulePopover({"counts": {}})._badge() == ("IDLE", "pill-idle")
    assert P.snapshot_default_path().endswith("studio-capsule.json")
