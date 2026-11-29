"""Unit tests for centralized schema envelopes + app capability matrix."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.schema as S


def test_classify_file_registry(tmp_path):
    assert S.classify_file("a.png")[0] == "raster_flat"
    assert S.classify_file("a.blend") == ("mesh_rigged", "application/x-blender", "3d")
    assert S.classify_file("a.mp4")[2] == "video"
    assert S.classify_file("a.tscn")[0] == "engine_scene"
    assert S.classify_file("a.zzz")[0] == "unknown"


def test_envelope_roundtrip_and_evolve(tmp_path):
    parent = tmp_path / "hero.psd"
    parent.write_bytes(b"PSD")
    child = tmp_path / "inpainted.png"
    child.write_bytes(b"PNG")
    penv = S.read_envelope(str(parent))
    assert penv.data_type == "raster_layered" and penv.bucket == "inbox"
    cenv = S.evolve_envelope(str(parent), str(child), app="comfy",
                             operation="inpaint", job_id="j1", stage_id="inpaint",
                             fictional_only=True)
    assert cenv.lineage.parents == [penv.sha256]
    assert cenv.lineage.job_id == "j1"
    assert cenv.lineage.fictional_only_attested is True
    assert cenv.app_binding.primary_app == "comfy"
    reread = S.read_envelope(str(child))
    assert reread.sha256 == cenv.sha256
    assert reread.lineage.parents == [penv.sha256]


def test_matrix_report_apps():
    rows = {r["app"]: r for r in S.matrix_report()}
    assert set(rows) == {"photocraft", "artcraft", "blender", "comfy",
                         "comfy-ui", "ffmpeg", "godot", "assetripper",
                         "inkscape", "krita", "gimp", "material_maker",
                         "openscad", "kdenlive", "sox", "pixos-inpaint"}
    assert "inpaint" in rows["comfy"]["operations"]
    assert rows["comfy"]["waypipe_gui"] is False
