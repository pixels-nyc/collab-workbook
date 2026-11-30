#!/usr/bin/env python3
"""test_asset_pipeline_hub.py — headless checks for the GTK4 Asset Pipeline hub.

Zero live GTK/display required: gi imports stay inside build()/run().
"""
import ast
import configparser
import os
import stat
import sys

import pytest

STUDIO_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.join(STUDIO_DIR, "..", "..")


def _load_hub(name="asset_hub"):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        name, os.path.join(STUDIO_DIR, "pixos_asset_pipeline_hub.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_headless_import_and_syntax():
    src = open(os.path.join(STUDIO_DIR,
                            "pixos_asset_pipeline_hub.py")).read()
    ast.parse(src)  # syntax check
    hub = _load_hub()  # must not require a display at import
    assert hub.APP_ID == "org.pixos.AssetPipeline"
    assert hub.TITLE == "PixOS Asset Pipeline Management"
    assert hub.parse_args(["--tab", "scorer"]).tab == "scorer"


def test_desktop_entry_keys():
    cfg = configparser.ConfigParser()
    cfg.read(os.path.join(STUDIO_DIR, "pixos-asset-pipeline.desktop"))
    assert cfg["Desktop Entry"]["Type"] == "Application"
    assert cfg["Desktop Entry"]["Name"] == \
        "PixOS Asset Pipeline Management"
    assert cfg["Desktop Entry"]["Exec"] == "pixos-asset-pipeline-hub"
    assert cfg["Desktop Entry"]["StartupWMClass"] == "org.pixos.AssetPipeline"


def test_launcher_executable_and_syntax():
    import subprocess as _sp
    p = os.path.join(REPO_ROOT, "cli", "agent-bin",
                      "pixos-asset-pipeline-hub")
    assert os.path.isfile(p)
    assert os.access(p, os.X_OK)
    assert _sp.run(["bash", "-n", p]).returncode == 0
    assert "pixos_asset_pipeline_hub.py" in open(p).read()


def test_criteria_loader_and_exclusion(monkeypatch):
    hub = _load_hub("asset_hub2")
    crit, _excl = hub.load_scoring_criteria()
    assert "IP-present" in crit and "IP-not-present" in crit
    assert hub.toggle_criteria(["IP-present"], "IP-not-present",
                               [["IP-present", "IP-not-present"]]) == \
        ["IP-not-present"]
    assert hub.toggle_criteria(["IP-not-present"], "IP-present",
                               [["IP-present", "IP-not-present"]]) == \
        ["IP-present"]
    assert hub.toggle_criteria(["IP-present"], "IP-present",
                               [["IP-present", "IP-not-present"]]) == []
    # Rubrics file present: dynamic load path.
    import json as _j, tempfile as _t
    with _t.TemporaryDirectory() as d:
        os.makedirs(os.path.join(d, "config", "schemas"))
        rub = {"visual_criteria": ["IP-present", "IP-not-present", "custom-x"],
               "mutually_exclusive": [["IP-present", "IP-not-present"]]}
        with open(os.path.join(d, "config", "schemas",
                               "scoring_rubrics.json"), "w") as f:
            _j.dump(rub, f)
        monkeypatch.setattr(hub, "_repo_root", lambda: d)
        c2, e2 = hub.load_scoring_criteria()
        assert "custom-x" in c2 and e2 == [("IP-present", "IP-not-present")]
    # Apps + flows discovered dynamically (may be empty on slim checkouts).
    assert isinstance(hub.load_app_manifests(), list)
    assert isinstance(hub.list_flow_templates(), list)


def test_format_app_row_and_portal_snapshot():
    hub = _load_hub("asset_hub3")
    nod_row = hub.format_app_row({
        "id": "nod",
        "name": "Nod Personal Agent Control Surface",
        "role": "primary_hub",
        "launch_mode": "tailscale_link",
        "capabilities": ["durable-queue", "vault"],
        "url": "https://bl.tailfb5960.ts.net:4310",
    })
    assert nod_row["is_primary"] is True
    assert "primary_hub" in nod_row["subtitle"]
    assert "durable-queue" in nod_row["subtitle"]
    legacy_row = hub.format_app_row({
        "id": "blender",
        "binaries": ["blender"],
        "operations": ["render", "rig"],
    })
    assert legacy_row["is_primary"] is False
    assert "blender" in legacy_row["subtitle"]
    snap = hub.load_portal_snapshot()
    assert isinstance(snap.get("apps"), list) and isinstance(snap.get("nodes"), list)


def test_kpi_filter_and_media_helpers(tmp_path):
    hub = _load_hub("asset_hub4")
    kpis = hub.build_kpi_metrics(
        capsule={"burn_per_hr": 1.25, "active_gpus": 2, "pending_gates": 1},
        portal_snap={"nodes": [{"host": "bl", "online": True}, {"host": "tp", "online": False}]},
    )
    by_id = {k["id"]: k for k in kpis}
    assert by_id["burn"]["value"] == "1.25"
    assert by_id["fleet"]["value"] == "1/2"
    assert by_id["gates"]["tone"] == "warn"

    sample_apps = [
        {"id": "nod", "name": "Nod Hub", "role": "primary_hub", "capabilities": ["vault"]},
        {"id": "orca", "name": "Orca", "role": "agent_ui", "capabilities": ["git-worktrees"]},
    ]
    assert [a["id"] for a in hub.filter_apps(sample_apps, query="worktree")] == ["orca"]
    assert [a["id"] for a in hub.filter_apps(sample_apps, role_filter="primary_hub")] == ["nod"]

    img1 = tmp_path / "seed42.png"
    img1.write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "ignore.txt").write_text("nope")
    found = hub.scan_media_inbox(media_dir=str(tmp_path), limit=5)
    assert len(found) == 1 and found[0].endswith("seed42.png")
    assert hub.SHORTCUT_TABS["1"] == "overview" and hub.SHORTCUT_TABS["4"] == "apps"
