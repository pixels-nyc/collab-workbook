#!/usr/bin/env python3
"""Headless tests for the inpaint canvas. No display needed."""
import ast
import configparser
import importlib.util
import os
import struct
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CLI_SRC = REPO_ROOT / "cli" / "src"
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

VIEW = REPO_ROOT / "gtk" / "views" / "inpaint_canvas_view.py"


def _load():
    spec = importlib.util.spec_from_file_location("inpaint_canvas_view", VIEW)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["inpaint_canvas_view"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestHeadlessImport(unittest.TestCase):
    def test_syntax_and_import(self):
        tree = ast.parse(VIEW.read_text())
        names = {n.name for n in ast.walk(tree)
                 if isinstance(n, (ast.ClassDef, ast.FunctionDef))}
        for want in ("MaskState", "build_inpaint_widget", "queue_inpaint_job",
                     "stage_and_sync_image"):
            self.assertIn(want, names)
        mod = _load()
        self.assertTrue(hasattr(mod, "MaskState"))


class TestMaskState(unittest.TestCase):
    def test_stroke_undo_redo_invert(self):
        mod = _load()
        m = mod.MaskState(64, 48)
        m.begin_stroke("brush", 6, 10, 10)
        m.extend_stroke(12, 12)
        self.assertEqual(len(m.strokes[0]["points"]), 2)
        self.assertTrue(m.undo())
        self.assertFalse(m.strokes)
        self.assertTrue(m.redo())
        self.assertEqual(len(m.strokes), 1)
        m.invert()
        self.assertTrue(m.inverted)
        m.clear()
        self.assertFalse(m.strokes or m.redo_stack or m.inverted)

    def test_export_exact_dimensions(self):
        import tempfile
        mod = _load()
        m = mod.MaskState(64, 48)
        m.begin_stroke("brush", 6, 32, 24)
        m.extend_stroke(40, 24)
        out = os.path.join(tempfile.mkdtemp(), "mask.png")
        mod.MaskState(64, 48).export_binary_mask_png(out)  # empty-mask baseline
        m.export_binary_mask_png(out)
        with open(out, "rb") as f:
            data = f.read()
        self.assertTrue(data.startswith(b"\x89PNG"))
        w, h = struct.unpack(">II", data[16:24])
        self.assertEqual((w, h), (64, 48))


class TestManifest(unittest.TestCase):
    def test_discovered(self):
        from colab import schema as S
        man = S.load_app_manifests()
        self.assertIn("pixos-inpaint", man)
        self.assertTrue(man["pixos-inpaint"]["waypipe_gui"])


class TestLauncherDesktop(unittest.TestCase):
    def test_launcher(self):
        import subprocess
        p = REPO_ROOT / "cli" / "agent-bin" / "pixos-inpaint"
        self.assertTrue(os.access(p, os.X_OK))
        self.assertEqual(subprocess.run(["bash", "-n", str(p)]).returncode, 0)

    def test_desktop(self):
        cp = configparser.RawConfigParser()
        cp.read(REPO_ROOT / "desktop" / "studio" / "pixos-inpaint.desktop")
        self.assertEqual(cp["Desktop Entry"]["Name"], "PixOS Inpaint Canvas")
        self.assertEqual(cp["Desktop Entry"]["Exec"], "pixos-inpaint %F")


if __name__ == "__main__":
    unittest.main()
