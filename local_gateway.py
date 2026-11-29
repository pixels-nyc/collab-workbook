"""Resilient local OpenAI-compatible gateway for Pi, Pi Durable, and OpenCode.

Listens permanently on 127.0.0.1:8000 and proxies /v1/models and
/v1/chat/completions across an ordered upstream list (active Colab ControlMaster
tunnel(s) + optional Free API fallback). If the active upstream drops or returns
5xx/429, it fails over transparently and updates pixelbar Dynamic Island.
100% Python stdlib.
"""
from __future__ import annotations

import argparse
import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from colab.account_scope import doctor_accounts
from colab.service_runner import no_proxy_opener
from compute.island_telemetry import IslandEvent, IslandPublisher


@dataclass
class Upstream:
    name: str
    base_url: str  # e.g. "http://127.0.0.1:18000" or "https://api.groq.com/openai"
    api_key: str = ""
    model_override: str = ""
    healthy: bool = True
    last_error: str = ""


class LocalComputeGateway:
    """Sticky-endpoint reverse proxy with automatic upstream failover."""

    def __init__(
        self,
        upstreams: list[Upstream],
        *,
        host: str = "127.0.0.1",
        port: int = 8000,
        pix_dir: Optional[Path] = None,
        publisher: Optional[IslandPublisher] = None,
        on_failover: Optional[Callable[[Upstream, str], None]] = None,
        req_timeout_s: float = 120.0,
    ):
        if not upstreams:
            raise ValueError("LocalComputeGateway requires at least one Upstream")
        self.upstreams = list(upstreams)
        self.host = host
        self.port = port
        self._pix_dir = pix_dir or (Path.home() / ".config" / "pix")
        self._publisher = publisher
        self._on_failover = on_failover
        self._req_timeout_s = req_timeout_s
        self._opener = no_proxy_opener()
        self._lock = threading.Lock()
        self._active_idx = 0
        self.failover_count = 0
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def _emit_island(self, phase: str, detail: str) -> None:
        if self._publisher is None:
            return
        cur = self.upstreams[self._active_idx]
        self._publisher.publish(
            IslandEvent(job_id="gateway", ai_type="llm", phase=phase, model=cur.name, detail=detail),
            force=True,
        )

    def health_snapshot(self) -> dict[str, Any]:
        colab_doc = doctor_accounts(pix_dir=self._pix_dir, hydrate=False)
        with self._lock:
            active = self.upstreams[self._active_idx]
            ups = [
                {"name": u.name, "base_url": u.base_url, "healthy": u.healthy, "last_error": u.last_error}
                for u in self.upstreams
            ]
        return {
            "ok": True,
            "active_upstream": active.name,
            "failover_count": self.failover_count,
            "colab_accounts_total": len(colab_doc["accounts"]),
            "colab_accounts_eligible": colab_doc["eligible_count"],
            "upstreams": ups,
        }

    def forward(self, method: str, path: str, body: Optional[bytes], content_type: str = "application/json") -> tuple[int, str, bytes]:
        with self._lock:
            order = list(range(self._active_idx, len(self.upstreams))) + list(range(0, self._active_idx))

        errors: list[str] = []
        for idx in order:
            up = self.upstreams[idx]
            url = f"{up.base_url.rstrip('/')}{path}"
            payload = body
            if payload and up.model_override and path.endswith("/chat/completions"):
                try:
                    obj = json.loads(payload.decode("utf-8"))
                    obj["model"] = up.model_override
                    payload = json.dumps(obj).encode("utf-8")
                except Exception:
                    pass
            headers = {"Content-Type": content_type}
            if up.api_key:
                headers["Authorization"] = f"Bearer {up.api_key}"
            req = urllib.request.Request(url, data=payload, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=self._req_timeout_s) as resp:
                    resp_body = resp.read()
                    resp_ct = resp.headers.get("Content-Type", "application/json")
                    with self._lock:
                        up.healthy = True
                        up.last_error = ""
                        if idx != self._active_idx:
                            self._active_idx = idx
                            self.failover_count += 1
                            self._emit_island("ready", f"active: {up.name}")
                    return resp.status, resp_ct, resp_body
            except urllib.error.HTTPError as exc:
                err_msg = f"HTTP {exc.code}"
                if exc.code < 500 and exc.code != 429:
                    return exc.code, "application/json", exc.read()
                up.healthy = False
                up.last_error = err_msg
                errors.append(f"{up.name}: {err_msg}")
                if self._on_failover:
                    self._on_failover(up, err_msg)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                up.healthy = False
                up.last_error = err_msg
                errors.append(f"{up.name}: {err_msg}")
                if self._on_failover:
                    self._on_failover(up, err_msg)

        self._emit_island("failed", "all upstreams down")
        err_payload = json.dumps({"error": {"message": "All compute upstreams unavailable", "details": errors}}).encode("utf-8")
        return 503, "application/json", err_payload

    def _make_handler(self):
        gw = self

        class _Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, ct: str, data: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/healthz":
                    self._send(200, "application/json", json.dumps(gw.health_snapshot(), indent=2).encode("utf-8"))
                    return
                code, ct, data = gw.forward("GET", self.path, None)
                self._send(code, ct, data)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                ct = self.headers.get("Content-Type", "application/json")
                code, resp_ct, data = gw.forward("POST", self.path, body, content_type=ct)
                self._send(code, resp_ct, data)

            def log_message(self, format, *args):
                return

        return _Handler

    def start_background(self) -> tuple[str, int]:
        self._server = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._emit_island("ready", f"127.0.0.1:{self.port}")
        return self.host, self.port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="PixOS local OpenAI-compatible compute gateway.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--upstream", action="append", default=[], help="name=url (repeatable in priority order)")
    args = p.parse_args(argv)

    ups: list[Upstream] = []
    for item in (args.upstream or ["colab-primary=http://127.0.0.1:18000"]):
        name, url = item.split("=", 1) if "=" in item else ("upstream", item)
        ups.append(Upstream(name=name.strip(), base_url=url.strip()))

    gw = LocalComputeGateway(ups, host=args.host, port=args.port, publisher=IslandPublisher())
    _, bound_port = gw.start_background()
    print(f"PixOS LocalComputeGateway listening on http://{args.host}:{bound_port} ({len(ups)} upstreams)", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        gw.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
