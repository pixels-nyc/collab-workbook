#!/usr/bin/env python3
"""test_rclone_bridge.py — headless rclone bridge (mocked which/run, zero network)."""
import importlib.util
import json
import os
import sys

import pytest

COMPUTE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(COMPUTE_DIR, ".."))


def _load(name="rclone_bridge"):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(COMPUTE_DIR, "rclone_bridge.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_check_detects_configured_remote(monkeypatch):
    B = _load("rb1")
    monkeypatch.setattr(B.shutil, "which", lambda b: "/usr/bin/rclone")

    class R:
        stdout = "gdrive:\nshare:\n"
    monkeypatch.setattr(B.subprocess, "run", lambda *a, **k: R())
    rep = B.check_rclone_remote("gdrive")
    assert rep == {"installed": True, "remote": "gdrive",
                   "configured": True, "remotes": ["gdrive", "share"]}


def test_check_no_binary():
    B = _load("rb2")
    import unittest.mock as _m
    with _m.patch.object(B.shutil, "which", return_value=None):
        rep = B.check_rclone_remote("gdrive")
    assert rep["installed"] is False and rep["configured"] is False


def test_archive_builds_expected_cmd(monkeypatch, tmp_path):
    B = _load("rb3")
    monkeypatch.setattr(B.shutil, "which", lambda b: "/usr/bin/rclone")
    seen = {}

    class R:
        returncode = 0
    def _run(cmd, **kw):
        seen["cmd"] = cmd
        return R()
    monkeypatch.setattr(B.subprocess, "run", _run)
    out = tmp_path / "outs"
    out.mkdir()
    res = B.archive_outputs_to_drive(str(out), dry_run=True)
    assert res["cmd"][:3] == ["/usr/bin/rclone", "copy", str(out)]
    assert res["dst"] == "gdrive:collab creative/outputs"
    assert "--transfers" in res["cmd"] and "8" in res["cmd"]
    assert "--fast-list" in res["cmd"] and "--dry-run" in res["cmd"]
    assert res["ok"] is True


def test_push_loras_dry_run_uses_ssh_host_and_quote(monkeypatch, tmp_path):
    B = _load("rb4")
    import types
    fake = types.ModuleType("colab.colab")
    fake._ssh_host = lambda session, account=None: "colab-vm-1"
    monkeypatch.setitem(sys.modules, "colab.colab", fake)
    monkeypatch.setitem(sys.modules, "colab", types.ModuleType("colab"))
    monkeypatch.setattr(B.shutil, "which",
                        lambda b: "/usr/bin/rsync" if b == "rsync" else None)
    res = B.sync_loras_to_vm("s1", str(tmp_path), vm_dir="/tmp/a b/loras",
                             dry_run=True)
    assert res["dry_run"] is True and res["host"] == "colab-vm-1"
    mkdir_cmd, sync_cmd = res["cmds"]
    assert mkdir_cmd[:2] == ["ssh", "colab-vm-1"]
    assert "'/tmp/a b/loras'" in mkdir_cmd[2]  # shlex.quote applied
    assert sync_cmd[0] == "rsync" and "--ignore-existing" in sync_cmd


def test_cli_drive_sync_check_json(monkeypatch):
    import importlib.util as _iu
    spec = _iu.spec_from_file_location(
        "cli_rb", os.path.join(COMPUTE_DIR, "cli.py"))
    C = importlib.util.module_from_spec(spec)
    sys.modules["compute.cli"] = C
    spec.loader.exec_module(C)
    monkeypatch.setattr(C, "_import_dotted",
                        lambda *a: _load("rb5"))
    import io
    from contextlib import redirect_stdout
    import unittest.mock as _m
    with _m.patch("shutil.which", return_value=None):
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert C.main(["drive-sync", "check"]) == 0
    rep = json.loads(buf.getvalue())
    assert rep["installed"] is False
