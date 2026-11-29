"""Unit tests for manifest-driven apps (zero Python edits for new apps)."""
import ast
import json
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "cli" / "src"))
sys.path.insert(0, str(Path(__file__).parent.parent))
import compute.capsule_state as CS


def _write_manifest(root, name, manifest):
    d = Path(root) / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "manifest.json").write_text(json.dumps(manifest))
    return str(root)


def _armor_manifest():
    return {
        "name": "armorpaint",
        "binaries": ["armorpaint"],
        "protocols": ["cli"],
        "input_types": ["raster_flat"],
        "output_types": ["raster_flat"],
        "operations": {"bake": ["{bin}", "--bake", "{input}", "{output}"]},
        "launch_args": ["--open", "{target}"],
        "waypipe_gui": True,
        "headless": True,
    }


def test_new_app_zero_code_onboarding(tmp_path, monkeypatch):
    import colab.schema as S
    import colab.scaffold as SC
    sys_dir = _write_manifest(tmp_path / "sys", "armorpaint", _armor_manifest())
    man = S.load_app_manifests([sys_dir])
    assert man["armorpaint"]["gui_binary"] == "armorpaint"
    assert man["armorpaint"]["launch_args"] == ["--open", "{target}"]
    matrix = S.get_app_matrix([sys_dir])
    assert "armorpaint" in matrix
    assert "bake" in matrix["armorpaint"].operations
    flow = {"stages": [{"id": "b", "runner": "armorpaint", "op": "bake",
                        "out": "b.png"}]}
    with mock.patch.object(S, "load_app_manifests", return_value=man):
        res = SC.validate_workflow(flow)
        assert res["valid"] is True, res["errors"]
    monkeypatch.setattr(SC.shutil, "which",
                        lambda b: f"/usr/bin/{b}" if b == "armorpaint" else None)
    calls = []
    monkeypatch.setattr(SC.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd) or mock.Mock())
    monkeypatch.setattr(SC, "_load_manifests", lambda sd=None: man)
    src = tmp_path / "a.png"
    src.write_bytes(b"P")
    out = tmp_path / "b.png"
    got = SC.dispatch_stage({"job_id": "j", "prompt": "p"},
                            {"id": "b", "runner": "armorpaint", "op": "bake"},
                            str(src), str(out))
    assert got == str(out)
    assert calls[0] == ["/usr/bin/armorpaint", "--bake", str(src), str(out)]
    import colab.schema as S2
    assert json.loads((Path(str(out) + ".pixos.json")).read_text())["lineage"]["stage_id"] == "b"


def test_user_override_wins(tmp_path):
    import colab.schema as S
    sys_dir = _write_manifest(tmp_path / "sys", "armorpaint", _armor_manifest())
    over = dict(_armor_manifest())
    over["binaries"] = ["armorpaint-custom"]
    over["launch_args"] = ["--custom-open", "{target}"]
    usr_dir = _write_manifest(tmp_path / "usr", "armorpaint", over)
    man = S.load_app_manifests([sys_dir, usr_dir])
    assert man["armorpaint"]["binaries"] == ["armorpaint-custom"]
    assert man["armorpaint"]["launch_args"] == ["--custom-open", "{target}"]


def test_launch_waypipe_and_envelope(tmp_path, monkeypatch):
    import colab.scaffold as SC
    sys_dir = _write_manifest(tmp_path / "sys", "armorpaint", _armor_manifest())
    import colab.schema as S
    man = S.load_app_manifests([sys_dir])
    launcher = tmp_path / "waypipe-launch.sh"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o755)
    monkeypatch.setattr(SC, "WAYPIPE_LAUNCHER", str(launcher))
    monkeypatch.setattr(SC.shutil, "which", lambda b: None)
    calls = []
    monkeypatch.setattr(SC.subprocess, "Popen",
                        lambda cmd, **k: calls.append(cmd) or mock.Mock())
    monkeypatch.setattr(SC, "_load_manifests", lambda sd=None: man)
    psd = tmp_path / "hero.psd"
    psd.write_bytes(b"PSD")
    res = SC.launch_app("armorpaint", str(psd), waypipe_host="bl",
                        search_dirs=[sys_dir])
    assert res["cmd"] == [str(launcher), "bl", "armorpaint",
                          "--open", str(psd)]
    envp = Path(str(psd) + ".pixos.json")
    assert json.loads(envp.read_text())["app_binding"]["primary_app"] == "armorpaint"


def test_capsule_stats_fast(tmp_path, monkeypatch):
    colab = tmp_path / "c"
    colab.mkdir()
    (colab / "queues.jsonl").write_text('{"file_type": "raster_flat"}\n')
    import sqlite3
    con = sqlite3.connect(colab / "catalog.db")
    con.execute("CREATE TABLE models (id TEXT, poi INT, eval_status TEXT)")
    con.execute("INSERT INTO models VALUES ('a', 0, 'promoted')")
    con.execute("CREATE TABLE model_evals (id INTEGER PRIMARY KEY, m TEXT)")
    con.commit()
    con.close()
    monkeypatch.setenv("PIX_COLAB_DIR", str(colab))
    t0 = time.monotonic()
    st = CS.collect_capsule_state()
    assert (time.monotonic() - t0) * 1000 < 100
    assert st["counts"]["promoted_models"] == 1
    assert st["boot_overhead_warn"] is True


def test_popover_dynamic_syntax():
    here = Path(__file__).parent.parent.parent.parent
    pop = here / "gtk" / "views" / "studio_capsule_popover.py"
    src = pop.read_text()
    ast.parse(src)
    assert "load_app_manifests" in src
    assert "GUI_BINARIES" not in src and "APP_STRIP" not in src
    assert "if app_name ==" not in src
