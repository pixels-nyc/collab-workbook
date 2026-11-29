"""Unit tests for run_llm_server bridge (mocked HTTP/subprocess, no GPU)."""
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent.parent))
from cli.src.colab.bridges import run_llm_server as LLM


def _args(**kw):
    d = dict(model="Qwen/Qwen2.5-Coder-7B-Instruct", engine="vllm", port=8000,
             host="127.0.0.1", max_model_len=8192, gpu_memory_utilization=0.9,
             gguf_file=None, ctx_size=8192, probe_prompt="hi", timeout=60,
             serve_forever=False, out="/tmp/o")
    d.update(kw)
    return type("A", (), d)()


def test_build_commands():
    v = LLM.build_vllm_cmd(_args(model="Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8"))
    assert v[:2] == ["vllm", "serve"]
    assert "--enable-auto-tool-choice" in v
    assert "qwen3_coder" in v
    v2 = LLM.build_vllm_cmd(_args(model="Qwen/Qwen2.5-Coder-7B-Instruct"))
    assert "hermes" in v2
    l = LLM.build_llama_cmd(_args(engine="llama-server", gguf_file="m.gguf"))
    assert l[0] == "llama-server" and "--ctx-size" in l
    assert LLM.tool_parser_for("x") == "hermes"


def test_wait_ready_poll(monkeypatch):
    calls = {"n": 0}

    def fake_get(url, timeout=10):
        calls["n"] += 1
        assert "/v1/models" in url
        if calls["n"] < 3:
            raise OSError("conn refused")
        return 200, '{"data": []}'
    monkeypatch.setattr(LLM, "_http_get", fake_get)
    monkeypatch.setattr(LLM.time, "sleep", lambda s: None)
    assert LLM.wait_ready(8000, timeout=60) is True
    assert calls["n"] == 3


def test_smoke_probe_metrics(monkeypatch):
    body = json.dumps({"choices": [{"message": {
        "content": "def f(): pass",
        "tool_calls": [{"function": {"name": "get_file"}}]}}]}).encode()

    class FakeResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return body

    captured = {}

    def fake_open(req, *a, **k):
        captured["payload"] = json.loads(req.data.decode())
        return FakeResp()

    class FakeOpener:
        def open(self, req, timeout=None):
            return fake_open(req, timeout=timeout)
    monkeypatch.setattr(LLM, "_no_proxy_opener", lambda *a, **k: FakeOpener())
    ttft, tps, chars = LLM.smoke_probe(8000, "hi", model="Qwen/M")
    assert ttft >= 0 and tps >= 0 and chars > 0
    assert captured["payload"]["model"] == "Qwen/M"
    assert captured["payload"]["stream"] is False


def test_report_format(tmp_path, monkeypatch):
    monkeypatch.setattr(LLM, "ensure_vllm", lambda: "vllm")
    monkeypatch.setattr(LLM.subprocess, "Popen",
                        lambda *a, **k: mock.Mock(pid=4242, poll=lambda: 0,
                                                 terminate=lambda: None))
    monkeypatch.setattr(LLM.os, "kill", lambda *a: None)
    monkeypatch.setattr(LLM, "wait_ready", lambda *a, **k: True)
    monkeypatch.setattr(LLM, "smoke_probe", lambda *a, **k: (120.0, 30.5, 42))
    a = _args(out=str(tmp_path))
    rep = LLM.run(a)
    assert rep["model_id"].startswith("Qwen/")
    assert set(rep["actual_timing"]) >= {"boot_s", "ttft_ms", "tok_per_s"}
    saved = json.loads((tmp_path / "run_report.json").read_text())
    assert saved["endpoint"].endswith("/v1")
