"""Unit tests for open-source creative suite adapters (zero real binaries)."""
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.scaffold as SC
import colab.schema as S

OSS_APPS = ["inkscape", "krita", "gimp", "material_maker", "openscad",
            "kdenlive", "sox"]


def _job():
    return {"job_id": "j", "prompt": "p"}


def _which(exe_map):
    return lambda b: exe_map.get(b)


def test_all_oss_apps_registered():
    for app in OSS_APPS:
        assert app in S.APP_MATRIX, app
        assert app in SC.ADAPTERS, app
    assert S.classify_file("a.scad")[0] == "cad_script"
    assert S.classify_file("a.kdenlive")[0] == "video_project"
    assert S.classify_file("a.mid")[0] == "audio_midi"
    assert S.classify_file("a.dds")[0] == "raster_flat"


def test_new_goals_validate():
    for goal in ("ai-icon-to-svg", "llm-scad-to-godot", "ai-texture-to-pbr"):
        spec = SC.scaffold_workflow(goal, "")
        res = SC.validate_workflow(spec)
        assert res["valid"] is True, (goal, res["errors"])


def test_inkscape_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(SC.shutil, "which", _which({"inkscape": "/usr/bin/inkscape"}))
    calls = []
    monkeypatch.setattr(SC.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd) or mock.Mock())
    src = tmp_path / "i.png"
    src.write_bytes(b"P")
    SC.dispatch_stage(_job(), {"id": "v", "runner": "inkscape", "op": "vectorize"},
                      str(src), str(tmp_path / "o.svg"))
    assert calls[0][:2] == ["/usr/bin/inkscape", str(src)]
    assert "object-trace" in calls[0][-1]
    calls.clear()
    SC.dispatch_stage(_job(), {"id": "e", "runner": "inkscape", "op": "export_png",
                               "args": {"dpi": 96}},
                      str(src), str(tmp_path / "o.png"))
    assert "--export-dpi=96" in calls[0] and "--export-type=png" in calls[0]


def test_openscad_and_material_maker(tmp_path, monkeypatch):
    monkeypatch.setattr(SC.shutil, "which", _which({
        "openscad": "/usr/bin/openscad",
        "material_maker": "/usr/bin/material_maker"}))
    calls = []
    monkeypatch.setattr(SC.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd) or mock.Mock())
    src = tmp_path / "p.scad"
    src.write_bytes(b"cube();")
    SC.dispatch_stage(
        _job(), {"id": "c", "runner": "openscad", "op": "compile_scad",
                 "args": {"size": 10}}, str(src), str(tmp_path / "p.stl"))
    assert calls[0] == ["/usr/bin/openscad", "-o", str(tmp_path / "p.stl"),
                        "-D", "size=10", str(src)]
    calls.clear()
    alb = tmp_path / "a.png"
    alb.write_bytes(b"P")
    SC.dispatch_stage(_job(), {"id": "m", "runner": "material_maker",
                               "op": "export_pbr"},
                      str(alb), str(tmp_path / "pbr"))
    assert calls[0][:3] == ["/usr/bin/material_maker", "--export", "-t"]


def test_kdenlive_and_sox(tmp_path, monkeypatch):
    monkeypatch.setattr(SC.shutil, "which", _which({
        "melt": "/usr/bin/melt", "sox": "/usr/bin/sox",
        "fluidsynth": "/usr/bin/fluidsynth"}))
    calls = []
    monkeypatch.setattr(SC.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd) or mock.Mock())
    proj = tmp_path / "t.mlt"
    proj.write_text("<mlt/>")
    SC.dispatch_stage(_job(), {"id": "r", "runner": "kdenlive",
                               "op": "render_timeline"},
                      str(proj), str(tmp_path / "o.mp4"))
    assert calls[0][:2] == ["/usr/bin/melt", str(proj)]
    assert calls[0][-1] == f"avformat:{tmp_path / 'o.mp4'}"
    calls.clear()
    wav = tmp_path / "s.wav"
    wav.write_bytes(b"W")
    SC.dispatch_stage(_job(), {"id": "s", "runner": "sox", "op": "sfx_prep",
                               "args": {"effects": ["norm", "-3"]}},
                      str(wav), str(tmp_path / "o.wav"))
    assert calls[0] == ["/usr/bin/sox", str(wav), str(tmp_path / "o.wav"),
                        "norm", "-3"]
    calls.clear()
    mid = tmp_path / "m.mid"
    mid.write_bytes(b"M")
    SC.dispatch_stage(_job(), {"id": "m", "runner": "sox", "op": "render_midi"},
                      str(mid), str(tmp_path / "o.wav"))
    assert calls[0][0] == "/usr/bin/fluidsynth" and "-F" in calls[0]


def test_interactive_waypipe_forwarding(tmp_path, monkeypatch):
    monkeypatch.setattr(SC.shutil, "which", _which({
        "krita": "/usr/bin/krita", "gimp": "/usr/bin/gimp"}))
    seen = []
    monkeypatch.setattr(SC, "_launch_gui_and_wait",
                        lambda cmd, watch, host=None, **k: seen.append(
                            (cmd, watch, host)) or watch)
    monkeypatch.setattr(SC.shutil, "copy2", lambda *a: None)
    src = tmp_path / "a.kra"
    src.write_bytes(b"K")
    SC.dispatch_stage(_job(), {"id": "k", "runner": "krita",
                               "op": "interactive_paint",
                               "waypipe_host": "bl"},
                      str(src), str(tmp_path / "o.kra"))
    assert seen and seen[0][2] == "bl" and seen[0][0][0] == "/usr/bin/krita"
    seen.clear()
    SC.dispatch_stage(_job(), {"id": "g", "runner": "gimp",
                               "op": "interactive_edit",
                               "waypipe_host": "zb"},
                      str(src), str(tmp_path / "o.png"))
    assert seen and seen[0][2] == "zb" and seen[0][0][0] == "/usr/bin/gimp"
