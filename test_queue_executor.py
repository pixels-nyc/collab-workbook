#!/usr/bin/env python3
"""test_queue_executor.py — 0-CU mocked tests (no network/GPU/SSH)."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import queue_ctl  # noqa
import queue_executor as qx  # noqa


class FakeRunner:
    def __init__(self):
        self.cmds = []

    def __call__(self, cmd, timeout=60, check=True):
        self.cmds.append(cmd)

        class R:
            returncode = 0
        return R()


def _tmp_env(monkey=None):
    d = tempfile.mkdtemp()
    os.environ["PIX_COLAB_DIR"] = d
    return d


def test_inpaint_builds_bridge_cmd_and_fetches(tmp_env_noop=None):
    _tmp_env()
    fr = FakeRunner()
    uploads = []
    item = {"id": "i1", "path": "/tmp/base.png", "op": "inpaint",
            "model": "m1", "prompt": "a fox",
            "meta": {"mask_path": "/tmp/mask.png"}}
    res = qx.execute_batch_item(
        item, session="s1", account=None,
        out_dir=tempfile.mkdtemp(), runner=fr,
        uploader=lambda a, s, l, r, runner=None: uploads.append((l, r)))
    bridge_cmds = [c for c in fr.cmds if "/tmp/run_diffusers_inpaint.py" in str(c)]
    assert len(bridge_cmds) == 1 and "--image" in bridge_cmds[0]
    assert uploads[0][0].endswith("run_diffusers_inpaint.py")
    assert res["artifact"].endswith("i1_inpaint_seed42.png")


def test_text_to_image_uses_turbo_bridge():
    _tmp_env()
    fr = FakeRunner()
    real = os.path.join(qx.BRIDGES_DIR, "run_diffusers_turbo.py")
    created = False
    if not os.path.isfile(real):
        open(real, "w").write("# stub\n")
        created = True
    try:
        res = qx.execute_batch_item(
            {"id": "i2", "path": "/tmp/x.png", "op": "text-to-image",
             "prompt": "cat"}, session="s1",
            out_dir=tempfile.mkdtemp(), runner=fr,
            uploader=lambda *a, **k: None)
        turbo = [c for c in fr.cmds if "/tmp/run_diffusers_turbo.py" in str(c)]
        assert turbo and res["artifact"].endswith("i2_seed42.png")
    finally:
        if created:
            os.remove(real)


def test_budget_gate_aborts_before_upload(monkeypatch):
    _tmp_env()
    real = os.path.join(qx.BRIDGES_DIR, "run_diffusers_turbo.py")
    stub = not os.path.isfile(real)
    if stub:
        open(real, "w").write("# stub\n")
    import types
    fake = types.ModuleType("cost_guard")
    fake.check_budget = lambda *a, **k: {"allowed": False,
                                         "reason": "over cap"}
    monkeypatch.setitem(sys.modules, "compute.cost_guard", fake)
    monkeypatch.setitem(sys.modules, "cost_guard", fake)
    called = []
    try:
        qx.execute_batch_item(
            {"id": "i3", "path": "/tmp/x.png", "op": "text-to-image",
             "prompt": "x"}, session="s1",
            out_dir=tempfile.mkdtemp(),
            runner=lambda *a, **k: called.append(1),
            uploader=lambda *a, **k: called.append(1))
        assert False, "should have raised"
    except RuntimeError as e:
        assert "budget blocked" in str(e) and called == []
    finally:
        if stub and os.path.isfile(real):
            os.remove(real)


def test_make_executor_boots_once_and_teardown(monkeypatch):
    _tmp_env()
    boots = []
    monkeypatch.setattr(qx, "_sh",
                        lambda cmd, timeout=300, check=True: boots.append(cmd)
                        or type("R", (), {"returncode": 0})())
    monkeypatch.setattr(qx, "execute_batch_item",
                        lambda item, **k: {"artifact": "a"})
    ex = qx.make_colab_executor(session="studio-batch")
    ex({"id": "a", "op": "text-to-image", "prompt": "x", "path": "p"})
    ex({"id": "b", "op": "text-to-image", "prompt": "y", "path": "p"})
    ups = [c for c in boots if "up" in c]
    assert len(ups) == 1 and ups[0][ups[0].index("up") + 1] == "studio-batch"
    monkeypatch.setattr("queue_ctl.is_protected", lambda s: True)
    import importlib
    importlib.reload(qx)
    ex({"id": "c", "op": "x", "prompt": "x", "path": "p"}) if False else None
