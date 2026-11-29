#!/usr/bin/env python3
"""End-to-end reference-app discovery tests for manga-studio. No GTK/display."""
import configparser
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
CLI_SRC = REPO_ROOT / "cli" / "src"
if str(CLI_SRC) not in sys.path:
    sys.path.insert(0, str(CLI_SRC))

import colab.scaffold as SC  # noqa: E402
import colab.schema as SCH  # noqa: E402


class TestMangaStudioAdapter(unittest.TestCase):
    def test_manifest_discovered(self):
        man = SCH.load_app_manifests()
        self.assertIn("manga-studio", man)
        m = man["manga-studio"]
        self.assertTrue(m["waypipe_gui"])
        for op in ("parse", "enqueue", "render_layout", "export_photocraft"):
            self.assertIn(op, m["operations"])

    def test_launch_waypipe_zero_hardcode(self):
        import tempfile
        tmp = tempfile.mkdtemp()
        launcher = os.path.join(tmp, "waypipe-launch.sh")
        with open(launcher, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(launcher, 0o755)
        target = os.path.join(tmp, "ch01.story.md")
        with open(target, "w") as f:
            f.write("test")
        calls = []
        with mock.patch.object(SC, "WAYPIPE_LAUNCHER", launcher), \
             mock.patch.object(SC.shutil, "which", lambda b: None), \
             mock.patch.object(SC.subprocess, "Popen",
                               lambda cmd, **k: calls.append(cmd) or mock.Mock()):
            res = SC.launch_app("manga-studio", target, waypipe_host="bl")
        self.assertEqual(res["cmd"], [launcher, "bl", "pixos-manga-studio", target])
        envp = target + ".pixos.json"
        self.assertTrue(os.path.isfile(envp))
        with open(envp) as f:
            self.assertEqual(json.load(f)["app_binding"]["primary_app"], "manga-studio")

    def test_pipeline_validates(self):
        flow = REPO_ROOT / "pipelines" / "flows" / "manga-chapter-redraw.json"
        with open(flow) as f:
            spec = json.load(f)
        res = SC.validate_workflow(spec)
        self.assertTrue(res["valid"], res.get("errors"))

    def test_desktop_entry_parses(self):
        cp = configparser.RawConfigParser()
        cp.read(REPO_ROOT / "desktop" / "studio" / "pixos-manga-studio.desktop")
        self.assertEqual(cp["Desktop Entry"]["Name"], "PixOS Manga Studio")
        self.assertEqual(cp["Desktop Entry"]["Exec"], "pixos-manga-studio %F")

    def test_launcher_syntax_and_exec(self):
        launcher = REPO_ROOT / "cli" / "agent-bin" / "pixos-manga-studio"
        self.assertTrue(os.access(launcher, os.X_OK))
        r = subprocess.run(["bash", "-n", str(launcher)], capture_output=True)
        self.assertEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
