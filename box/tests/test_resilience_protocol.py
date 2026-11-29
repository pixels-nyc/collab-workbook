"""Tests for resilience (errors, throttle) and protocol (network discovery, api tap) features."""

from __future__ import annotations

import email.utils
import http.server
import json
import os
import threading
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from box.capabilities.inspect import InspectCaps  # noqa: E402,F401
from box.capabilities.network import NetworkCaps  # noqa: E402
from box.capabilities.storage import StorageCaps  # noqa: E402
from box.core.cdp import CdpConnection  # noqa: E402
from box.patterns.api_tap import ApiTapPattern  # noqa: E402
from box.core.errors import (  # noqa: E402
    AuthRequired,
    SchemaDrift,
    QuotaExceeded,
    RateLimited,
    SoftBlock,
    UpstreamError,
)
from box.core.errors_detect import ErrorClassifier  # noqa: E402
from box.core.throttle import SiteThrottle  # noqa: E402
from mock_cdp import MockCdpServer, load_fixture  # noqa: E402


class TestErrorClassifier(unittest.TestCase):
    def test_retry_after_seconds_and_date(self) -> None:
        self.assertEqual(ErrorClassifier.parse_retry_after({"Retry-After": "7"}), 7.0)
        when = email.utils.formatdate(time.time() + 30, usegmt=True)
        got = ErrorClassifier.parse_retry_after({"retry-after": when})
        self.assertIsNotNone(got)
        self.assertTrue(20 <= got <= 31, got)
        self.assertIsNone(ErrorClassifier.parse_retry_after({}))

    def test_http_429_503_403(self) -> None:
        e = ErrorClassifier.classify_http(429, {"Retry-After": "5"})
        self.assertIsInstance(e, RateLimited)
        self.assertEqual(e.retry_after, 5.0)
        self.assertEqual(e.exit_code, 10)
        e = ErrorClassifier.classify_http(503, {})
        self.assertIsInstance(e, UpstreamError)
        e = ErrorClassifier.classify_http(403, {"cf-mitigated": "challenge"})
        self.assertIsInstance(e, (SoftBlock, AuthRequired))
        self.assertIsNone(ErrorClassifier.classify_http(200, {}, body={"ok": 1}))

    def test_html_as_json_soft_block(self) -> None:
        e = ErrorClassifier.classify_http(
            200,
            {"content-type": "text/html"},
            body="<!DOCTYPE html><html>blocked</html>",
            expect_json=True,
        )
        self.assertIsInstance(e, SoftBlock)

    def test_payload_envelopes(self) -> None:
        gql = {"errors": [{"message": "x", "extensions": {"code": "TOO_MANY_REQUESTS"}}]}
        self.assertIsInstance(ErrorClassifier.classify_payload(gql), RateLimited)
        gql = {"errors": [{"extensions": {"code": "UNAUTHENTICATED"}}]}
        self.assertIsInstance(ErrorClassifier.classify_payload(gql), AuthRequired)
        rest = {"error": {"code": "rate_limit_exceeded"}}
        self.assertIsInstance(ErrorClassifier.classify_payload(rest), RateLimited)
        rest = {"error": {"status": "RESOURCE_EXHAUSTED"}}
        self.assertIsInstance(ErrorClassifier.classify_payload(rest), QuotaExceeded)
        self.assertIsNone(ErrorClassifier.classify_payload({"data": {"a": 1}}))

    def test_dom_banners(self) -> None:
        self.assertIsInstance(
            ErrorClassifier.classify_dom("Error: Too many requests, slow down"), RateLimited
        )
        self.assertIsInstance(
            ErrorClassifier.classify_dom("You've reached your limit for today"), QuotaExceeded
        )
        self.assertIsNone(ErrorClassifier.classify_dom("Welcome to your dashboard"))


class TestSiteThrottle(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.th = SiteThrottle("prof", "site", state_dir=self._td.name)

    def test_status_initial_and_after_error(self) -> None:
        st = self.th.status()
        self.assertEqual(st["state"], "closed")
        self.assertEqual(st["cooldown_remaining"], 0)
        self.th.record_error(RateLimited("x", retry_after=3))
        st = self.th.status()
        self.assertEqual(st["state"], "open")
        self.assertEqual(st["consecutive_errors"], 1)
        self.assertEqual(st["last_error_code"], "rate_limited")
        self.assertGreater(st["cooldown_remaining"], 1.0)
        self.th.record_success()
        self.assertEqual(self.th.status()["state"], "closed")

    def test_short_cooldown_auto_waits(self) -> None:
        self.th.record_error(RateLimited("x", retry_after=0.4))
        t0 = time.time()
        self.th.before_request()
        self.assertGreaterEqual(time.time() - t0, 0.3)

    def test_long_cooldown_fails_fast(self) -> None:
        self.th.record_error(RateLimited("x", retry_after=60))
        t0 = time.time()
        with self.assertRaises(RateLimited) as cm:
            self.th.before_request()
        self.assertLess(time.time() - t0, 1.0)
        self.assertEqual(cm.exception.source, "circuit")
        self.assertGreater(cm.exception.retry_after, 50)

    def test_wait_false_fails_fast(self) -> None:
        self.th.record_error(RateLimited("x", retry_after=2))
        with self.assertRaises(RateLimited):
            self.th.before_request(wait=False)

    def test_min_delay_spacing_and_cross_instance_state(self) -> None:
        self.th.before_request(min_delay_ms=300)
        other = SiteThrottle("prof", "site", state_dir=self._td.name)
        t0 = time.time()
        other.before_request(min_delay_ms=300)
        self.assertGreaterEqual(time.time() - t0, 0.2)
        self.assertEqual(self.th.status()["recent_requests"], 2)
        files = list(Path(self._td.name).rglob("*.json"))
        self.assertTrue(files)
        self.assertEqual(files[0].stat().st_mode & 0o777, 0o600)


class _Handler(http.server.BaseHTTPRequestHandler):
    hits: dict = {}

    def log_message(self, *a) -> None:
        pass

    def _send(self, code: int, body: str, ctype: str = "application/json", **hdr) -> None:
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in hdr.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        n = self.hits[self.path] = self.hits.get(self.path, 0) + 1
        if self.path == "/ok":
            self._send(200, json.dumps({"items": [1, 2]}))
        elif self.path == "/flaky":
            if n == 1:
                self._send(429, "{}", Retry_After="0")
            else:
                self._send(200, json.dumps({"ok": True}))
        elif self.path == "/long":
            self._send(429, "{}", Retry_After="60")
        elif self.path == "/html":
            self._send(200, "<!DOCTYPE html><html>nope</html>", "text/html")
        else:
            self._send(404, "{}")

    def do_POST(self) -> None:  # noqa: N802
        ln = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(ln).decode()
        self._send(200, json.dumps({"echo": json.loads(body)}))


class _Host(ApiTapPattern):
    def __init__(self, conn, throttle=None, storage=None) -> None:
        self.conn = conn
        self.network = NetworkCaps(conn)
        self.throttle = throttle
        self.storage = storage


class TestNetworkAndApiTap(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = MockCdpServer().start()
        cls.http = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.base = f"http://127.0.0.1:{cls.http.server_address[1]}"
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.http.shutdown()
        cls.srv.stop()

    def setUp(self) -> None:
        _Handler.hits.clear()
        self.conn = CdpConnection.to_page(self.srv.port)
        self.addCleanup(self.conn.close)
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.throttle = SiteThrottle("p", "s", state_dir=self._td.name)
        self.host = _Host(self.conn, self.throttle, StorageCaps(self.conn))

    def _emit_later(self, fn, delay=0.3) -> None:
        threading.Timer(delay, fn).start()

    def test_discover_apis_groups_and_masks(self) -> None:
        def emit() -> None:
            self.srv.emit_network_exchange(
                "r1", "https://api.example.com/v1/users/123/posts", "GET",
                {"Authorization": "Bearer supersecrettoken123"},
                body=json.dumps({"id": 1, "title": "x"}),
            )
            self.srv.emit_network_exchange(
                "r2", "https://api.example.com/v1/users/456/posts", "GET",
                body=json.dumps({"id": 2, "title": "y"}),
            )
            self.srv.emit_network_exchange(
                "r3", "https://api.example.com/graphql", "POST", post_data='{"query":"{a}"}',
                body=json.dumps({"errors": [{"extensions": {"code": "TOO_MANY_REQUESTS"}}]}),
            )

        self._emit_later(emit)
        res = NetworkCaps(self.conn).discover_apis(seconds=1.5)
        eps = {(e["method"], e["path"]): e for e in res["endpoints"]}
        users = eps[("GET", "/v1/users/:id/posts")]
        self.assertEqual(users["count"], 2)
        self.assertIn("title", users["schema_keys"])
        self.assertEqual(users["kind"], "rest_json")
        self.assertEqual(eps[("POST", "/graphql")]["kind"], "graphql")
        self.assertTrue(eps[("POST", "/graphql")]["errors"])
        self.assertNotIn("supersecrettoken123", json.dumps(res))

    def test_record_session_and_load_fixture_roundtrip(self) -> None:
        out = Path(self._td.name) / "rec.json"

        def emit() -> None:
            self.srv.emit_network_exchange(
                "rec1", "https://api.example.com/data", "GET",
                {"Authorization": "Bearer topsecret999999"},
                body="A" * 5000,
            )

        self._emit_later(emit)
        bundle = NetworkCaps(self.conn).record_session(
            seconds=1.0, out_path=str(out), max_body_kb=1
        )
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("topsecret999999", out.read_text())
        self.assertNotIn("mock-sid-secret-9876", out.read_text())
        resp = [r for r in bundle["responses"] if r["url"].endswith("/data")][0]
        self.assertTrue(resp["truncated"])
        self.assertEqual(len(resp["body"]), 1024)
        data = load_fixture(out)
        self.assertEqual(data["url"], bundle["url"])
        fx = MockCdpServer()
        loaded = fx.load_fixture(out)
        self.assertEqual(len(loaded["responses"]), len(bundle["responses"]))
        self.assertEqual(fx.response_bodies["rec1"]["body"], "A" * 1024)

    def test_page_fetch_ok_and_errors(self) -> None:
        self.srv.on_fetch("/api/ok", {"ok": True, "status": 200, "headers": {}, "body": {"a": 1}})
        r = self.host.page_fetch("/api/ok", expect_json=True)
        self.assertEqual(r["body"], {"a": 1})
        self.srv.on_fetch("/api/html", {"ok": True, "status": 200, "headers": {"content-type": "text/html"}, "body": "<html>x</html>"})
        with self.assertRaises(SoftBlock):
            self.host.page_fetch("/api/html", expect_json=True, max_retries=0)
        self.srv.on_fetch("/api/gql", {"ok": True, "status": 200, "headers": {}, "body": {"errors": [{"extensions": {"code": "RATE_LIMITED"}}]}})
        r = self.host.page_fetch("/api/gql", raise_on_error=False, max_retries=0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"]["code"], "rate_limited")

    def test_page_fetch_retries_short_429(self) -> None:
        calls = []

        def handler(_expr: str) -> dict:
            calls.append(1)
            if len(calls) == 1:
                return {"ok": False, "status": 429, "headers": {"retry-after": "0"}, "body": ""}
            return {"ok": True, "status": 200, "headers": {}, "body": {"x": 1}}

        self.srv.on_fetch("/api/retry", handler)
        r = self.host.page_fetch("/api/retry")
        self.assertEqual(len(calls), 2)
        self.assertEqual(r["status"], 200)

    def test_page_fetch_long_retry_after_fails_fast(self) -> None:
        self.srv.on_fetch("/api/long", {"ok": False, "status": 429, "headers": {"retry-after": "60"}, "body": ""})
        t0 = time.time()
        with self.assertRaises(RateLimited):
            self.host.page_fetch("/api/long")
        self.assertLess(time.time() - t0, 2.0)
        self.assertEqual(self.throttle.status()["state"], "open")
        # subsequent call is rejected by the circuit before any request
        with self.assertRaises(RateLimited) as cm:
            self.host.page_fetch("/api/long")
        self.assertEqual(cm.exception.source, "circuit")

    def test_direct_fetch_local_server(self) -> None:
        r = self.host.direct_fetch(self.base + "/ok")
        self.assertEqual(r["body"], {"items": [1, 2]})
        r = self.host.direct_fetch(self.base + "/post", method="POST", body={"k": "v"})
        self.assertEqual(r["body"], {"echo": {"k": "v"}})
        r = self.host.direct_fetch(self.base + "/flaky")
        self.assertTrue(r["body"]["ok"])
        self.assertEqual(_Handler.hits["/flaky"], 2)
        with self.assertRaises(RateLimited):
            self.host.direct_fetch(self.base + "/long")
        with self.assertRaises(SoftBlock):
            _Host(self.conn).direct_fetch(self.base + "/html", expect_json=True, max_retries=0)

    def test_hybrid_call_fallback(self) -> None:
        def bad() -> None:
            raise SchemaDrift("drift")

        h = _Host(self.conn)
        self.assertEqual(h.hybrid_call(bad, lambda: "dom"), "dom")
        self.assertEqual(h.hybrid_call(lambda: "api", lambda: "dom"), "api")
        self.assertEqual(h.hybrid_call(lambda: "api", lambda: "dom", transport="dom"), "dom")
        with self.assertRaises(SchemaDrift):
            h.hybrid_call(bad, lambda: "dom", transport="api")


if __name__ == "__main__":
    unittest.main()
