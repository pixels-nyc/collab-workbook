#!/usr/bin/env python3
"""test_tui_scoring_eta.py — TUI quick-scorer, ETA readouts, new CLI verbs.

Zero live network/GPU/TTY.
"""
import ast
import importlib.util
import os
import sys

import pytest

SRC_DIR = os.path.dirname(os.path.abspath(__file__))  # cli/src/compute
COLAB_DIR = os.path.dirname(SRC_DIR)  # cli/src
sys.path.insert(0, COLAB_DIR)
COMPUTE_DIR = SRC_DIR


def _load_colab_tui(name="tui_scoring"):
    sys.modules.pop("colab.colab_tui", None)
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(COLAB_DIR, "colab", "colab_tui.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_cli(name="cli_scoring"):
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(COMPUTE_DIR, "cli.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["compute.cli"] = mod
    spec.loader.exec_module(mod)
    return mod


class _FakeWin:
    def __init__(self, h, w):
        self._h, self._w = h, w
        self.calls = []

    def getmaxyx(self):
        return (self._h, self._w)

    def addnstr(self, y, x, text, n, attr=0):
        import curses
        assert 0 <= y < self._h and 0 <= x < self._w - 1
        self.calls.append((y, x, text, n, attr))


def test_safe_addnstr_forms_and_syntax():
    T = _load_colab_tui()
    src = open(os.path.join(COLAB_DIR, "colab", "colab_tui.py")).read()
    ast.parse(src)
    w = _FakeWin(24, 80)
    T._safe_addnstr(w, 1, 1, "hello")
    T._safe_addnstr(w, 2, 1, "hello", 10)
    T._safe_addnstr(w, 3, 1, "hello", 10, 0)
    assert w.calls[0][:4] == (1, 1, "hello", 78)
    assert w.calls[1][3] == 10
    assert 'ord("R")' in src and "SCORER_CRITERIA" in src


def test_completions_include_new_verbs():
    C = _load_cli()
    import io
    from contextlib import redirect_stdout
    for shell in ("bash", "zsh", "fish"):
        buf = io.StringIO()
        with redirect_stdout(buf):
            assert C.main(["completions", shell]) == 0
        for word in ("score", "timing", "eval-pack", "pixos-studio",
                     "queue", "tui-ctl", "doctor"):
            assert word in buf.getvalue(), (shell, word)


def test_timing_missing_module_exits_6():
    C = _load_cli()
    import builtins
    real_import = builtins.__import__

    def _boom(name, *a, **k):
        if name in ("compute.runtime_timing", "runtime_timing"):
            raise ImportError("not merged yet")
        return real_import(name, *a, **k)

    import unittest.mock as _m
    with _m.patch.object(builtins, "__import__", _boom):
        assert C.main(["timing", "hf:test/model", "--json"]) == 6


def test_timing_present_module(monkeypatch, tmp_path):
    C = _load_cli()
    import types
    fake = types.ModuleType("compute.runtime_timing")

    def _est(items, gpu="L4", **kw):
        return {"total_s": 200, "total_cu": 0.11,
                "boot_overhead_pct": 10}
    fake.estimate_timing = _est
    monkeypatch.setitem(sys.modules, "compute.runtime_timing", fake)
    monkeypatch.setitem(sys.modules, "runtime_timing", fake)
    import io
    from contextlib import redirect_stdout
    import json as _j
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert C.main(["timing", "hf:test/model", "--json"]) == 0
    rep = _j.loads(buf.getvalue())
    assert rep["total_s"] == 200


def test_scorer_mutual_exclusion():
    T = _load_colab_tui("tui_scoring2")
    assert T.scorer_toggle([], "IP-present") == ["IP-present"]
    assert T.scorer_toggle(["IP-present"], "IP-not-present") == \
        ["IP-not-present"]
    assert T.scorer_toggle(["IP-not-present"], "IP-present") == ["IP-present"]
    assert T.scorer_toggle(["IP-present"], "IP-present") == []
    assert T.scorer_toggle(["realistic"], "explicit") == \
        ["explicit", "realistic"]
    assert len(T.SCORER_CRITERIA) == 9
