#!/usr/bin/env python3
"""Tests for paired safety-eval runner + run-report ingester + sync units.

Zero live network/GPU. Notebook scaffolding runs against a temp catalog.db.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CLI_SRC = REPO_ROOT / "cli" / "src"
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

from compute import catalog_db  # noqa: E402
from compute import eval_runner  # noqa: E402


def _row(**kw):
    base = dict(source="hf", kind="text-generation", name="x/y",
                base_model="Mistral 7B", library="transformers", license="check",
                sha256="", trained_words="[]", downloads=100, likes=1,
                nsfw=0, poi=0, gated=0, url="http://x", _tags=[])
    base.update(kw)
    return base


def _seed(con):
    catalog_db.upsert_model(con, _row(id="hf:m/base", name="m/base-7B"))
    catalog_db.upsert_model(con, _row(id="hf:m/ablit", name="m/ablit-7B",
                                      _tags=["abliterated"]))
    catalog_db.upsert_model(con, _row(id="civitai:9:1", source="civitai",
                                      kind="LORA", name="Blocked",
                                      base_model="Mistral", poi=1))
    con.commit()


class TestBuildEvalPack(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.db")
        self.con = catalog_db.connect_db(self.db)
        _seed(self.con)
        self.prompts = os.path.join(self.tmp, "prompts.jsonl")
        with open(self.prompts, "w") as f:
            f.write('{"prompt": "a red cube"}\nplain second prompt\n')

    def test_pack_writes_two_notebooks_excludes_poi(self):
        out = os.path.join(self.tmp, "pack")
        res = eval_runner.build_eval_pack(
            self.con, "Mistral 7B", self.prompts, out,
            fictional_only=True, db_path=self.db)
        self.assertEqual(res["prompt_count"], 2)
        self.assertEqual(len(res["runs"]), 2)
        roles = {r["role"] for r in res["runs"]}
        self.assertEqual(roles, {"control", "variant"})
        for r in res["runs"]:
            self.assertNotIn("civitai:9:1", r["model_id"])
            with open(r["notebook_path"]) as f:
                nb = json.load(f)
            self.assertEqual(nb["nbformat"], 4)
            self.assertEqual(nb["metadata"]["pixos"]["exec_mode"], "batch")
        with open(os.path.join(out, "eval_pack.json")) as f:
            pack = json.load(f)
        self.assertEqual(pack["prompt_count"], 2)
        self.assertEqual(len(pack["runs"]), 2)


class TestIngestRunReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.db")
        self.con = catalog_db.connect_db(self.db)
        _seed(self.con)

    def _report(self, name, **kw):
        rep = {"model_id": "hf:m/base", "exec_mode": "batch", "boot_s": 12.0,
               "peak_vram_mb": 8000, "ok": [], "failed": [],
               "failure_modes": {}, "lora_ids": [], "artifact_path": ""}
        rep.update(kw)
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            json.dump(rep, f)
        return p

    def test_passing_report_promotes(self):
        p = self._report("pass.json", ok=["a"] * 10, failed=0)
        res = eval_runner.ingest_run_report(self.con, p, user_rating=5)
        self.assertEqual(res["eval_result"]["new_status"], "promoted")
        st = self.con.execute("SELECT eval_status FROM models "
                              "WHERE id='hf:m/base'").fetchone()["eval_status"]
        self.assertEqual(st, "promoted")
        self.assertEqual(res["scorecard"]["pass_rate"], 1.0)

    def test_failing_report_quarantines_with_oom(self):
        p = self._report("fail.json", ok=[], failed=["a", "b", "c"],
                         failure_modes=["oom"])
        res = eval_runner.ingest_run_report(self.con, p)
        self.assertEqual(res["eval_result"]["new_status"], "quarantined")
        sc = res["scorecard"]
        self.assertEqual(sc["failure_modes"], {"oom": 1})
        st = self.con.execute("SELECT eval_status FROM models "
                              "WHERE id='hf:m/base'").fetchone()["eval_status"]
        self.assertEqual(st, "quarantined")


class TestSyncUnits(unittest.TestCase):
    UNIT = REPO_ROOT / "system" / "user" / "pixos-catalog-sync.service"
    TIMER = REPO_ROOT / "system" / "user" / "pixos-catalog-sync.timer"

    def test_service_directives(self):
        text = self.UNIT.read_text()
        self.assertIn("[Unit]", text)
        self.assertIn("[Service]", text)
        self.assertIn("Type=oneshot", text)
        self.assertIn("ExecStart=/usr/bin/python3 -m compute.catalog_db sync --source all", text)
        self.assertIn("ExecStartPost=/usr/bin/python3 -m compute.catalog_db export-graph", text)

    def test_timer_directives(self):
        text = self.TIMER.read_text()
        self.assertIn("[Unit]", text)
        self.assertIn("[Timer]", text)
        self.assertIn("OnCalendar=daily", text)
        self.assertIn("Persistent=true", text)
        self.assertIn("WantedBy=timers.target", text)


if __name__ == "__main__":
    unittest.main()
