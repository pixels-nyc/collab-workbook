"""Loopback HTTP and Unix-socket API daemon for /pixos/box.

Binds loopback only (127.0.0.1) and optional Unix domain socket (0600).
Requires ``Authorization: Bearer <token>`` (except ``GET /v1/health``) with
the 0600 token stored at ``~/.local/share/box/server.token``.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from ..api import Box
from ..core.errors import BoxError
from ..core.session import STATE_DIR
from ..sites.registry import list_sites

TOKEN_FILE = STATE_DIR / "server.token"

# Explicit allow-list of Box methods callable over HTTP/UDS (no reflection).
METHODS = {
    "start",
    "stop",
    "status",
    "info",
    "tabs",
    "goto",
    "cookies",
    "storage",
    "tokens",
    "export_auth",
    "import_auth",
    "screenshot",
    "upload",
    "clipboard",
    "sites",
    "gemini_ask",
    "gemini_chats",
    "gemini_read",
    "gemini_new",
    "gemini_probe",
    "gemini_models",
    "gemini_model",
    "inspect",
    "discover",
    "fetch",
    "extract",
    "record",
    "scaffold",
    "doctor",
}
CTOR_KEYS = {"profile", "port", "timeout"}


def load_token() -> str:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not TOKEN_FILE.exists():
        TOKEN_FILE.write_text(secrets.token_urlsafe(32))
        os.chmod(TOKEN_FILE, 0o600)
    return TOKEN_FILE.read_text().strip()


def make_handler(token: str):
    class H(BaseHTTPRequestHandler):
        def address_string(self) -> str:
            if isinstance(self.client_address, (str, bytes)):
                return "unix"
            return super().address_string()

        def _send(self, code: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self) -> bool:
            auth = self.headers.get("Authorization", "")
            return hmac.compare_digest(auth, f"Bearer {token}")

        def do_POST(self) -> None:
            if not self._authorized():
                return self._send(401, {"ok": False, "error": {"code": "unauthorized"}})
            method = self.path.removeprefix("/v1/").strip("/")
            if method not in METHODS:
                return self._send(404, {"ok": False, "error": {"code": "unknown_method", "methods": sorted(METHODS)}})
            try:
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)) or 0)
                body = json.loads(raw or b"{}")
                if not isinstance(body, dict):
                    return self._send(400, {"ok": False, "error": {"code": "bad_request", "message": "JSON object required"}})
                box = Box(**{k: body.pop(k) for k in list(body) if k in CTOR_KEYS})
                self._send(200, getattr(box, method)(**body))
            except BoxError as e:
                self._send(502, e.to_dict())
            except (TypeError, ValueError) as e:
                self._send(400, {"ok": False, "error": {"code": "bad_request", "message": str(e)}})
            except Exception as e:  # pragma: no cover
                self._send(500, {"ok": False, "error": {"code": "internal", "message": str(e)}})

        def do_GET(self) -> None:
            if self.path == "/v1/health":
                return self._send(200, {"ok": True})
            if self.path == "/v1/sites":
                if not self._authorized():
                    return self._send(401, {"ok": False, "error": {"code": "unauthorized"}})
                return self._send(200, {"ok": True, "sites": list_sites()})
            self._send(404, {"ok": False, "error": {"code": "not_found"}})

        def log_message(self, *a) -> None:
            pass

    return H


class _ThreadingUnixHTTPServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True


def serve(host: str = "127.0.0.1", port: int = 8765, socket_path: Optional[str] = None) -> None:
    if host not in ("127.0.0.1", "::1", "localhost"):
        raise BoxError("box server binds loopback only", host=host)
    token = load_token()
    handler = make_handler(token)

    uds_server = None
    if socket_path:
        sock = Path(socket_path).expanduser()
        sock.parent.mkdir(parents=True, exist_ok=True)
        if sock.exists():
            sock.unlink()
        uds_server = _ThreadingUnixHTTPServer(str(sock), handler)
        os.chmod(sock, 0o600)
        threading.Thread(target=uds_server.serve_forever, daemon=True).start()

    try:
        ThreadingHTTPServer((host, port), handler).serve_forever()
    finally:
        if uds_server is not None:
            uds_server.shutdown()
            uds_server.server_close()
