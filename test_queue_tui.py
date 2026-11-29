#!/usr/bin/env python3
"""test_queue_tui.py — batch queues vs. warm services + hardened TUI.

Zero live TTY or network calls. queue_ctl state is isolated per-test
via the PIX_COLAB_DIR env var.
"""
import importlib.util
import json
import os
import sys
import tempfile

import pytest

COLAB_DIR = os.path.join(os.path.dirname(__file__))
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(COLAB_DIR, "..", ".."))


def _load(name, fname):
    sys.modules.pop(f"colab.{fname}", None)
    spec = importlib.util.spec_from_file_location(
        f"colab_{name}", os.path.join(COLAB_DIR, f"{fname}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def Q(tmp_path, monkeypatch):
    monkeypatch.setenv("PIX_COLAB_DIR", str(tmp_path))
    return _load("queue", "queue_ctl")


def _T(name="queue_tui"):
    return _load(name, "colab_tui")


class _FakeWin:
    def __init__(self, h, w, fail=False):
        self._h, self._w = h, w
        self.calls, self.fail = [], fail

    def getmaxyx(self):
        return (self._h, self._w)

    def addnstr(self, y, x, text, n, attr=0):
        import curses
        if self.fail:
            raise curses.error("boom")
        assert 0 <= y < self._h and 0 <= x < self._w - 1
        self.calls.append((y, x, text, n, attr))


def test_safe_addnstr_forms_and_guards():
    T = _T("tq1")
    w = _FakeWin(10, 20)
    T._safe_addnstr(w, 1, 1, "hello")
    T._safe_addnstr(w, 2, 1, "hello", 3)
    T._safe_addnstr(w, 3, 1, "hello", 3, 0)
    assert w.calls[0][:4] == (1, 1, "hello", 18)
    assert w.calls[1][:4] == (2, 1, "hello", 3)
    T._safe_addnstr(w, -1, 0, "neg-y")
    T._safe_addnstr(w, 0, 99, "oob-x")
    T._safe_addnstr(w, 9, 19, "bottom-right")
    T._safe_addnstr(_FakeWin(1, 1), 0, 0, "tiny")
    T._safe_addnstr(_FakeWin(10, 20, fail=True), 1, 1, "err")
    src = open(os.path.join(COLAB_DIR, "colab_tui.py")).read()
    assert "meas}{" not in src  # no double-tilde prefix in _draw


def test_classify_all_five_types(Q):
    assert Q.classify_file("a.psd") == "raster_layered"
    assert Q.classify_file("a.pcraft") == "raster_layered"
    assert Q.classify_file("a.ora") == "raster_layered"
    assert Q.classify_file("a.png") == "raster_flat"
    assert Q.classify_file("a.JPG") == "raster_flat"
    assert Q.classify_file("a.glb") == "mesh_3d"
    assert Q.classify_file("a.blend") == "mesh_3d"
    assert Q.classify_file("a.fbx") == "mesh_3d"
    assert Q.classify_file("a.mp4") == "video_clip"
    assert Q.classify_file("a.mov") == "video_clip"
    assert Q.classify_file("a.wav") == "audio_clip"
    assert Q.classify_file("a.ogg") == "audio_clip"
    assert Q.classify_file("a.txt") == "unknown"


def test_enqueue_plan_cancel(Q):
    i1 = Q.enqueue_item("/w/a.glb", "decimate", model="trellis")
    i2 = Q.enqueue_item("/w/b.glb", "decimate", model="trellis")
    i3 = Q.enqueue_item("/w/c.png", "grade", model="photoshop")
    assert i1["file_type"] == "mesh_3d" and i1["status"] == "queued"
    plan = Q.build_batch_plan()
    assert plan["cost_cu"] == 0
    groups = {(g["file_type"], g["model"]): g["count"]
              for g in plan["groups"]}
    assert groups == {("mesh_3d", "trellis"): 2,
                      ("raster_flat", "photoshop"): 1}
    assert Q.cancel_item(i1["id"]) is True
    assert Q.cancel_item("nope") is False
    assert Q.list_queue(status="queued")[0]["id"] == i2["id"]
    summary = Q.queue_summary()
    assert summary["per_type"]["mesh_3d"]["queued"] == 1
    assert Q.update_item_status(i2["id"], "done") is True
    assert Q.queue_summary()["per_type"]["mesh_3d"]["done"] == 1


def test_warm_service_leases(Q):
    Q.pin_service("inpaint-1", "inpaint", port=8188)
    Q.pin_service("llm-1", "llm", port=8000, max_cu=5.0)
    with pytest.raises(ValueError):
        Q.pin_service("x", "bogus")
    assert Q.is_protected("inpaint-1") is True
    assert Q.is_protected("missing") is False
    assert Q.touch_service("inpaint-1") is True
    assert Q.touch_service("missing") is False
    fast = Q.resolve_fast_lane("inpaint")
    assert fast["session"] == "inpaint-1" and fast["port"] == 8188
    assert Q.resolve_fast_lane("rig") is None
    assert Q.unpin_service("llm-1") is True
    assert Q.unpin_service("llm-1") is False
    assert Q.is_protected("llm-1") is False


def test_ipc_roundtrip_and_cleanup():
    T = _T("tq2")
    with tempfile.TemporaryDirectory() as d:
        os.environ["PIX_SOCKET_DIR"] = d
        try:
            q = []
            stop, thread, path = T._start_ipc_server(q)
            assert stop is not None and os.path.exists(path)
            import threading as _th, time as _t
            got = {}

            def _drain():
                req, box = q.pop(0)
                assert req["cmd"] == "feedback"
                box["reply"] = {"ok": True}

            def _client():
                got.update(T.tui_ctl_send({"cmd": "feedback", "msg": "hi",
                                           "kind": "ok"}))
            c = _th.Thread(target=_client)
            c.start()
            deadline = _t.time() + 5
            while not q and _t.time() < deadline:
                _t.sleep(0.02)
            assert q, "server never received the request"
            _drain()
            c.join(timeout=5)
            assert got == {"ok": True}
            stop.set()
            thread.join(timeout=5)
            if os.path.exists(path):
                os.unlink(path)
            assert not os.path.exists(path)
        finally:
            os.environ.pop("PIX_SOCKET_DIR", None)


def test_snapshot_has_services_queues_jobs():
    T = _T("tq3")

    class C:
        @staticmethod
        def _pix_store():
            return None

        @staticmethod
        def read_active_profile():
            return None

        PIX_COLAB_DIR = "/nonexistent-pixos-test-dir"

        @staticmethod
        def load_workflows():
            return {}

    snap = T.snapshot_state(C, "ALL", hub=None)
    for key in ("sessions", "services", "queues", "history", "jobs"):
        assert key in snap
    assert snap["accounts"][0] == "ALL"
    json.dumps(snap)


def _repo_json(rel):
    with open(os.path.join(REPO_ROOT, rel)) as f:
        return json.load(f)


def test_schemas_manifests_flows_parse_and_match_fields():
    for s in ("asset.v1", "app-capability.v1", "flow.v1", "queue-item.v1"):
        sch = _repo_json(f"config/schemas/{s}.schema.json")
        assert sch["$schema"].endswith("2020-12/schema")
    asset_required = set(
        _repo_json("config/schemas/asset.v1.schema.json")["required"])
    assert {"schema", "sha256", "path", "data_type", "mime", "bucket",
            "updated_at"} <= asset_required
    qi_required = set(
        _repo_json("config/schemas/queue-item.v1.schema.json")["required"])
    assert {"id", "path", "file_type", "op", "model", "prompt", "priority",
            "status", "created_at"} <= qi_required
    flow_required = set(
        _repo_json("config/schemas/flow.v1.schema.json")["required"])
    assert {"name", "input", "engine", "backend", "stages"} <= flow_required
    expected_ops = {
        "photocraft": {"extract_mask", "composite_layer", "grade", "batch",
                       "interactive_mask"},
        "artcraft": {"stage_3d", "pose_mannequin", "import_render",
                     "interactive_stage"},
        "blender": {"decimate_glb", "auto_rig", "retarget_anim",
                    "render_control_passes", "interactive_rig"},
        "comfy-ui": {"generate", "inpaint", "controlnet", "img2vid", "img23d"},
        "godot": {"export_engine", "headless_import"},
    }
    for app, ops in expected_ops.items():
        man = _repo_json(f"apps/{app}/manifest.json")
        for field in ("name", "binaries", "protocols", "input_types",
                      "output_types", "operations"):
            assert field in man, (app, field)
        assert ops <= set(man["operations"]), app
    for flow in ("inpaint-roundtrip", "rig-and-animate", "artcraft-to-video"):
        fl = _repo_json(f"pipelines/flows/{flow}.json")
        for field in ("name", "input", "engine", "backend", "stages"):
            assert field in fl, (flow, field)
        assert len(fl["stages"]) >= 1
        for st in fl["stages"]:
            for field in ("id", "runner", "op", "out"):
                assert field in st, (flow, st)


def test_sync_script_syntax():
    import subprocess as _sp
    p = os.path.join(REPO_ROOT, "scripts/sync-collab-workbook.sh")
    if not os.path.isfile(p):
        # Flat workbook snapshot: sync script lives upstream in pixos.
        return
    r = _sp.run(["bash", "-n", p])
    assert r.returncode == 0
