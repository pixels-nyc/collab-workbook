"""Unit tests for Colab Tailscale fleet sharing -- fully mocked, no network."""
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import colab.colab as C
from colab import tailscale_share as TS


@pytest.fixture(autouse=True)
def clean_tokens():
    TS._SESSION_TOKENS.clear()
    yield
    TS._SESSION_TOKENS.clear()


def test_parser_has_expose_tailscale_flag():
    p = C.build_parser()
    args = p.parse_args(["serve", "qwen-coder", "--expose-tailscale"])
    assert args.expose_tailscale is True
    args2 = p.parse_args(["serve", "qwen-coder"])
    assert args2.expose_tailscale is False
    up = p.parse_args(["up", "coder", "--expose-tailscale"])
    assert up.expose_tailscale is True


def test_expose_port_parses_and_spawns(monkeypatch):
    monkeypatch.setattr(TS, "tailscale_available", lambda: True)
    with mock.patch("subprocess.run") as run:
        run.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
        info = TS.expose_port(8000, "coder")
    assert info["endpoint"] == "http://coder.ts.net:8000"
    cmd = run.call_args[0][0]
    assert cmd[:2] == ["tailscale", "serve"]
    assert "127.0.0.1:8000" in cmd


def test_expose_port_missing_binary(monkeypatch):
    monkeypatch.setattr(TS, "tailscale_available", lambda: False)
    with pytest.raises(RuntimeError, match="tailscale binary"):
        TS.expose_port(8000, "coder")


def test_bearer_lifecycle_and_rejections():
    ep = "http://coder.ts.net:8000"
    token = TS.register_session_token(ep)
    assert token and len(token) >= 32
    assert TS.check_request({"Authorization": f"Bearer {token}"}, ep)[0] == 200
    # case-insensitive header name
    assert TS.check_request({"authorization": f"Bearer {token}"}, ep)[0] == 200
    assert TS.check_request({"Authorization": "Bearer wrong"}, ep)[0] == 401
    assert TS.check_request({}, ep)[0] == 401
    assert TS.check_request({"Authorization": "Token abc"}, ep)[0] == 401
    assert TS.check_request({"Authorization": f"Bearer {token}"}, "unknown")[0] == 401


def test_token_preview_redacts():
    token = TS.register_session_token("http://x.ts.net:1")
    preview = TS.token_preview(token)
    assert token not in preview
    assert preview.endswith("...")


def test_serve_hook_exposes_only_when_flagged(monkeypatch):
    calls = {}

    def fake_expose(port, session=None):
        calls["port"] = port
        return {"endpoint": f"http://{session}.ts.net:{port}"}

    monkeypatch.setattr("colab.tailscale_share.expose_port", fake_expose)
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setattr(C, "_resolve_account", lambda a: None)
    monkeypatch.setattr(C, "_account_env", lambda a: {})
    monkeypatch.setattr(C, "load_workflows", lambda: {})
    monkeypatch.setattr(C, "_hf_model_meta_stdlib",
                        lambda r: {"pipeline": "text-generation", "gpu": "A100"})
    monkeypatch.setattr(C, "_load_sessions", lambda a: [])
    monkeypatch.setattr(C, "burn_gate", lambda *a, **k: None)
    monkeypatch.setattr(C, "cmd_up", lambda a: None)
    monkeypatch.setattr(C, "_run", lambda *a, **k: None)
    monkeypatch.setattr(C, "start_detached_tunnel", lambda *a, **k: None)
    monkeypatch.setattr(C, "start_watchdog", lambda *a, **k: None)
    import colab.telemetry as T
    monkeypatch.setattr(T, "record_boot", lambda *a, **k: None)

    args = SimpleNamespace(target="org/model", session="coder", gpu="A100",
                           port=8000, yes=True, idle_stop=None, ttl=None,
                           expose_tailscale=True, account=None)
    C.cmd_serve(args)
    assert calls["port"] == 8000
    assert TS._SESSION_TOKENS  # token stored

    TS._SESSION_TOKENS.clear()
    args2 = SimpleNamespace(target="org/model", session="coder", gpu="A100",
                            port=8000, yes=True, idle_stop=None, ttl=None,
                            expose_tailscale=False, account=None)
    C.cmd_serve(args2)
    assert not calls or TS._SESSION_TOKENS == {}
