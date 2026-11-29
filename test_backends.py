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
