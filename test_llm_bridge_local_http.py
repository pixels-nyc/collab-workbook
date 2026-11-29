#!/usr/bin/env python3
"""0-CU real-loopback HTTP contract test for run_llm_server.py (<0.5s)."""
import http.server
import json
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from cli.src.colab.bridges import run_llm_server as LLM


class _MockOpenAIHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/v1/models":
            body = json.dumps({"data": [{"id": "Qwen/Qwen2.5-Coder-0.5B-Instruct"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path == "/v1/chat/completions":
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n).decode())
            assert payload["stream"] is False  # non-streaming contract
            assert payload["model"] == "Qwen/Qwen2.5-Coder-0.5B-Instruct"
            resp = {
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "get_file_size",
                                        "arguments": '{"path":"/etc/hosts"}'},
                        }],
                    }
                }],
                "usage": {"prompt_tokens": 24, "completion_tokens": 18},
            }
            body = json.dumps(resp).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


def test_real_loopback_wait_ready_and_probe(tmp_path, monkeypatch):
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # Poison proxy env vars to prove ProxyHandler({}) bypasses them!
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("https_proxy", "http://127.0.0.1:9")
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
        assert LLM.wait_ready(port, timeout=10) is True
        ttft_ms, tps, chars = LLM.smoke_probe(
            port, "hi", model="Qwen/Qwen2.5-Coder-0.5B-Instruct", timeout=10)
        assert ttft_ms >= 0 and tps >= 0 and chars > 0
    finally:
        srv.shutdown()
        t.join(timeout=5)
