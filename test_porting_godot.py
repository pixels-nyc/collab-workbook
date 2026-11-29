"""Unit tests for Unity->Godot porting: audit, promo scene, adapters, bridge args."""
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.port_audit as PA
import colab.scaffold as SC


def _mock_unity(tmp_path):
    (tmp_path / "hero.fbx").write_bytes(b"FBX")
    (tmp_path / "tex.png").write_bytes(b"PNG")
    (tmp_path / "hero.mat").write_text("Shader: URP/Lit, _BaseMap")
    (tmp_path / "fx.shader").write_text("Shader \"Custom/FX\" {}")
    (tmp_path / "Rig.cs").write_text(
        "using UnityEngine;\nusing Cinemachine;\nusing DOTween;\n"
        "public class Rig : MonoBehaviour {}\n")
    (tmp_path / "Data.cs").write_text(
        "using OdinInspector;\npublic class Data : ScriptableObject {}\n")
    (tmp_path / "plugin.dll").write_bytes(b"DLL")
    return tmp_path


def test_audit_separates_buckets(tmp_path):
    root = _mock_unity(tmp_path)
    rep = PA.audit_unity_export(str(root))
    assert "hero.fbx" in rep["auto_portable"]
    assert "tex.png" in rep["auto_portable"]
    assert {e["path"] for e in rep["shader_remap"]} == {"hero.mat", "fx.shader"}
    by_path = {e["path"]: e for e in rep["plugin_shim_needed"]}
    assert set(by_path) == {"Rig.cs", "Data.cs", "plugin.dll"}
    assert by_path["Rig.cs"]["classes"] == ["Rig : MonoBehaviour"]
    assert sorted(by_path["Rig.cs"]["plugins"]) == ["Cinemachine", "DOTween"]
    assert "Cinemachine" in rep["plugin_equivalents"]
    assert rep["summary"]["readiness_pct"] < 100.0
    assert "assetripper:audit_port" in rep["summary"]["recommended_stages"]


def test_promo_scene_files(tmp_path):
    glb = tmp_path / "prop.glb"
    glb.write_bytes(b"GLB")
    out = tmp_path / "promo"
    res = PA.generate_godot_promo_scene(str(glb), str(out))
    tscn = Path(res["tscn"]).read_text()
    gd = Path(res["script"]).read_text()
    assert "orbit_cam.gd" in tscn and "prop.glb" in tscn
    assert "AnimationPlayer" in gd and "_process" in gd


def test_new_goals_validate():
    spec = SC.scaffold_workflow("unity-to-godot", "")
    res = SC.validate_workflow(spec)
    assert res["valid"] is True, ("unity-to-godot", res["errors"])
    spec2 = SC.scaffold_workflow("godot-promo-reel", "prop.glb")
    res2 = SC.validate_workflow(spec2)
    assert res2["valid"] is True, ("godot-promo-reel", res2["errors"])


def test_godot_adapter_commands(tmp_path, monkeypatch):
    import colab.schema as S
    assert "render_promo" in S.APP_MATRIX["godot"].operations
    assert "assetripper" in S.APP_MATRIX
    calls = []
    monkeypatch.setattr(SC.shutil, "which", lambda b: f"/usr/bin/{b}")
    monkeypatch.setattr(SC.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd) or mock.Mock())
    movie = tmp_path / "promo.mp4"
    glb = tmp_path / "m.glb"
    glb.write_bytes(b"G")
    job = {"job_id": "j", "prompt": "p"}
    st = {"id": "promo", "runner": "godot", "op": "render_promo",
          "scene_dir": str(tmp_path / "stage"), "to_mp4": False}
    out = SC.dispatch_stage(job, st, str(glb), str(movie))
    headless = [c for c in calls if "--headless" in c]
    assert headless == []
    write_movie = [c for c in calls if "--write-movie" in c]
    assert write_movie and "--fixed-fps" in write_movie[0]
    st2 = {"id": "imp", "runner": "godot", "op": "headless_import",
           "project_dir": str(tmp_path)}
    SC.dispatch_stage(job, st2, str(glb), str(tmp_path / "import.ok"))
    assert any("--headless" in c and "--import" in c for c in calls)
    # interactive editor via waypipe launcher
    monkeypatch.setattr(SC, "WAYPIPE_LAUNCHER", "/tmp/fake-launch.sh")
    Path("/tmp/fake-launch.sh").write_text("#!/bin/sh\n")
    import os as _os
    _os.chmod("/tmp/fake-launch.sh", 0o755)
    waited = []
    monkeypatch.setattr(SC, "_launch_gui_and_wait",
                        lambda cmd, watch, host=None, **k: waited.append((cmd, watch, host)) or watch)
    st3 = {"id": "ed", "runner": "godot", "op": "interactive_editor",
           "project_dir": str(tmp_path), "waypipe_host": "bl"}
    SC.dispatch_stage(job, st3, str(glb), str(tmp_path / "ed.ok"))
    assert waited and waited[0][2] == "bl"
    assert waited[0][0][0] == "/usr/bin/godot" and "--editor" in waited[0][0]
    # real launcher prepend path (proc exits immediately -> returns watch)
    monkeypatch.undo()
    monkeypatch.setattr(SC, "WAYPIPE_LAUNCHER", "/tmp/fake-launch.sh")
    monkeypatch.setattr(SC.shutil, "which", lambda b: f"/usr/bin/{b}")
    real_calls = []
    monkeypatch.setattr(SC.subprocess, "Popen",
                        lambda cmd, **k: real_calls.append(cmd) or mock.Mock(
                            poll=lambda: 0))
    watch = tmp_path / "w.txt"
    watch.write_text("x")
    got = SC._launch_gui_and_wait(["/usr/bin/godot", "--editor"], str(watch),
                                  "bl")
    assert got == str(watch) and real_calls[0][0] == "/tmp/fake-launch.sh"


def test_assetripper_audit_port_zero_cu(tmp_path, monkeypatch):
    root = _mock_unity(tmp_path)
    monkeypatch.setattr(SC.shutil, "which", lambda b: "/usr/bin/AssetRipper")
    out = tmp_path / "audit.json"
    res_path = SC.dispatch_stage(
        {"job_id": "j", "prompt": "p"},
        {"id": "a", "runner": "assetripper", "op": "audit_port",
         "input": str(root)},
        "", str(out))
    rep = json.loads(Path(res_path).read_text())
    assert rep["summary"]["total_files"] >= 6


def test_bridge_arg_parsing():
    sys.path.insert(0, str(Path(__file__).parent / "bridges"))
    import unity_fbx_to_godot_glb as B
    cfg = B.parse_bridge_args(["--", "a.fbx", "b.glb", "--scale=2.0"])
    assert cfg == {"in_fbx": "a.fbx", "out_glb": "b.glb", "scale": 2.0,
                   "apply_transforms": True}
    cfg2 = B.parse_bridge_args(["x.fbx", "y.glb", "--apply-transforms=0"])
    assert cfg2["apply_transforms"] is False
    with pytest.raises(SystemExit):
        B.parse_bridge_args(["only-one.fbx"])
