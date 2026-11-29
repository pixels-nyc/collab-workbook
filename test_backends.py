"""Mocked tests for backends.py (no network)."""
import io
import json
import sys
import types
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.backends as b


def test_spec_parsing():
    assert b.parse_backend_spec("local") == ("local", "")
    assert b.parse_backend_spec("fleet:gpu1") == ("fleet", "gpu1")
    assert b.parse_backend_spec("colab:acct2") == ("colab", "acct2")
    assert b.parse_backend_spec("ssh:root@1.2.3.4:22022") == (
        "ssh", "root@1.2.3.4:22022")
    with pytest.raises(SystemExit):
        b.parse_backend_spec("bogus:x")


def test_runpod_status_normalization(monkeypatch):
    monkeypatch.setenv("RUNPOD_API_KEY", "k")
    payload = {"data": {"myself": {"pods": [
        {"id": "abc123", "name": "gpu1", "desiredStatus": "RUNNING",
         "costPerHr": 0.69}]}}}
    class FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(payload).encode()
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=30: FakeResp())
    orig_loads = json.load
    monkeypatch.setattr(json, "load", lambda fp: payload)
    st = b.backend_status("runpod")
    assert st["active"] is True
    assert st["pods"][0]["cost_rate"] == "$0.69/hr"
    assert st["pods"][0]["endpoint"] == \
        "https://abc123-8188.proxy.runpod.net"


def test_fleet_forward_ssh_cmd(monkeypatch):
    cmds = []
    class P:  # noqa: D401
        pass
    monkeypatch.setattr(b.subprocess, "Popen",
                        lambda cmd, **kw: (cmds.append(cmd), P())[1])
    url = b.backend_forward("fleet:gpu1", "x", 8188, 8188)
    assert url == "http://localhost:8188"
    flat = " ".join(cmds[0])
    assert "gpu1" in flat and "-L" in flat and "8188:localhost:8188" in flat


def test_runpod_stop_mutation_no_key_leak(monkeypatch, capsys):
    monkeypatch.setenv("RUNPOD_API_KEY", "sekret")
    seen = {}
    class FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
    def fake_urlopen(req, timeout=30):
        seen["body"] = req.data.decode()
        seen["headers"] = dict(req.header_items())
        return FakeResp()
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(json, "load", lambda fp: {})
    assert b.backend_stop("runpod", "podid1") is True
    assert "podStop" in seen["body"]
    out = capsys.readouterr().out + capsys.readouterr().out
    assert "sekret" not in out
    assert "sekret" not in seen["body"]


def test_local_stop_noop():
    assert b.backend_stop("local", "anything") is False


def test_ssh_forward_skips_when_port_open(monkeypatch):
    import unittest.mock as _m
    monkeypatch.setattr(b, "_port_open", lambda *a, **k: True)
    monkeypatch.setattr(b.subprocess, "Popen",
                        _m.Mock(side_effect=AssertionError("spawned")))
    assert b._ssh_forward("host", 8188, 8188) is None


def test_ssh_target_port_parsing(monkeypatch):
    seen = {}

    class FakeProc:
        pass

    def fake_popen(cmd, **k):
        seen["cmd"] = cmd
        return FakeProc()
    monkeypatch.setattr(b.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(b, "_port_open", lambda *a, **k: False)
    b.backend_forward("ssh:user@host:2222", "comfyui", 8188, 8188)
    assert "-p" in seen["cmd"] and "2222" in seen["cmd"]
    assert seen["cmd"][-1] == "user@host"


def test_split_ssh_target_parsing():
    assert b._split_ssh_target("user@host:2222") == ("user@host", "2222")
    assert b._split_ssh_target("user@host") == ("user@host", None)
    assert b._split_ssh_target("host:22") == ("host", "22")


def test_auto_backend_local_when_open(monkeypatch):
    monkeypatch.setattr(b, "_port_open", lambda *a, **k: True)
    assert b.backend_forward("auto", "comfyui", 8188) == "http://localhost:8188"


def test_auto_backend_falls_back_to_colab(monkeypatch):
    import unittest.mock as _m
    monkeypatch.setattr(b, "_port_open", lambda *a, **k: False)
    monkeypatch.setattr(b, "_load_colab",
                        lambda: _m.Mock(_ssh_host=lambda *a: "colab-host"))
    monkeypatch.setattr(b, "_ssh_forward", lambda *a, **k: None)
    assert b.backend_forward("auto", "comfyui", 8188) == "http://localhost:8188"
