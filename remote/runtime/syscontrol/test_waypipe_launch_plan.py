#!/usr/bin/env python3
"""Unit tests for unified Waypipe launch planning, single-RTT bootstrap,
ControlMaster separation, and incremental app-scan fingerprinting.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

SYSCONTROL_DIR = Path(__file__).resolve().parent
if str(SYSCONTROL_DIR) not in sys.path:
    sys.path.insert(0, str(SYSCONTROL_DIR))

import waypipe_app_discovery as wad
import waypipe_launch_plan as wlp
import waypipe_preflight as wpf


class TestLaunchPlan(unittest.TestCase):
    def test_build_launch_plan_pure_and_argv(self):
        plan = wlp.build_launch_plan(
            target_host="bl",
            app_cmd="chromium --new-window",
            compression="lz4",
            video="h264",
            bpf=2500000,
            threads=4,
            remote_node="/dev/dri/renderD128",
            secctx=True,
            debug=True,
        )
        self.assertIsInstance(plan, wlp.LaunchPlan)
        self.assertEqual(plan.target_host, "bl")
        self.assertEqual(plan.app_base, "chromium")
        self.assertEqual(plan.compression, "lz4")
        self.assertEqual(plan.video_codec, "h264")
        argv = plan.build_argv()
        self.assertEqual(argv[0], "waypipe")
        self.assertIn("--debug", argv)
        self.assertIn("--compress=lz4", argv)
        self.assertIn("--video=h264,bpf=2500000", argv)
        self.assertIn("--threads", argv)
        self.assertIn("--remote-node", argv)
        self.assertIn("--secctx", argv)
        self.assertIn("org.pixos.remote.bl", argv)
        self.assertIn("ssh", argv)
        self.assertIn("ControlMaster=no", argv)
        self.assertEqual(argv[-2:], ["bl", "chromium --new-window"])

    def test_control_vs_data_ssh_separation(self):
        ctrl = wlp.build_control_ssh_opts()
        data = wlp.build_data_ssh_opts()
        self.assertIn("ControlMaster=auto", ctrl)
        self.assertIn("ControlPersist=120", ctrl)
        self.assertTrue(
            any(tok.startswith("ControlPath=") and "ssh-ctl-%C" in tok for tok in ctrl),
            f"Expected ssh-ctl-%C ControlPath in {ctrl}",
        )
        self.assertIn("ControlMaster=no", data)
        self.assertNotIn("ControlMaster=auto", data)

    def test_remote_waypipe_path_resolution_not_hardcoded(self):
        expr = wlp.resolve_remote_waypipe_cmd()
        self.assertIn("command -v waypipe", expr)
        self.assertIn("$HOME/.local/bin/waypipe", expr)
        self.assertNotIn("/home/super", expr)


class TestSingleRttBootstrap(unittest.TestCase):
    def test_bootstrap_script_combines_preflight_lock_rtp_and_env(self):
        script = wlp.build_single_rtt_bootstrap_script(
            "obsidian",
            "obsidian",
            check_rtp_sink=True,
            probe_version=False,
        )
        self.assertIn("export PATH=\"$HOME/.local/bin:$PATH\"", script)
        self.assertIn("SingletonLock", script)
        self.assertIn("command -v obsidian", script)
        self.assertIn("command -v waypipe", script)
        self.assertIn("waypipe_rtp_sink", script)
        self.assertIn("RTP_SINK:", script)
        self.assertIn("XDG_RUNTIME:", script)

    def test_parse_single_rtt_bootstrap_output(self):
        raw = "\n".join([
            "HOME:/home/alice",
            "XDG_RUNTIME:/run/user/1000",
            "CLEARED",
            "BIN:/usr/bin/obsidian",
            "VER_RC:skip",
            "VER_OUT:",
            "WAYPIPE:yes",
            "WP_BIN:/home/alice/.local/bin/waypipe",
            "RTP_SINK:yes",
        ])
        parsed = wlp.parse_single_rtt_bootstrap_output(raw)
        self.assertEqual(parsed["remote_home"], "/home/alice")
        self.assertEqual(parsed["xdg_runtime"], "/run/user/1000")
        self.assertEqual(parsed["lock_status"], "cleared")
        self.assertEqual(parsed["binary"], "/usr/bin/obsidian")
        self.assertTrue(parsed["waypipe"])
        self.assertEqual(parsed["waypipe_bin"], "/home/alice/.local/bin/waypipe")
        self.assertTrue(parsed["rtp_sink"])


class TestIncrementalAppDiscovery(unittest.TestCase):
    def test_fingerprint_unchanged_cache_hit_and_changed_on_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            app_dir = Path(tmp) / "applications"
            icon_dir = Path(tmp) / "icons"
            app_dir.mkdir()
            icon_dir.mkdir()
            (app_dir / "demo.desktop").write_text(
                "[Desktop Entry]\nType=Application\nName=Demo\nExec=sh\n",
                encoding="utf-8",
            )
            fp1 = wad.compute_dir_fingerprint([str(app_dir), str(icon_dir)])
            self.assertEqual(len(fp1), 16)

            # First run with no prev fingerprint -> changed + apps
            code_fresh = wad.build_incremental_remote_app_scan_code("")
            res1 = subprocess.run(
                [sys.executable, "-", str(app_dir), "--icons", str(icon_dir)],
                input=code_fresh,
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            data1 = json.loads(res1.stdout.strip())
            self.assertEqual(data1["status"], "changed")
            self.assertEqual(data1["fingerprint"], fp1)
            self.assertEqual(len(data1["apps"]), 1)

            # Second run with matching fingerprint -> fast unchanged cache hit
            code_inc = wad.build_incremental_remote_app_scan_code(fp1)
            res2 = subprocess.run(
                [sys.executable, "-", str(app_dir), "--icons", str(icon_dir)],
                input=code_inc,
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            data2 = json.loads(res2.stdout.strip())
            self.assertEqual(data2["status"], "unchanged")
            self.assertEqual(data2["fingerprint"], fp1)
            self.assertNotIn("apps", data2)

            # Mutate directory mtime -> changed
            new_mtime = os.stat(app_dir).st_mtime_ns + 5_000_000_000
            os.utime(app_dir, ns=(new_mtime, new_mtime))
            res3 = subprocess.run(
                [sys.executable, "-", str(app_dir), "--icons", str(icon_dir)],
                input=code_inc,
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            data3 = json.loads(res3.stdout.strip())
            self.assertEqual(data3["status"], "changed")
            self.assertNotEqual(data3["fingerprint"], fp1)


class TestNoHardcodedUserPaths(unittest.TestCase):
    def test_owned_modules_have_no_hardcoded_home_super(self):
        repo_root = SYSCONTROL_DIR.parent.parent
        owned = [
            SYSCONTROL_DIR / "waypipe_launch_plan.py",
            SYSCONTROL_DIR / "waypipe_preflight.py",
            SYSCONTROL_DIR / "waypipe_app_discovery.py",
            SYSCONTROL_DIR / "waypipe_dbus_service.py",
            repo_root / "cli" / "src" / "bus" / "waypipe_launcher.py",
            repo_root / "runtime" / "waypipe" / "waypipe_remote_launch.py",
        ]
        for path in owned:
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("/home/super", text, f"Found hardcoded /home/super in {path}")
            self.assertNotIn('["bl", "zb", "inspiron", "tp"]', text, f"Found static host list in {path}")


class TestPreflightDependencyInjection(unittest.TestCase):
    def test_preflight_explicit_di_without_dbus_service(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if "readlink" in " ".join(cmd):
                return SimpleNamespace(returncode=0, stdout="CLEARED\n", stderr="")
            return SimpleNamespace(
                returncode=0,
                stdout="BIN:/usr/bin/obsidian\nVER_RC:0\nVER_OUT:1.0\nWAYPIPE:yes\nWAYPIPE_BIN:/usr/bin/waypipe\n",
                stderr="",
            )

        res = wpf.run_launch_preflight(
            "remote-node",
            "obsidian",
            combined=False,
            is_local_fn=lambda _h: False,
            run_fn=fake_run,
            control_ssh_flags_fn=lambda: ["-o", "BatchMode=yes"],
        )
        self.assertEqual(res["locks"]["status"], "cleared")
        self.assertTrue(res["waypipe_remote"])
        self.assertEqual(res["binary"], "/usr/bin/obsidian")
        self.assertTrue(all(c[0] == "ssh" and "BatchMode=yes" in c for c in calls))


class TestWaypipeDoctorAndCapabilities(unittest.TestCase):
    def test_parse_capabilities_and_filter_flags(self):
        old_ver = "waypipe 0.8.6\nfeatures:\n  lz4: true\n  zstd: false\n  dmabuf: false\n  video: false\n"
        caps = wlp.parse_waypipe_version_capabilities(old_ver)
        self.assertEqual(caps["version"], "0.8.6")
        self.assertFalse(caps["video"])
        self.assertFalse(caps["zstd"])
        self.assertFalse(caps["dmabuf"])
        self.assertFalse(caps["secctx"])
        self.assertFalse(caps["pixos_features"])

        flags = [
            "--debug",
            "--compress=zstd=3",
            "--video=h264,bpf=2500000",
            "--threads", "4",
            "--title-prefix", "[remote:node] ",
            "--remote-node", "/dev/dri/renderD128",
            "--secctx", "org.pixos.remote.node",
        ]
        filtered = wlp.filter_flags_for_remote_capabilities(flags, caps)
        self.assertIn("--debug", filtered)
        self.assertIn("--compress=lz4", filtered)
        self.assertIn("--threads", filtered)
        self.assertIn("4", filtered)
        self.assertFalse(any(f.startswith("--video") for f in filtered))
        self.assertNotIn("--secctx", filtered)
        self.assertNotIn("org.pixos.remote.node", filtered)
        self.assertNotIn("--title-prefix", filtered)
        self.assertNotIn("[remote:node] ", filtered)
        self.assertNotIn("--remote-node", filtered)
        self.assertNotIn("/dev/dri/renderD128", filtered)

        filtered_env = wlp.filter_env_for_remote_capabilities(
            {"PIXOS_CUSTOM": "1", "MOZ_ENABLE_WAYLAND": "1"},
            caps,
        )
        self.assertEqual(filtered_env, {"MOZ_ENABLE_WAYLAND": "1"})

    def test_run_waypipe_doctor_local_and_remote(self):
        def fake_run(cmd, **kwargs):
            if cmd[0] == "waypipe":
                return SimpleNamespace(
                    returncode=0,
                    stdout="waypipe 0.11.3\nfeatures:\n  lz4: true\n  zstd: true\n  dmabuf: true\n  video: true\n",
                    stderr="",
                )
            if cmd[0] == "ssh":
                return SimpleNamespace(
                    returncode=0,
                    stdout="waypipe 0.9.2\nfeatures:\n  lz4: true\n  zstd: true\n  dmabuf: true\n  video: false\n",
                    stderr="",
                )
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        with patch("waypipe_device_env.detect_gpu_vendor", return_value="intel"), \
             patch("waypipe_audio_transport.local_rtp_opus_available", return_value=True), \
             patch("shutil.which", return_value="/usr/bin/pactl"), \
             patch("glob.glob", return_value=["/dev/dri/renderD128"]):
            doc = wlp.run_waypipe_doctor("peer-a", env={"SWAYSOCK": "/tmp/sway.sock"}, run_fn=fake_run)

        self.assertTrue(doc["ok"])
        self.assertEqual(doc["host"], "peer-a")
        self.assertEqual(doc["waypipe_version"]["local"], "waypipe 0.11.3")
        self.assertEqual(doc["waypipe_version"]["remote"], "waypipe 0.9.2")
        self.assertEqual(doc["gpu_vendor"], "intel")
        self.assertEqual(doc["drm_render_nodes"], ["/dev/dri/renderD128"])
        self.assertEqual(doc["compositor"]["name"], "sway")
        self.assertTrue(doc["compositor"]["available"])
        self.assertTrue(doc["pipewire_rtp"]["ready"])
        self.assertTrue(doc["pixos_features"]["capability_handshake"])
        self.assertFalse(doc["remote_capabilities"]["video"])


if __name__ == "__main__":
    unittest.main()
