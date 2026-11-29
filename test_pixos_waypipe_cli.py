#!/usr/bin/env python3
"""Unit tests for first-class `pixos waypipe` CLI dispatch (open/launch/ps/kill/doctor)."""

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

CLI_SRC = Path(__file__).resolve().parent.parent.parent / "src"
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

PIXOS = CLI_SRC / "pixos" / "pixos.py"


def load_do_waypipe():
    spec = importlib.util.spec_from_file_location("pixos_waypipe_cli", PIXOS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.do_waypipe


class TestPixosWaypipeCLI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.do_waypipe = staticmethod(load_do_waypipe())

    def test_help_lists_all_subcommands(self):
        with patch("builtins.print") as p:
            rc = self.do_waypipe([])
        self.assertEqual(rc, 0)
        text = " ".join(str(c.args[0]) for c in p.call_args_list)
        for sub in ("open", "launch", "ps", "kill", "doctor"):
            self.assertIn(sub, text)

    def test_unknown_subcommand_errors(self):
        with patch("builtins.print"):
            rc = self.do_waypipe(["frobnicate"])
        self.assertEqual(rc, 1)

    def test_open_requires_app(self):
        with patch("builtins.print"):
            rc = self.do_waypipe(["open", "bl"])
        self.assertEqual(rc, 2)

    def test_open_delegates_to_launcher(self):
        fake_bus = MagicMock()
        fake_bus.launch_waypipe_app.return_value = {"status": "ok", "session_id": "wp-1"}
        with patch.dict(sys.modules, {"bus.waypipe_launcher": fake_bus}):
            with patch("builtins.print"):
                rc = self.do_waypipe(["open", "bl", "foot"])
        self.assertEqual(rc, 0)
        fake_bus.launch_waypipe_app.assert_called_once()
        _, kwargs = fake_bus.launch_waypipe_app.call_args
        self.assertEqual(kwargs["target_host"], "bl")

    def test_open_launcher_error_is_failure(self):
        fake_bus = MagicMock()
        fake_bus.launch_waypipe_app.return_value = {"status": "error", "error": "nope"}
        with patch.dict(sys.modules, {"bus.waypipe_launcher": fake_bus}):
            with patch("builtins.print"):
                rc = self.do_waypipe(["open", "bl", "foot"])
        self.assertEqual(rc, 1)

    def test_ps_json(self):
        fake_bus = MagicMock()
        fake_bus.list_active_sessions.return_value = [{"session_id": "wp-1"}]
        with patch.dict(sys.modules, {"bus.waypipe_launcher": fake_bus}):
            with patch("builtins.print") as p:
                rc = self.do_waypipe(["ps", "--json"])
        self.assertEqual(rc, 0)
        self.assertIn("wp-1", p.call_args[0][0])

    def test_kill_needs_id(self):
        with patch("builtins.print"):
            rc = self.do_waypipe(["kill"])
        self.assertEqual(rc, 2)

    def test_kill_delegates(self):
        fake_bus = MagicMock()
        fake_bus.terminate_session.return_value = {"status": "ok", "message": "gone"}
        with patch.dict(sys.modules, {"bus.waypipe_launcher": fake_bus}):
            with patch("builtins.print"):
                rc = self.do_waypipe(["kill", "wp-1"])
        self.assertEqual(rc, 0)
        fake_bus.terminate_session.assert_called_once_with("wp-1")


if __name__ == "__main__":
    unittest.main()
