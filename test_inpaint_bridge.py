#!/usr/bin/env python3
"""test_inpaint_bridge.py — CPU-only unit tests (no GPU/torch required)."""
import importlib.util
import os
import sys

BRIDGES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "bridges")


def _load():
    spec = importlib.util.spec_from_file_location(
        "inpaint_bridge",
        os.path.join(BRIDGES_DIR, "run_diffusers_inpaint.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["inpaint_bridge"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_arg_parsing_defaults_and_seeds():
    B = _load()
    a = B.parse_args(["--image", "b.png", "--mask", "m.png",
                      "--prompt", "a cat", "--seeds", "42,43"])
    assert (a.model.endswith("inpainting-0.1") and a.strength == 0.85
            and a.steps == 20 and a.guidance == 7.5
            and a.out == "/tmp/pixos_out")
    assert B.parse_seeds(a.seeds) == [42, 43]
    assert B.parse_seeds("7") == [7]


def test_pad_to_multiple_of_8():
    B = _load()
    assert B.pad_to_multiple_of_8(512, 512) == (512, 512, 0, 0)
    assert B.pad_to_multiple_of_8(500, 300) == (504, 304, 4, 4)
    assert B.pad_to_multiple_of_8(1, 1) == (8, 8, 7, 7)
    for w, h in [(640, 480), (1023, 769), (100, 100)]:
        nw, nh, pr, pb = B.pad_to_multiple_of_8(w, h)
        assert nw % 8 == 0 and nh % 8 == 0
        assert (nw - pr, nh - pb) == (w, h)
        assert pr >= 0 and pb >= 0


def test_report_schema_matches_eval_runner():
    B = _load()
    rep = B.build_report("m-id", ["a.png", "b.png"],
                         [{"seed": 9, "error": "x"}],
                         boot_s=12.5, wall_s=40.0)
    assert rep["model_id"] == "m-id" and rep["exec_mode"] == "on-demand"
    assert rep["actual_timing"] == {"boot_s": 12.5, "avg_item_s": 20.0,
                                    "wall_s": 40.0}
    assert rep["ok"] == ["a.png", "b.png"] and rep["outputs"] == rep["ok"]
    assert rep["failed"] == [{"seed": 9, "error": "x"}]
    import json as _j
    _j.dumps(rep)  # JSON-serializable for ingest_run_report()


def test_lazy_imports_no_torch_at_top():
    src = open(os.path.join(BRIDGES_DIR,
                            "run_diffusers_inpaint.py")).read()
    top = src.split("def parse_args")[0]
    for lib in ("torch", "diffusers", "PIL"):
        assert f"import {lib}" not in top, lib
