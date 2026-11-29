#!/usr/bin/env python3
"""Tests for CU ledger, budget ceilings, account routing, fetch wiring."""
import json
import os
import sys
import unittest

CLI_SRC = "/home/super/pixos/cli/src"
if CLI_SRC not in sys.path:
    sys.path.insert(0, CLI_SRC)

from compute import cost_guard as cg  # noqa: E402


class TestLedger(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        cg.LEDGER = os.path.join(self.tmp, "cu_ledger.jsonl")

    def test_log_and_daily(self):
        cg.log_spend("a@x", "s1", "T4", 3600, 1.1, task="smoke")
        cg.log_spend("a@x", "s2", "L4", 1800, 0.97)
        self.assertAlmostEqual(cg.daily_spend("a@x"), 2.07)
        self.assertAlmostEqual(cg.daily_spend("other"), 0.0)

    def test_check_caps(self):
        cg.log_spend("a@x", "s1", "T4", 3600, 14.0)
        r = cg.check_budget(2.0, "a@x", max_daily_cu=15.0)
        self.assertFalse(r["allowed"])
        self.assertIn("daily cap", r["reason"])
        r2 = cg.check_budget(6.0, "a@x", max_run_cu=5.0)
        self.assertFalse(r2["allowed"])
        r3 = cg.check_budget(0.5, "a@x", max_run_cu=5.0, max_daily_cu=15.0)
        self.assertTrue(r3["allowed"])
        self.assertAlmostEqual(r3["remaining_daily_cu"], 1.0)


class TestRecommend(unittest.TestCase):
    def test_richest_with_headroom(self):
        self.assertEqual(
            cg.recommend_account({"a": 30.0, "b": 100.0}, 5.0), "b")
        self.assertIsNone(cg.recommend_account({"a": 21.0}, 5.0))
        self.assertEqual(
            cg.recommend_account({"a": 30.0}, 5.0, min_cu=10.0), "a")


class TestFetchWiring(unittest.TestCase):
    def test_host_block_keepalives(self):
        from colab import colab as C
        blk = C._host_block("colab-x-smoke", "ProxyCommand foo")
        self.assertIn("ServerAliveInterval 15", blk)
        self.assertIn("ServerAliveCountMax 3", blk)

    def test_fetch_parser_accepts(self):
        from colab import colab as C
        p = C.build_parser()
        a = p.parse_args(["fetch", "smoke", "/tmp/a.png", "/tmp/b.png"])
        self.assertEqual(a.colab_cmd, "fetch")
        self.assertEqual(a.remote_path, "/tmp/a.png")


if __name__ == "__main__":
    unittest.main()
