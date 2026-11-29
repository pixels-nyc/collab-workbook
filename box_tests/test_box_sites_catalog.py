#!/usr/bin/env python3
"""Tests for pix auth bridge, catalog site adapters, SQLite catalog, GTK view syntax.

All HTTP mocked — zero live network required.
Run: pytest box/tests/test_box_sites_catalog.py -v
"""
import ast
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CLI_SRC = REPO_ROOT / "cli" / "src"
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from box.core import auth_pix  # noqa: E402
import box.catalog.huggingface  # noqa: E402
import box.catalog.civitai  # noqa: E402
from box.catalog.base import ADAPTER_REGISTRY, resolve_adapter  # noqa: E402
import box.sites.huggingface as hf_site  # noqa: E402
import box.sites.civitai as civ_site  # noqa: E402
from compute import catalog_db  # noqa: E402


class TestAuthPix(unittest.TestCase):
    def test_env_override_wins(self):
        with patch.dict(os.environ, {"HF_TOKEN": "env-secret",
                                     "REAL_HOME": tempfile.mkdtemp()}):
            importlib.reload(auth_pix)
            self.assertEqual(auth_pix.get_provider_token("huggingface"), "env-secret")
            hdrs = auth_pix.auth_headers("huggingface")
            self.assertEqual(hdrs["Authorization"], "Bearer env-secret")
            self.assertNotIn("env-secret", json.dumps({k: v for k, v in hdrs.items()
                                                       if k != "Authorization"}))

    def test_keys_json_account_lookup(self):
        tmp = tempfile.mkdtemp()
        keys = {"active": {"civitai": "main"},
                "accounts": {"main": {"civitai": {"key": "file-secret"}}}}
        cfg = os.path.join(tmp, ".config", "pix")
        os.makedirs(cfg)
        with open(os.path.join(cfg, "keys.json"), "w") as f:
            json.dump(keys, f)
        with patch.dict(os.environ, {"REAL_HOME": tmp}, clear=False):
            os.environ.pop("CIVITAI_API_KEY", None)
            os.environ.pop("CIVITAI_TOKEN", None)
            importlib.reload(auth_pix)
            self.assertEqual(auth_pix.get_provider_token("civitai"), "file-secret")

    def test_missing_everything_returns_empty(self):
        with patch.dict(os.environ, {"REAL_HOME": tempfile.mkdtemp()}):
            os.environ.pop("RUNPOD_API_KEY", None)
            importlib.reload(auth_pix)
            self.assertEqual(auth_pix.get_provider_token("runpod"), "")


class TestSiteRouting(unittest.TestCase):
    def test_huggingface_routes(self):
        self.assertIs(resolve_adapter("https://huggingface.co/black-forest-labs/FLUX.1-dev"),
                      ADAPTER_REGISTRY["huggingface"])

    def test_civitai_com_routes(self):
        self.assertIs(resolve_adapter("https://civitai.com/models/12345"),
                      ADAPTER_REGISTRY["civitai"])

    def test_civitai_red_routes(self):
        self.assertIs(resolve_adapter("https://civitai.red/images/999"),
                      ADAPTER_REGISTRY["civitai"])

    def test_unknown_returns_none(self):
        self.assertIsNone(resolve_adapter("https://example.com/nope"))

    def test_site_plugins_register_same_adapters(self):
        # box/sites/<name>/adapter.py registers into the shared catalog registry.
        self.assertIn("huggingface", ADAPTER_REGISTRY)
        self.assertIn("civitai", ADAPTER_REGISTRY)
        self.assertIsInstance(hf_site.HuggingFaceAdapter(), object)
        self.assertIsInstance(civ_site.CivitaiAdapter(), object)


class TestCivitaiImageEdges(unittest.TestCase):
    def _mock_fetch(self, url, account=None, timeout=20):
        if "images?imageId=" in url:
            return {"items": [{"meta": {"resources": [
                {"modelVersionId": 10},
                {"modelVersionId": 20, "weight": 0.8},
            ]}}]}
        if "model-versions/10" in url:
            return {"modelId": 1, "id": 10, "baseModel": "SDXL 1.0",
                    "files": [{"hashes": {"SHA256": "AA"}}], "trainedWords": []}
        if "model-versions/20" in url:
            return {"modelId": 2, "id": 20, "baseModel": "SDXL 1.0",
                    "files": [{"hashes": {"SHA256": "BB"}}], "trainedWords": ["trig"]}
        if "models/1" in url:
            return {"id": 1, "type": "Checkpoint", "name": "Base", "poi": False,
                    "nsfw": False, "modelVersions": [{"id": 10, "baseModel": "SDXL 1.0",
                    "files": [{"hashes": {"SHA256": "AA"}}], "trainedWords": []}],
                    "stats": {"downloadCount": 5, "thumbsUpCount": 1}}
        if "models/2" in url:
            return {"id": 2, "type": "LORA", "name": "Style", "poi": False,
                    "nsfw": False, "modelVersions": [{"id": 20, "baseModel": "SDXL 1.0",
                    "files": [{"hashes": {"SHA256": "BB"}}], "trainedWords": ["trig"]}],
                    "stats": {"downloadCount": 9, "thumbsUpCount": 2}}
        raise AssertionError(url)

    def test_pairs_with_edge_extracted(self):
        adapter = civ_site.CivitaiAdapter()
        with patch.object(adapter, "fetch_json", side_effect=self._mock_fetch):
            payload = adapter.fetch_item("https://civitai.com/images/123")
        rels = {(s, d, r) for s, d, r, _ in payload["edges"]}
        ckpt = next(m["id"] for m in payload["models"] if m["kind"] == "Checkpoint")
        lora = next(m["id"] for m in payload["models"] if m["kind"] == "LORA")
        self.assertIn((ckpt, lora, "pairs_with"), rels)

    def test_poi_suppresses_edges(self):
        adapter = civ_site.CivitaiAdapter()

        def _poi(url, account=None, timeout=20):
            data = self._mock_fetch(url, account, timeout)
            if isinstance(data, dict) and data.get("id") == 2:
                data = dict(data, poi=True)
            return data

        with patch.object(adapter, "fetch_json", side_effect=_poi):
            payload = adapter.fetch_item("https://civitai.red/images/123")
        lora = next(m["id"] for m in payload["models"] if m["kind"] == "LORA")
        self.assertEqual(lora and [m for m in payload["models"]
                                   if m["id"] == lora][0]["poi"], 1)
        for s, d, r, _ in payload["edges"]:
            self.assertFalse(r == "pairs_with" and d == lora,
                             f"poi model must not be a pairs_with target: {s} {d}")


class TestCatalogDb(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = catalog_db.connect_db(os.path.join(self.tmp, "t.db"))

    def _row(self, **kw):
        base = dict(id="civitai:1:1", source="civitai", kind="LORA", name="L",
                    base_model="SDXL 1.0", library="safetensors", license="civitai",
                    sha256="abc", trained_words="[]", downloads=100, likes=1,
                    nsfw=0, poi=0, gated=0, url="http://x")
        base.update(kw)
        return base

    def test_upsert_snapshots_prev_downloads(self):
        catalog_db.upsert_model(self.con, self._row())
        catalog_db.upsert_model(self.con, self._row(downloads=150))
        self.con.commit()
        r = self.con.execute("SELECT downloads, prev_downloads FROM models").fetchone()
        self.assertEqual((r["downloads"], r["prev_downloads"]), (150, 100))

    def test_query_filters_poi(self):
        catalog_db.upsert_model(self.con, self._row(id="civitai:1:1", downloads=10))
        catalog_db.upsert_model(self.con, self._row(id="civitai:9:9", name="Blocked",
                                                   downloads=9999, poi=1))
        self.con.commit()
        res = catalog_db.query_loras_for_base(self.con, "SDXL")
        self.assertEqual([r["id"] for r in res], ["civitai:1:1"])

    def test_ingest_from_box_registers_edges(self):
        adapter = ADAPTER_REGISTRY["civitai"]
        payload = {"models": [self._row(id="civitai:5:5", kind="Checkpoint", name="Ckpt")],
                   "edges": [("civitai:5:5", "base:SDXL 1.0", "compatible_with", 1.0)]}
        with patch.object(adapter, "sync_batch", return_value=payload):
            out = catalog_db.ingest_from_box(self.con, site_name="civitai")
        self.assertEqual(out, {"adapter": "civitai", "models": 1, "edges": 1,
                               "propagated": 0})
        n = self.con.execute("SELECT COUNT(*) c FROM model_edges").fetchone()["c"]
        self.assertEqual(n, 1)

    def test_export_graph_json_valid(self):
        catalog_db.upsert_model(self.con, self._row())
        catalog_db.upsert_model(self.con, self._row(id="hf:x/y", source="hf",
                                                   kind="text-to-image", name="x/y"))
        self.con.commit()
        out_path = os.path.join(self.tmp, "graph.json")
        out = catalog_db.export_graph_json(self.con, out_path=out_path)
        with open(out_path) as f:
            g = json.load(f)
        self.assertIn("nodes", g)
        self.assertIn("edges", g)
        self.assertGreaterEqual(out["stats"]["nodes"], 2)


class TestGtkViewSyntax(unittest.TestCase):
    def test_view_parses(self):
        path = REPO_ROOT / "gtk" / "views" / "hf_model_graph_view.py"
        src = path.read_text()
        tree = ast.parse(src)
        names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.ClassDef, ast.FunctionDef))}
        self.assertIn("HFModelGraphWidget", names)


if __name__ == "__main__":
    unittest.main()
