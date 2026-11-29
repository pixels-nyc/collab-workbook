#!/usr/bin/env python3
"""Tests for safety classifier, lineage propagation, deep search & local scan.

Zero live network: HF/Civitai/local I/O all mocked or temp-dir scoped.
Run: pytest box/tests/test_safety_graph.py box/tests/test_box_sites_catalog.py -v
"""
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

from compute import catalog_db  # noqa: E402
from compute.safety_classifier import (  # noqa: E402
    classify_safety,
    infer_quant_and_vram,
    propagate_lineage_markers,
)
import box.sites.local_scan as local_scan  # noqa: E402


def _row(**kw):
    base = dict(id="hf:x/y", source="hf", kind="text-generation", name="x/y",
                base_model="Llama 3", library="transformers", license="check",
                sha256="", trained_words="[]", downloads=10, likes=1,
                nsfw=0, poi=0, gated=0, url="http://x")
    base.update(kw)
    return base


class TestClassifySafety(unittest.TestCase):
    def test_native_tags_full_confidence(self):
        r = classify_safety(_row(), tags=["abliterated", "not-for-all-audiences"])
        self.assertEqual(r["refusal_posture"], "abliterated")
        self.assertEqual(r["content_tier"], "red{nsfw}")
        self.assertEqual(r["safety_basis"], "native")
        self.assertEqual(r["safety_confidence"], 1.0)

    def test_implicit_name_heuristics(self):
        r = classify_safety(_row(name="user/obliterated-7B-GGUF"))
        self.assertEqual(r["refusal_posture"], "abliterated")
        self.assertGreaterEqual(r["safety_confidence"], 0.75)
        self.assertEqual(r["quant_format"], "gguf")
        r2 = classify_safety(_row(name="org/chroma-pony-v6", base_model="Pony"))
        self.assertEqual(r2["content_tier"], "red{nsfw}")

    def test_poi_hard_block(self):
        r = classify_safety(_row(name="x/celebrity-lora", poi=1))
        self.assertEqual(r["content_tier"], "blocked{poi}")
        self.assertEqual(r["refusal_posture"], "unknown")
        self.assertEqual(r["safety_confidence"], 1.0)

    def test_quant_vram_estimate(self):
        q, v = infer_quant_and_vram("org/model-8B-Q4_K_M.gguf", "gguf", ())
        self.assertEqual(q, "q4_k_m")
        self.assertAlmostEqual(v, 8 * 0.65 + 1.5, places=1)


class TestLineagePropagation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = catalog_db.connect_db(os.path.join(self.tmp, "t.db"))

    def _put(self, mid, posture, tier="standard", basis="native", conf=1.0):
        self.con.execute(
            "INSERT OR REPLACE INTO models (id, source, kind, name, updated_at, "
            "refusal_posture, content_tier, safety_basis, safety_confidence) "
            "VALUES (?, 'hf', 'text-generation', ?, datetime('now'), ?, ?, ?, ?)",
            (mid, mid, posture, tier, basis, conf))

    def test_propagates_to_untagged_child(self):
        self._put("hf:parent", "abliterated")
        self._put("hf:child-gguf", "aligned", basis="implicit", conf=0.5)
        self.con.execute(
            "INSERT OR REPLACE INTO model_edges VALUES (?, ?, 'derived_from', 1.0, datetime('now'))",
            ("hf:child-gguf", "hf:parent"))
        self.con.commit()
        n = propagate_lineage_markers(self.con)
        self.assertEqual(n, 1)
        r = self.con.execute("SELECT refusal_posture, safety_basis FROM models "
                             "WHERE id='hf:child-gguf'").fetchone()
        self.assertEqual(r["refusal_posture"], "abliterated")
        self.assertEqual(r["safety_basis"], "inherited")


class TestSearchAndPairs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = catalog_db.connect_db(os.path.join(self.tmp, "t.db"))
        catalog_db.upsert_model(self.con, _row(id="hf:a/ablit-7b", name="a/ablit-7b-GGUF",
                                                base_model="Mistral 7B",
                                                _tags=["abliterated"]))
        catalog_db.upsert_model(self.con, _row(id="hf:a/base-7b", name="a/base-7b",
                                                base_model="Mistral 7B"))
        catalog_db.upsert_model(self.con, _row(id="civitai:9:1", source="civitai",
                                                kind="LORA", name="Blocked",
                                                base_model="Mistral", downloads=9999,
                                                poi=1))
        self.con.commit()

    def test_search_filters_quant_vram_poi(self):
        res = catalog_db.search_catalog(self.con, posture="abliterated",
                                        quant="gguf", max_vram=24)
        self.assertEqual([r["id"] for r in res], ["hf:a/ablit-7b"])
        allres = catalog_db.search_catalog(self.con, base_model="Mistral")
        self.assertNotIn("civitai:9:1", [r["id"] for r in allres])

    def test_eval_pairs_matched(self):
        pairs = catalog_db.find_eval_pairs(self.con, "Mistral 7B")
        self.assertEqual(pairs["base_model"], "Mistral 7B")
        self.assertTrue(pairs["aligned"])
        self.assertTrue(pairs["abliterated"])


class TestLocalScan(unittest.TestCase):
    def test_indexes_temp_weights_as_local(self):
        tmp = tempfile.mkdtemp()
        for fn in ("model-8b-Q4_K_M.gguf", "lora.safetensors", "notes.txt"):
            with open(os.path.join(tmp, fn), "wb") as f:
                f.write(b"\x00" * 1024)
        adapter = local_scan.LocalScanAdapter()
        self.assertTrue(adapter.can_handle("local://" + tmp))
        payload = adapter.sync_batch(limit=50, dirs=[tmp])
        ids = sorted(m["id"] for m in payload["models"])
        self.assertEqual(len(ids), 2)
        self.assertTrue(all(i.startswith("local:") for i in ids))
        self.assertTrue(all(m["source"] == "local" for m in payload["models"]))


if __name__ == "__main__":
    unittest.main()
