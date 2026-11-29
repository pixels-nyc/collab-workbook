#!/usr/bin/env python3
"""test_desktop_install.py — installer dry-run, prefix symlinks, syntax."""
import os
import subprocess as _sp

import pytest

SCRIPTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "..", "..", "..", "scripts")
INSTALLER = os.path.join(SCRIPTS_DIR, "install-asset-pipeline-desktop.sh")


def test_bash_syntax():
    r = _sp.run(["bash", "-n", INSTALLER])
    assert r.returncode == 0


def test_dry_run_prints_without_touching(tmp_path):
    r = _sp.run(["bash", INSTALLER, "--dry-run", "--prefix", str(tmp_path)],
                capture_output=True, text=True)
    assert r.returncode == 0
    assert "dry-run" in r.stdout
    assert "capsule_state --json" in r.stdout
    assert "studio_capsule_popover.py" in r.stdout
    assert "pixos-asset-pipeline-hub" in r.stdout
    # Dry run creates nothing.
    assert list(tmp_path.iterdir()) == []


def test_prefix_symlinks_bins_and_desktop(tmp_path):
    r = _sp.run(["bash", INSTALLER, "--prefix", str(tmp_path)],
                capture_output=True, text=True)
    assert r.returncode == 0
    bindir = tmp_path / ".local" / "bin"
    appsdir = tmp_path / ".local" / "share" / "applications"
    for exe in ("pixos-studio", "pixos-asset-pipeline-hub"):
        link = bindir / exe
        assert link.is_symlink(), exe
        assert os.access(link, os.X_OK)
    # pixos-manga-studio not merged yet in Agent 1 tree: skipped, not fatal.
    for dt in ("pixos-asset-pipeline.desktop",):
        link = appsdir / dt
        assert link.is_symlink(), dt
    # Idempotent: second run keeps the same links.
    r2 = _sp.run(["bash", INSTALLER, "--prefix", str(tmp_path)],
                 capture_output=True, text=True)
    assert r2.returncode == 0
    assert "already linked" in r2.stdout
