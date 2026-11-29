"""Tests for the batched eval suite runner (zero live GPUs)."""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.suite as S


class FakeMod:
    CU_PER_HR = {"L4": 2.0, "A100": 5.5}
    served, downs = [], []

    @classmethod
    def reset(cls):
        cls.served, cls.downs = [], []

    def get_account_cu_balance(self, account=None):
        return 10.0

    def cmd_serve(self, args):
        type(self).served.append(args.target)

    def cmd_down(self, args):
        type(self).downs.append(args.name)

    def probe_http_health(self, port):
        return "READY"


def _suite(tmp_path, **kw):
    s = {"name": "t", "modality": "text", "gpu": "L4",
         "models": ["o/a", "o/b"], "max_cu_budget": 5.0,
         "cases": [{"id": "c1", "prompt": "hi"}, {"id": "c2", "prompt": "yo"}]}
    s.update(kw)
    p = tmp_path / "suite.json"
    p.write_text(json.dumps(s))
    return S.load_suite(str(p))


def test_plan_math_and_over_budget(tmp_path):
    mod = FakeMod()
    plan = S.plan_suite(_suite(tmp_path), mod)
    assert plan["total_runs"] == 4
    assert plan["est_total_cu"] > 0
    assert plan["over_budget"] is False
    plan2 = S.plan_suite(_suite(tmp_path, max_cu_budget=0.0001), mod)
    assert plan2["over_budget"] is True


def test_run_aborts_on_over_budget_without_serving(tmp_path):
    FakeMod.reset()
    mod = FakeMod()
    try:
        S.run_suite(_suite(tmp_path, max_cu_budget=0.0001), mod, str(tmp_path / "out"))
        assert False
    except SystemExit:
        pass
    assert FakeMod.served == []


def test_run_writes_hashes_and_tears_down_on_error(tmp_path, monkeypatch):
    FakeMod.reset()
    mod = FakeMod()
    monkeypatch.setattr(S, "_eval_text_case",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    out = tmp_path / "out"
    summary = S.run_suite(_suite(tmp_path), mod, str(out))
    assert summary["total"] == 4 and summary["errors"] == 4
    lines = (out / "report.jsonl").read_text().strip().splitlines()
    assert len(lines) == 4
    rec = json.loads(lines[0])
    assert rec["status"] == "error" and rec["error"] == "boom"
    assert len(FakeMod.served) == 2 and len(FakeMod.downs) == 2
    assert json.loads((out / "summary.json").read_text())["ok"] == 0


def test_sha256_helpers(tmp_path):
    assert len(S._sha256_bytes(b"x")) == 64
    p = tmp_path / "f.bin"
    p.write_bytes(b"data")
    assert S._sha256_file(str(p)) == S._sha256_bytes(b"data")
