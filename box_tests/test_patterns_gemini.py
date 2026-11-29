"""Hermetic unit tests for box.patterns and box.sites (including GeminiDriver & SiteRegistry)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, "/home/super/pixos")

from mock_cdp import MockCdpServer


class TestPatternsAndGemini(unittest.TestCase):
    def setUp(self) -> None:
        self.server = MockCdpServer().start()
        self.port = self.server.port

    def tearDown(self) -> None:
        self.server.stop()

    def test_site_registry_builtin_and_user_overlay(self) -> None:
        from box.sites.registry import SiteRegistry

        reg = SiteRegistry()
        self.assertIn("gemini", reg.available())
        manifest = reg.get_manifest("gemini")
        self.assertEqual(manifest.name, "gemini")

        with tempfile.TemporaryDirectory() as tmp:
            site_dir = Path(tmp) / "customsite"
            site_dir.mkdir(parents=True)
            (site_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "name": "customsite",
                        "origins": ["https://example.org"],
                        "home_url": "https://example.org/app",
                        "patterns": ["chat"],
                        "capabilities": ["browser"],
                        "version": "0.1.0",
                        "description": "Overlay test site",
                    }
                )
            )
            old = os.environ.get("BOX_SITES_DIR")
            os.environ["BOX_SITES_DIR"] = tmp
            try:
                reg2 = SiteRegistry()
                self.assertIn("gemini", reg2.available())
                self.assertIn("customsite", reg2.available())
                m2 = reg2.get_manifest("customsite")
                self.assertEqual(m2.home_url, "https://example.org/app")
            finally:
                if old is None:
                    os.environ.pop("BOX_SITES_DIR", None)
                else:
                    os.environ["BOX_SITES_DIR"] = old

    def test_gemini_driver_ask_stream_upload_chats_read_probe(self) -> None:
        from box.sites.gemini import GeminiDriver

        with GeminiDriver(self.port) as drv:
            probe = drv.probe()
            self.assertIsInstance(probe, dict)
            self.assertIn("prompt_box", probe)

            deltas: list[tuple] = []
            with tempfile.NamedTemporaryFile(suffix=".txt") as tf:
                tf.write(b"context")
                tf.flush()
                res = drv.send(
                    "Hi Gemini",
                    files=[tf.name],
                    wait=True,
                    timeout=5.0,
                    on_delta=lambda new, old: deltas.append((new, old)),
                )
            self.assertIn("Hello from mock Gemini.", res.get("response", ""))
            self.assertEqual(res.get("chat_id"), "chat-mock-123")
            self.assertTrue(len(deltas) >= 1)

            chats = drv.list_chats()
            self.assertEqual(len(chats), 2)
            msgs = drv.read_chat()
            self.assertTrue(len(msgs) >= 2)

    def test_gemini_auth_required_gate_halt(self) -> None:
        from box.core.errors import AuthRequired
        from box.sites.gemini import GeminiDriver

        self.server.gemini.body_text = "Sign in to continue to Gemini"
        with GeminiDriver(self.port) as drv:
            with self.assertRaises(AuthRequired):
                drv.send("Hi", wait=True, timeout=2.0)

    def test_gemini_model_list_and_selection(self) -> None:
        from box.api import Box
        from box.core.errors import SelectorNotFound
        from box.sites.gemini import GeminiDriver

        with GeminiDriver(self.port) as drv:
            info = drv.models()
            self.assertEqual(info["active"], "2.5 Flash")
            self.assertEqual([m["label"] for m in info["models"]], ["2.5 Flash", "2.5 Pro", "Thinking"])

            sel = drv.select_model("pro")
            self.assertEqual(sel["selected"], "2.5 Pro")
            self.assertEqual(sel["previous"], "2.5 Flash")
            self.assertTrue(sel["changed"])

            sel_alias = drv.select_model("fast")
            self.assertEqual(sel_alias["selected"], "2.5 Flash")

            with self.assertRaises(SelectorNotFound) as ctx:
                drv.select_model("nonexistent-model")
            self.assertEqual(ctx.exception.details.get("reason"), "model_not_found")

            res = drv.send("Hi with thinking", model="thinking", wait=True, timeout=5.0)
            self.assertEqual(res.get("model"), "Thinking")
            self.assertEqual(self.server.gemini.active_model, "Thinking")

        bx = Box(port=self.port)
        self.assertEqual(bx.gemini_models()["active"], "Thinking")
        self.assertEqual(bx.gemini_model("pro")["selected"], "2.5 Pro")


if __name__ == "__main__":
    unittest.main()
