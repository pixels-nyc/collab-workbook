"""Tests for authoring/extract features: inspect, extract, scaffold, doctor, CLI, daemon, MCP."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from box.capabilities import inspect as inspect_mod  # noqa: E402
from box.capabilities.inspect import InspectCaps  # noqa: E402
from box.core.cdp import CdpConnection  # noqa: E402
from box.core.errors import BoxError, SchemaDrift  # noqa: E402
from box.patterns.extract import ExtractField, ExtractPattern, ExtractSpec  # noqa: E402
from box.sites.registry import SiteRegistry  # noqa: E402
from box.sites.scaffold import merge_endpoints, scaffold_site  # noqa: E402
from mock_cdp import MockCdpServer  # noqa: E402


class _EnvMixin:
    """Isolate BOX_SITES_DIR / BOX_STATE_DIR in a temp dir."""

    def _isolate(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(self._td.name)
        patcher = mock.patch.dict(
            os.environ,
            {"BOX_SITES_DIR": str(self.tmp / "sites"), "BOX_STATE_DIR": str(self.tmp / "state")},
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class TestInspect(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = MockCdpServer().start()
        self.addCleanup(self.srv.stop)
        self.conn = CdpConnection.to_page(self.srv.port)
        self.addCleanup(self.conn.close)

    def test_a11y_tree_compact(self) -> None:
        tree = InspectCaps(self.conn).a11y_tree()
        roles = {n["role"]: n["name"] for n in tree}
        self.assertEqual(roles["button"], "Submit")
        self.assertEqual(roles["textbox"], "Search")
        self.assertIn("heading", roles)
        self.assertIn(("Accessibility.getFullAXTree", {}), self.srv.calls)

    def test_a11y_tree_max_nodes_and_ignored(self) -> None:
        self.srv.ax_nodes[1]["ignored"] = True
        tree = InspectCaps(self.conn).a11y_tree(max_nodes=2)
        self.assertEqual(len(tree), 2)
        self.assertNotIn("heading", [n["role"] for n in tree])

    def test_a11y_tree_fallback_on_cdp_error(self) -> None:
        self.srv.error_methods["Accessibility.getFullAXTree"] = (-32000, "unsupported")
        fallback = [{"role": "button", "name": "Go"}]
        self.srv.on_eval(lambda e: "landmark" in e.lower() or "role" in e, lambda e: fallback)
        self.assertEqual(InspectCaps(self.conn).a11y_tree(), fallback)

    def test_suggest_selectors_naming_and_js_ranking(self) -> None:
        raw = [
            {"label": "Send", "tag": "button", "candidates": ["[data-testid=\"send\"]", "#send"]},
            {"label": "Send", "tag": "button", "candidates": ["button.primary"]},
            {"label": "", "tag": "input", "candidates": ["input.q"]},
        ]
        self.srv.on_eval("pierce", lambda e: raw)
        out = InspectCaps(self.conn).suggest_selectors(max_elements=5)
        names = [o["name"] for o in out]
        self.assertEqual(len(set(names)), 3)
        self.assertEqual(out[0]["candidates"][0], '[data-testid="send"]')
        self.assertTrue(all(o["pierce_shadow"] for o in out))
        src = inspect_mod._SUGGEST_JS
        self.assertLess(src.index("data-testid"), src.index("aria-label"))
        self.assertLess(src.index("aria-label"), src.index("HASHED_ID.test(id)"))


class TestExtract(unittest.TestCase):
    class Host(ExtractPattern):
        def __init__(self, conn) -> None:
            self.conn = conn

    def setUp(self) -> None:
        self.srv = MockCdpServer().start()
        self.addCleanup(self.srv.stop)
        self.conn = CdpConnection.to_page(self.srv.port)
        self.addCleanup(self.conn.close)
        self.host = self.Host(self.conn)

    @staticmethod
    def _row(title, href=None):
        r = {"title": {"value": title}}
        r["href"] = {"value": href} if href else {"__missing": True}
        return r

    def _spec(self, **kw):
        base = dict(
            item_selector="li.item",
            fields=[
                ExtractField("title", "h2"),
                ExtractField("href", "a", attr="href", default="n/a"),
            ],
            pause_s=0.0,
        )
        base.update(kw)
        return ExtractSpec(**base)

    def test_single_page_defaults(self) -> None:
        rows = [self._row("A", "/a"), self._row("B")]
        self.srv.on_eval("const itemCands", lambda e: rows)
        out = self.host.extract_dom(self._spec())
        self.assertEqual(out, [{"title": "A", "href": "/a"}, {"title": "B", "href": "n/a"}])

    def test_pagination_and_dedupe(self) -> None:
        pages = [
            [self._row("A"), self._row("B")],
            [self._row("B"), self._row("C")],
            [self._row("C")],
        ]
        state = {"i": 0}

        def rows(_e):
            return pages[min(state["i"], len(pages) - 1)]

        def click(_e):
            if state["i"] >= len(pages) - 1:
                return False
            state["i"] += 1
            return True

        self.srv.on_eval("const itemCands", rows)
        self.srv.on_eval("btn.click()", click)
        out = self.host.extract_dom(
            self._spec(pagination="next_button", next_selector="a.next", dedupe_key="title")
        )
        self.assertEqual([r["title"] for r in out], ["A", "B", "C"])

    def test_max_items_caps(self) -> None:
        self.srv.on_eval("const itemCands", lambda e: [self._row(str(i)) for i in range(10)])
        out = self.host.extract_dom(self._spec(max_items=3))
        self.assertEqual(len(out), 3)

    def test_schema_drift_required_field(self) -> None:
        self.srv.on_eval("const itemCands", lambda e: [{"title": {"__missing": True}}])
        spec = self._spec(fields=[ExtractField("title", "h2", required=True)])
        with self.assertRaises(SchemaDrift) as cm:
            self.host.extract_dom(spec)
        self.assertEqual(cm.exception.exit_code, 13)

    def test_extract_dom_accepts_dict_spec(self) -> None:
        self.srv.on_eval("const itemCands", lambda e: [self._row("Z")])
        out = self.host.extract_dom(
            {"item_selector": "li", "fields": [{"name": "title", "selector": "h2"}]}
        )
        self.assertEqual(out, [{"title": "Z"}])

    def test_extract_json(self) -> None:
        payload = {"data": {"items": [
            {"id": 1, "user": {"name": "a"}},
            {"id": 1, "user": {"name": "dup"}},
            {"id": 2, "user": {}},
        ]}}
        fields = [
            {"name": "id"},
            {"name": "who", "path": "user.name", "default": "?"},
        ]
        out = self.host.extract_json(payload, "data.items", fields, dedupe_key="id")
        self.assertEqual(out, [{"id": 1, "who": "a"}, {"id": 2, "who": "?"}])
        out = self.host.extract_json(json.dumps(payload), "data.items", fields)
        self.assertEqual(len(out), 3)
        with self.assertRaises(SchemaDrift):
            self.host.extract_json(payload, "data.nope", fields)
        with self.assertRaises(SchemaDrift):
            self.host.extract_json("{not json", "x", fields)
        with self.assertRaises(SchemaDrift):
            self.host.extract_json(payload, "data.items", [{"name": "zzz", "required": True}])


class TestScaffold(_EnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._isolate()

    def test_all_presets_generate_loadable_sites(self) -> None:
        import py_compile

        for preset in ("scraper", "chat", "form", "api-first"):
            name = f"demo-{preset.replace('-', '')}"
            res = scaffold_site(name, "https://example.com/app", preset=preset)
            d = Path(res["dir"])
            self.assertEqual(res["preset"], preset)
            for fn in ("manifest.json", "selectors.py", "driver.py"):
                self.assertTrue((d / fn).is_file(), (preset, fn))
            self.assertTrue(any(Path(f).name.startswith("test_") for f in res["files"]))
            for f in res["files"]:
                if f.endswith(".py"):
                    py_compile.compile(f, doraise=True)
            m = json.loads((d / "manifest.json").read_text())
            self.assertEqual(m["name"], name)
            self.assertIn("https://example.com", m["origins"])
        reg = SiteRegistry()
        for preset in ("scraper", "chat", "form", "api-first"):
            self.assertIn(f"demo-{preset.replace('-', '')}", reg.available())
        self.assertIn("gemini", reg.available())
        self.assertEqual(reg.get_manifest("demo-apifirst").transport, "api")

    def test_validation_and_force(self) -> None:
        with self.assertRaises(BoxError):
            scaffold_site("Bad Name", "https://x.com")
        with self.assertRaises(BoxError):
            scaffold_site("ok", "https://x.com", preset="nope")
        scaffold_site("dup", "https://x.com")
        with self.assertRaises(BoxError):
            scaffold_site("dup", "https://x.com")
        scaffold_site("dup", "https://x.com", force=True)

    def test_endpoints_and_selectors_seed(self) -> None:
        eps = [{"method": "GET", "path": "/api/items"}]
        res = scaffold_site(
            "seeded", "https://x.com", preset="api-first", endpoints=eps,
            selectors=[{"name": "go", "candidates": ["#go"]}],
        )
        d = Path(res["dir"])
        self.assertEqual(json.loads((d / "endpoints.json").read_text()), eps)
        self.assertIn("#go", (d / "selectors.py").read_text())

    def test_generated_site_test_runs(self) -> None:
        import subprocess

        res = scaffold_site("runme", "https://example.com", preset="scraper")
        test_file = [f for f in res["files"] if Path(f).name.startswith("test_")][0]
        env = dict(os.environ, PYTHONPATH=f"{Path(__file__).resolve().parents[2]}:{Path(__file__).parent}")
        p = subprocess.run(
            [sys.executable, "-m", "unittest", test_file], capture_output=True, text=True,
            timeout=60, env=env, cwd=self._td.name,
        )
        self.assertEqual(p.returncode, 0, p.stderr[-1500:])

    def test_merge_endpoints_dedupes(self) -> None:
        scaffold_site("merged", "https://x.com", endpoints=[{"method": "GET", "path": "/a"}])
        r = merge_endpoints("merged", [
            {"method": "get", "path": "/a", "kind": "rest_json"},
            {"method": "POST", "path": "/b"},
        ])
        self.assertEqual(r["total"], 2)
        self.assertEqual(r["added"], 1)
        d = self.tmp / "sites" / "merged"
        on_disk = json.loads((d / "endpoints.json").read_text())
        self.assertEqual(len(on_disk), 2)
        self.assertEqual(len(json.loads((d / "manifest.json").read_text())["endpoints"]), 2)
        r = merge_endpoints("merged", [{"method": "POST", "path": "/b"}])
        self.assertEqual(r["added"], 0)


class TestDoctorCliDaemonMcp(_EnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._isolate()
        self.srv = MockCdpServer().start()
        self.addCleanup(self.srv.stop)
        self.port = self.srv.port

    def _cli(self, argv):
        from box.surfaces.cli import main

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
            rc = main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_site_driver_doctor(self) -> None:
        from box.sites.gemini import GeminiDriver

        with GeminiDriver(self.port, profile="qa") as drv:
            rep = drv.doctor()
        self.assertEqual(rep["site"], "gemini")
        self.assertTrue(rep["auth_ok"])
        self.assertEqual(rep["probe_rate"], f"{rep['probe_passed']}/{rep['probe_total']}")
        self.assertEqual(rep["throttle"]["state"], "closed")

    def test_site_driver_doctor_auth_required_not_crash(self) -> None:
        from box.sites.gemini import GeminiDriver

        self.srv.gemini.body_text = "Sign in to continue to Gemini"
        with GeminiDriver(self.port, profile="qa") as drv:
            rep = drv.doctor()
        self.assertFalse(rep["auth_ok"])
        self.assertFalse(rep["healthy"])
        self.assertEqual(rep["auth_error"]["error"]["code"], "auth_required")

    def test_doctor_flags_dom_rate_limit_banner(self) -> None:
        from box.sites.gemini import GeminiDriver

        self.srv.gemini.body_text = "Too many requests. Please slow down."
        with GeminiDriver(self.port, profile="qa") as drv:
            rep = drv.doctor()
        self.assertEqual(rep["dom_error"]["error"]["code"], "rate_limited")
        self.assertFalse(rep["healthy"])

    def test_check_gate_records_throttle(self) -> None:
        from box.core.errors import RateLimited
        from box.sites.gemini import GeminiDriver

        self.srv.gemini.body_text = "Too many requests. Please slow down."
        with GeminiDriver(self.port, profile="qa") as drv:
            with self.assertRaises(RateLimited):
                drv.check_gate()
            self.assertEqual(drv.throttle.status()["state"], "open")

    def test_cli_new_commands(self) -> None:
        rc, out, _ = self._cli(["inspect", "--port", str(self.port)])
        self.assertEqual(rc, 0, out)
        data = json.loads(out)
        self.assertTrue(data["ok"])
        self.assertTrue(any(n["role"] == "button" for n in data["a11y"]))

        rc, out, _ = self._cli(["scaffold", "clisite", "https://example.com", "--preset", "form"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["preset"], "form")
        rc, _, err = self._cli(["scaffold", "Bad Name", "https://example.com"])
        self.assertEqual(rc, 1)

        spec = {"payload": {"r": [{"a": 1}, {"a": 2}]}, "items_path": "r", "fields": [{"name": "a"}]}
        rc, out, _ = self._cli(["extract", "--spec", json.dumps(spec)])
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(out)["count"], 2)
        rc, _, _ = self._cli(["extract", "--spec", "{bad"])
        self.assertEqual(rc, 1)

        self.srv.on_fetch("/api/x", {"ok": True, "status": 200, "headers": {}, "body": {"v": 1}})
        rc, out, _ = self._cli(["fetch", "--port", str(self.port), "/api/x", "--json"])
        self.assertEqual(rc, 0, out)

        rc, out, _ = self._cli(["doctor"])
        self.assertIn(rc, (0, 3), out)

    def test_http_daemon_new_methods(self) -> None:
        from box.surfaces import server as srv_mod

        token_path = self.tmp / "server.token"
        with mock.patch.object(srv_mod, "STATE_DIR", self.tmp), mock.patch.object(
            srv_mod, "TOKEN_FILE", token_path
        ):
            token = srv_mod.load_token()
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv_mod.make_handler(token))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        for m in ("inspect", "discover", "fetch", "extract", "record", "scaffold", "doctor"):
            self.assertIn(m, srv_mod.METHODS)

        def post(method, body):
            req = urllib.request.Request(
                f"http://127.0.0.1:{httpd.server_address[1]}/v1/{method}",
                data=json.dumps(body).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())

        code, body = post("inspect", {"port": self.port})
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        code, body = post("scaffold", {"name": "daemonsite", "url": "https://example.com"})
        self.assertEqual(code, 200, body)
        code, body = post("extract", {"spec": {"payload": [{"a": 1}], "items_path": "", "fields": [{"name": "a"}]}})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["count"], 1)

    def test_mcp_new_tools(self) -> None:
        from box.surfaces.mcp import handle_request

        resp = handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        names = {t["name"] for t in resp["result"]["tools"]}
        for n in ("inspect", "discover", "fetch", "extract", "record", "scaffold", "doctor"):
            self.assertIn(f"box_{n}", names)
        call = handle_request({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "box_scaffold", "arguments": {"name": "mcpsite", "url": "https://example.com"}},
        })
        self.assertIn("content", call["result"])
        self.assertFalse(call["result"].get("isError"), call)
        self.assertTrue((self.tmp / "sites" / "mcpsite" / "manifest.json").is_file())
        call = handle_request({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "box_inspect", "arguments": {"port": self.port}},
        })
        self.assertFalse(call["result"].get("isError"), call)


if __name__ == "__main__":
    unittest.main()
