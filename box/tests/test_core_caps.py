"""Hermetic unit tests for box.core and box.capabilities."""

from __future__ import annotations

import fcntl
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, "/home/super/pixos")

from mock_cdp import MockCdpServer


class TestCoreAndCapabilities(unittest.TestCase):
    def setUp(self) -> None:
        self.server = MockCdpServer().start()
        self.port = self.server.port

    def tearDown(self) -> None:
        self.server.stop()

    def test_cdp_calls_events_predicates_and_errors(self) -> None:
        from box.core.cdp import CdpConnection, browser_version, create_target, list_targets, wait_for_cdp
        from box.core.errors import CdpError, Timeout

        wait_for_cdp(self.port, timeout=2.0)
        ver = browser_version(self.port)
        self.assertIn("Chrome", ver["Browser"])

        targets = list_targets(self.port)
        self.assertEqual(len(targets), 1)

        new_t = create_target(self.port, url="https://example.com")
        self.assertIn("targetId", new_t)
        self.assertTrue(any(t["url"] == "https://example.com" for t in list_targets(self.port)))

        with CdpConnection.to_page(self.port, target_id="page-1") as conn:
            self.server.on_eval("1 + 1", lambda _: 2)
            self.assertEqual(conn.evaluate("1 + 1"), 2)

            seen: list[dict] = []
            conn.on("Network.requestWillBeSentExtraInfo", seen.append)
            threading.Timer(
                0.02,
                lambda: self.server.emit_event(
                    "Network.requestWillBeSentExtraInfo",
                    {"requestId": "r1", "headers": {"Authorization": "Bearer abc"}},
                ),
            ).start()
            evt = conn.wait_event(
                "Network.requestWillBeSentExtraInfo",
                predicate=lambda p: p.get("requestId") == "r1",
                timeout=2.0,
            )
            self.assertEqual(evt["requestId"], "r1")
            self.assertEqual(len(seen), 1)

            self.server.error_methods["Page.reload"] = (-32001, "boom")
            with self.assertRaises(CdpError) as ctx:
                conn.call("Page.reload")
            self.assertEqual(ctx.exception.exit_code, 2)

            with self.assertRaises(Timeout):
                conn.wait_event("Page.neverFired", timeout=0.05)

    def test_tab_lease_acquisition_and_busy_contention(self) -> None:
        from box.core.errors import LeaseBusy
        from box.core.leases import acquire_tab

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"BOX_STATE_DIR": tmp}):
                with acquire_tab("prof1", self.port, url_prefix="https://gemini.google.com", timeout=1.0) as lease1:
                    self.assertEqual(lease1.target_id, "page-1")
                    # Second acquire on same single matching tab raises LeaseBusy
                    with self.assertRaises(LeaseBusy) as ctx:
                        acquire_tab("prof1", self.port, url_prefix="https://gemini.google.com", timeout=0.15)
                    self.assertEqual(ctx.exception.exit_code, 9)

    def test_gate_guard_and_redaction(self) -> None:
        from box.core.errors import AuthRequired
        from box.core.safety import GateGuard, mask, redact_cookie, redact_headers

        guard = GateGuard()
        guard.check("https://gemini.google.com/app", "Ask Gemini")
        with self.assertRaises(AuthRequired) as ctx:
            guard.check("https://accounts.google.com/v3/signin", "Sign in", profile="p1", site="gemini")
        self.assertEqual(ctx.exception.exit_code, 4)

        self.assertEqual(mask("secret_value_1234", keep=4), "secr…(17 chars)")
        rc = redact_cookie({"name": "SID", "value": "abcdefghij"})
        self.assertNotEqual(rc["value"], "abcdefghij")
        rh = redact_headers({"Authorization": "Bearer supersecret", "Content-Type": "application/json"})
        self.assertNotIn("supersecret", rh["Authorization"])
        self.assertEqual(rh["Content-Type"], "application/json")

    def test_locator_fallback_and_probe(self) -> None:
        from box.capabilities.locator import LocatorCaps, SelectorSpec
        from box.core.cdp import CdpConnection

        with CdpConnection.to_page(self.port, target_id="page-1") as conn:
            loc = LocatorCaps(conn)
            self.server.on_eval(
                lambda expr: "return sel;" in expr and "#present" in expr,
                lambda _: "#present",
            )
            self.server.on_eval(
                lambda expr: "found: true" in expr and "#present" in expr,
                lambda _: {"found": True, "matched": "#present", "count": 1},
            )

            spec = SelectorSpec("box", ["#missing", "#present"])
            self.assertTrue(loc.exists(spec))
            res = loc.probe({"box": spec})
            self.assertIn("box", res)
            self.assertTrue(res["box"]["found"])
            self.assertEqual(res["box"]["matched"], "#present")

    def test_upload_set_files_and_intercept_chooser(self) -> None:
        from box.capabilities.upload import UploadCaps
        from box.core.cdp import CdpConnection
        from box.core.errors import UploadError

        with tempfile.NamedTemporaryFile(suffix=".txt") as tf:
            tf.write(b"hello")
            tf.flush()
            with CdpConnection.to_page(self.port, target_id="page-1") as conn:
                up = UploadCaps(conn)
                up.set_files('input[type="file"]', [tf.name])
                self.assertIn(tf.name, self.server.gemini.uploaded_chips)

                up.intercept_chooser("document.querySelector('#open_upload').click()", [tf.name], timeout=2.0)
                self.assertEqual(self.server.gemini.uploaded_chips.count(tf.name), 2)

                with self.assertRaises(UploadError):
                    up.set_files('input[type="file"]', ["/nonexistent/file/path.txt"])

    def test_clipboard_storage_network_wait(self) -> None:
        from box.capabilities.clipboard import ClipboardCaps
        from box.capabilities.network import NetworkCaps
        from box.capabilities.storage import StorageCaps
        from box.capabilities.wait import WaitCaps
        from box.core.cdp import CdpConnection

        with CdpConnection.to_page(self.port, target_id="page-1") as conn:
            clip = ClipboardCaps(conn)
            clip.grant("https://gemini.google.com")
            clip.write_page("copied-text")
            self.server.gemini.clipboard_text = "copied-text"
            self.assertEqual(clip.read_page(), "copied-text")

            stor = StorageCaps(conn)
            masked_cookies = stor.cookies(reveal=False)
            self.assertIn("…(", masked_cookies[0]["value"])
            revealed = stor.cookies(reveal=True)
            self.assertEqual(revealed[0]["value"], "mock-sid-secret-9876")

            with tempfile.TemporaryDirectory() as tmp:
                state_path = Path(tmp) / "auth.json"
                stor.export_state(str(state_path))
                mode = stat.S_IMODE(os.stat(state_path).st_mode)
                self.assertEqual(mode, 0o600)
                stor.clear_cookies()
                self.assertEqual(len(self.server.cookies), 0)
                stor.import_state(str(state_path))
                self.assertEqual(len(self.server.cookies), 1)

            net = NetworkCaps(conn)
            threading.Timer(
                0.03,
                lambda: self.server.emit_event(
                    "Network.requestWillBeSentExtraInfo",
                    {"requestId": "req-1", "headers": {"Authorization": "Bearer tok123456"}},
                ),
            ).start()
            captured = net.capture_headers(seconds=0.15)
            self.assertIsInstance(captured, list)

            wait = WaitCaps(conn)
            seq = iter(["a", "ab", "ab", "ab"])
            deltas: list[tuple] = []
            res = wait.dom_stable(
                lambda: next(seq, "ab"),
                stable_s=0.1,
                poll=0.03,
                timeout=2.0,
                on_delta=lambda new, old: deltas.append((new, old)),
            )
            self.assertEqual(res, "ab")
            self.assertTrue(len(deltas) >= 1)


if __name__ == "__main__":
    unittest.main()
