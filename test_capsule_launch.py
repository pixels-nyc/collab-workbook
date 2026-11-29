"""Unit tests for launch_app + enriched capsule state (no binaries/network)."""
import ast
import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "cli" / "src"))
sys.path.insert(0, str(Path(__file__).parent.parent))
import compute.capsule_state as CS


def test_launch_waypipe_creates_envelope(tmp_path, monkeypatch):
    import colab.scaffold as SC
    launcher = tmp_path / "waypipe-launch.sh"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    monkeypatch.setattr(SC, "WAYPIPE_LAUNCHER", str(launcher))
    monkeypatch.setattr(SC.shutil, "which", lambda b: None)
    calls = []
    monkeypatch.setattr(SC.subprocess, "Popen",
                        lambda cmd, **k: calls.append(cmd) or mock.Mock())
    psd = tmp_path / "hero.psd"
    psd.write_bytes(b"PSD")
    res = SC.launch_app("photocraft", str(psd), waypipe_host="bl")
    assert res["cmd"] == [str(launcher), "bl", "photocraft-cli", str(psd)]
    assert res["waypipe_host"] == "bl"
    envp = Path(str(psd) + ".pixos.json")
    assert envp.exists()
    assert json.loads(envp.read_text())["app_binding"]["primary_app"] == "photocraft"


def test_launch_godot_editor_cmd(tmp_path, monkeypatch):
    import colab.scaffold as SC
    monkeypatch.setattr(SC.shutil, "which",
                        lambda b: "/usr/bin/godot" if b == "godot" else None)
    calls = []
    monkeypatch.setattr(SC.subprocess, "Popen",
                        lambda cmd, **k: calls.append(cmd) or mock.Mock())
    d = tmp_path / "proj"
    d.mkdir()
    res = SC.launch_app("godot", str(d))
    assert res["cmd"] == ["/usr/bin/godot", "--path", str(d), "--editor"]
    with pytest.raises(ValueError):
        SC.launch_app("nope")


def test_capsule_enriched_stats(tmp_path, monkeypatch):
    colab = tmp_path / "c"
    colab.mkdir()
    (colab / "queues.jsonl").write_text('{"file_type": "raster_flat"}\n')
    import sqlite3
    con = sqlite3.connect(colab / "catalog.db")
    con.execute("CREATE TABLE models (id TEXT, poi INT, eval_status TEXT)")
    con.execute("INSERT INTO models VALUES ('a', 0, 'promoted')")
    con.execute("INSERT INTO models VALUES ('b', 0, 'candidate')")
    con.execute("INSERT INTO models VALUES ('c', 1, 'promoted')")
    con.execute("CREATE TABLE model_evals (id INTEGER PRIMARY KEY, m TEXT)")
    con.execute("INSERT INTO model_evals (m) VALUES ('x')")
    con.commit()
    con.close()
    monkeypatch.setenv("PIX_COLAB_DIR", str(colab))
    t0 = time.monotonic()
    st = CS.collect_capsule_state()
    assert (time.monotonic() - t0) * 1000 < 100
    assert st["counts"]["promoted_models"] == 1
    assert st["counts"]["recent_evals"] == 1
    assert st["est_batch_cu"] > 0
    assert st["boot_overhead_warn"] is True
    assert "Promoted models: 1" in st["tooltip"]
    assert "Est. batch cost" in st["tooltip"]


def test_popover_syntax():
    here = Path(__file__).parent.parent.parent.parent
    pop = here / "gtk" / "views" / "studio_capsule_popover.py"
    tree = ast.parse(pop.read_text())
    src = pop.read_text()
    assert "boot_overhead_warn" in src
    assert "launch_strip_app" in src and "load_app_manifests" in src
    assert "GUI_BINARIES" not in src and "APP_STRIP" not in src
