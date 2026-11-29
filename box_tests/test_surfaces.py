"""Hermetic unit tests for box.api and box.surfaces (CLI, HTTP server, MCP, PiX OS wiring)."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, "/home/super/pixos")

from mock_cdp import MockCdpServer


class TestSurfaces(unittest.TestCase):
    def setUp(self) -> None:
        self.server = MockCdpServer().start()
        self.port = self.server.port

    def tearDown(self) -> None:
        self.server.stop()

    def test_cli_json_text_stream_and_exit_codes(self) -> None:
        from box.surfaces.cli import main

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = main(["sites"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["ok"])

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = main(["gemini", "ask", "--port", str(self.port), "hello", "--stream"])
        self.assertEqual(rc, 0)
        lines = [json.loads(line) for line in buf.getvalue().strip().splitlines() if line.strip()]
        self.assertTrue(any(l.get("event") == "done" for l in lines))

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = main(["gemini", "ask", "--port", str(self.port), "hello", "--text"])
        self.assertEqual(rc, 0)
        self.assertIn("Hello from mock Gemini.", buf.getvalue())

        self.server.gemini.body_text = "Sign in to continue to Gemini"
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            rc = main(["gemini", "ask", "--port", str(self.port), "hello"])
        self.assertEqual(rc, 4)

    def test_http_server_bearer_auth(self) -> None:
        from box.surfaces import server as srv_mod

        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "server.token"
            with mock.patch.object(srv_mod, "STATE_DIR", Path(tmp)), mock.patch.object(
                srv_mod, "TOKEN_FILE", token_path
            ):
                token = srv_mod.load_token()
                self.assertEqual(stat.S_IMODE(os.stat(token_path).st_mode), 0o600)
                srv = ThreadingHTTPServer(("127.0.0.1", 0), srv_mod.make_handler(token))
                srv_port = srv.server_address[1]
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    # Unauthorized /v1/sites -> 401
                    req = urllib.request.Request(f"http://127.0.0.1:{srv_port}/v1/sites")
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=2.0)
                    self.assertEqual(ctx.exception.code, 401)

                    # Authorized /v1/sites -> 200
                    req2 = urllib.request.Request(
                        f"http://127.0.0.1:{srv_port}/v1/sites",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    with urllib.request.urlopen(req2, timeout=2.0) as resp:
                        self.assertEqual(resp.status, 200)
                        body = json.loads(resp.read().decode())
                        self.assertTrue(body["ok"])
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_mcp_jsonrpc(self) -> None:
        from box.surfaces.mcp import handle_request

        init_resp = handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertIsNotNone(init_resp)
        self.assertEqual(init_resp["id"], 1)
        self.assertIn("serverInfo", init_resp["result"])

        list_resp = handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in list_resp["result"]["tools"]}
        self.assertIn("box_status", tool_names)
        self.assertIn("box_gemini_ask", tool_names)

        call_resp = handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "box_status", "arguments": {}},
            }
        )
        self.assertEqual(call_resp["id"], 3)
        self.assertIn("content", call_resp["result"])

    def test_pixos_cli_wiring_and_netvm_preserved(self) -> None:
        box_bin = Path.home() / ".local" / "bin" / "box"
        if box_bin.exists():
            resolved = str(box_bin.resolve())
            self.assertNotIn("/pixos/cli/bin/box", resolved)

        if shutil.which("pbox"):
            p1 = subprocess.run(["pbox", "status"], capture_output=True, text=True, timeout=5)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            self.assertTrue(json.loads(p1.stdout)["ok"])

        if shutil.which("pixos"):
            p2 = subprocess.run(["pixos", "box", "status"], capture_output=True, text=True, timeout=5)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            self.assertTrue(json.loads(p2.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
