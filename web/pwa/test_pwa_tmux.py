#!/usr/bin/env python3
"""test_pwa_tmux.py — Unit tests for PWA tmux socket routing.

Regression coverage for the mobile-control fixes:
- tmux_prefix_for honors agent sockets (~/.config/tmux/sockets) via -S,
  falls back to -L for /tmp names, and bare tmux for default.
- No function-local `import urllib.parse` remains to shadow the module
  global inside the request handler (the /api/tmux/sessions 400 bug).
"""
import ast
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PWA_APP = Path(__file__).resolve().parent / "app.py"


def load_pwa():
    spec = importlib.util.spec_from_file_location("pwa_app", str(PWA_APP))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["pwa_app"] = mod
    saved_stderr = sys.stderr
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    finally:
        # app.py rebinds sys.stderr to /tmp/pwa_error.log at import; restore
        # so the test runner's own result stream stays visible.
        sys.stderr = saved_stderr
    return mod


pwa = load_pwa()


class TestTmuxPrefixFor(unittest.TestCase):
    def test_default_returns_bare_tmux(self):
        self.assertEqual(pwa.tmux_prefix_for(None), ["tmux"])
        self.assertEqual(pwa.tmux_prefix_for("default"), ["tmux"])
        self.assertEqual(pwa.tmux_prefix_for(""), ["tmux"])

    def test_agent_socket_uses_dash_s(self):
        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / "muse"
            sock.touch()
            with patch.object(pwa, "AGENT_SOCKET_DIR", tmp):
                self.assertEqual(pwa.tmux_prefix_for("muse"),
                                 ["tmux", "-S", str(sock)])

    def test_tmp_name_uses_dash_l(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(pwa, "AGENT_SOCKET_DIR", tmp):
                self.assertEqual(pwa.tmux_prefix_for("weird"),
                                 ["tmux", "-L", "weird"])


class TestNoShadowingImports(unittest.TestCase):
    def test_no_local_urllib_parse_imports(self):
        tree = ast.parse(PWA_APP.read_text())
        offenders = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for child in ast.walk(node):
                    if isinstance(child, ast.Import):
                        for alias in child.names:
                            if alias.name == "urllib.parse":
                                offenders.append(
                                    f"{node.name}:{child.lineno}")
        self.assertEqual(offenders, [])


class TestNormalizeSockName(unittest.TestCase):
    def test_defaults(self):
        self.assertIsNone(pwa.normalize_sock_name(None))
        self.assertIsNone(pwa.normalize_sock_name(""))
        self.assertIsNone(pwa.normalize_sock_name("default"))
        self.assertEqual(pwa.normalize_sock_name("muse"), "muse")


if __name__ == "__main__":
    unittest.main()
