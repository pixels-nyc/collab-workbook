#!/usr/bin/env python3
"""test_tui_cli.py — focused unit tests for colab_tui hardening + new CLI wiring.

No live TTY or network required.
"""
import importlib.util
import json
import os
import sys
import tempfile

import pytest

COLAB_DIR = os.path.join(os.path.dirname(__file__))
sys.path.insert(0, os.path.join(COLAB_DIR, "..", ".."))


def _load_tui(name="colab_tui_test_cli"):
    sys.modules.pop("colab.colab_tui", None)
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(COLAB_DIR, "colab_tui.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeWin:
    def __init__(self, h, w, fail=False):
        self._h, self._w = h, w
        self.calls = []
        self.fail = fail

    def getmaxyx(self):
        return (self._h, self._w)

    def addnstr(self, y, x, text, n, attr=0):
        import curses
        if self.fail:
            raise curses.error("boom")
        assert 0 <= y < self._h, (y, self._h)
        assert 0 <= x < self._w - 1, (x, self._w)
        assert 0 < n <= max(0, self._w - x - 1), (n, self._w, x)
        self.calls.append((y, x, text, n, attr))


def test_safe_addnstr_5_and_6_arg_forms():
    T = _load_tui("t1")
    w = _FakeWin(10, 20)
    T._safe_addnstr(w, 1, 1, "hello")                      # 4-arg
    T._safe_addnstr(w, 2, 1, "hello", 3)                   # 5-arg (maxlen)
    T._safe_addnstr(w, 3, 1, "hello", 3, 0)                # 6-arg (maxlen+attr)
    T._safe_addnstr(w, -1, 0, "neg-y-never-raises")        # out of bounds
    T._safe_addnstr(w, 0, 99, "oob-x-never-raises")
    T._safe_addnstr(w, 9, 19, "bottom-right-guard")        # (h-1, w-1)
    T._safe_addnstr(_FakeWin(1, 1), 0, 0, "tiny-window")
    T._safe_addnstr(_FakeWin(10, 20, fail=True), 1, 1, "curses-error")
    assert w.calls[0][:4] == (1, 1, "hello", 18)
    assert w.calls[1][:4] == (2, 1, "hello", 3)


def test_history_no_double_tilde():
    T = _load_tui("t2")
    src = open(os.path.join(COLAB_DIR, "colab_tui.py")).read()
    assert "meas}{" not in src  # duplicate prefix removed from _draw
    # Unmeasured priors already carry "~" in avg_txt via _collect_history.
    assert '"~" + format_duration(prior)' in src


def test_snapshot_state_structure():
    T = _load_tui("t3")

    class C:
        @staticmethod
        def _pix_store():
            return None

        @staticmethod
        def read_active_profile():
            return None

        PIX_COLAB_DIR = "/nonexistent-pixos-test-dir"

        @staticmethod
        def load_workflows():
            return {}

    snap = T.snapshot_state(C, "ALL", hub=None)
    for key in ("accounts", "sessions", "history", "jobs"):
        assert key in snap
    assert snap["accounts"][0] == "ALL"
    json.dumps(snap)  # must be JSON-serializable


def test_ipc_roundtrip_and_cleanup():
    T = _load_tui("t4")
    with tempfile.TemporaryDirectory() as d:
        os.environ["PIX_SOCKET_DIR"] = d
        q = []
        stop, thread, path = T._start_ipc_server(q)
        assert stop is not None and os.path.exists(path)

        import threading as _th

        got = {}

        def _drain():
            req, box = q.pop(0)
            assert req["cmd"] == "feedback"
            box["reply"] = {"ok": True}

        # Simulate the main-loop drain from another thread.
        def _client():
            got.update(T.tui_ctl_send({"cmd": "feedback", "msg": "hi",
                                       "kind": "ok"}))

        c = _th.Thread(target=_client)
        c.start()
        deadline = __import__("time").time() + 5
        while not q and __import__("time").time() < deadline:
            __import__("time").sleep(0.02)
        assert q, "server never received the request"
        _drain()
        c.join(timeout=5)
        assert got == {"ok": True}
        stop.set()
        thread.join(timeout=5)
        if os.path.exists(path):
            os.unlink(path)
        assert not os.path.exists(path)
        del os.environ["PIX_SOCKET_DIR"]


def test_parser_has_new_subcommands():
    from colab import colab as C
    p = C.build_parser()
    a = p.parse_args(["tui"])
    assert a.pane == "runtimes" and a.snapshot is False
    a = p.parse_args(["tui", "--pane", "flows", "--prefill", "x",
                      "--focus-job", "j1", "--watch-job", "j1", "--snapshot"])
    assert (a.pane, a.prefill, a.focus_job, a.watch_job,
            a.snapshot) == ("flows", "x", "j1", "j1", True)
    a = p.parse_args(["tui-ctl", "feedback", "hello", "--kind", "ok"])
    assert (a.cmd, a.value, a.kind) == ("feedback", "hello", "ok")
    a = p.parse_args(["create", "https://example.com/m"])
    assert (a.url, a.engine, a.asset_type, a.port, a.seed,
            a.on_gate) == ("https://example.com/m", "godot", "prop-3d",
                           8188, 42, "exit")
    a = p.parse_args(["inspect-url", "https://example.com/m", "--json"])
    assert a.url.endswith("/m") and a.json is True
    a = p.parse_args(["schema", "--format", "openai"])
    assert a.format == "openai"
    a = p.parse_args(["bundle", "job123", "--out", "/tmp/b"])
    assert (a.job_id, a.out) == ("job123", "/tmp/b")


def test_tui_ctl_no_server_exits_cleanly():
    T = _load_tui("t5")
    with tempfile.TemporaryDirectory() as d:
        os.environ["PIX_SOCKET_DIR"] = d
        with pytest.raises(SystemExit, match="no colab TUI running"):
            T.tui_ctl_send({"cmd": "snapshot"}, timeout=0.5)
        del os.environ["PIX_SOCKET_DIR"]
