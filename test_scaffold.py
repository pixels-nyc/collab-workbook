"""Unit tests for scaffold validation, templates, and adapter dispatch."""
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.scaffold as SC


def test_validate_ok_and_type_mismatch():
    good = SC.scaffold_workflow("inpaint-roundtrip", "hero.psd")
    res = SC.validate_workflow(good)
    assert res["valid"] is True, res["errors"]
    bad = {"name": "bad", "input": "song.wav", "stages": [
        {"id": "a", "runner": "photocraft", "op": "grade", "out": "a.psd"},
    ]}
    res2 = SC.validate_workflow(bad)
    assert res2["valid"] is False and res2["errors"]
    unk = {"stages": [{"id": "x", "runner": "nope", "out": "x"}]}
    assert SC.validate_workflow(unk)["valid"] is False


def test_scaffold_templates_typecheck():
    for goal in ("inpaint-roundtrip", "rig-and-animate", "artcraft-to-video",
                 "prop-3d-godot"):
        spec = SC.scaffold_workflow(goal, "in.png", engine="godot")
        res = SC.validate_workflow(spec)
        assert res["valid"] is True, (goal, res["errors"])
    with pytest.raises(SystemExit):
        SC.scaffold_workflow("nope")


def test_dispatch_stage_evolves_lineage(tmp_path, monkeypatch):
    src = tmp_path / "a.png"
    src.write_bytes(b"A")
    out = tmp_path / "b.png"

    @SC.register_adapter("fakeapp")
    def _fake(job, st, prev, out_file, env):
        with open(out_file, "wb") as f:
            f.write(b"B")
        return out_file, {"editable_source": out_file}

    monkeypatch.setitem(SC.APP_MATRIX, "fakeapp", mock.Mock())
    try:
        got = SC.dispatch_stage({"job_id": "j", "prompt": "p"},
                                {"id": "s", "runner": "fakeapp", "op": "x"},
                                str(src), str(out))
    finally:
        del SC.ADAPTERS["fakeapp"]
    assert got == str(out)
    import colab.schema as S
    env = S.read_envelope(str(out))
    assert env.lineage.job_id == "j" and env.lineage.stage_id == "s"


def test_cli_matrix_validate_init(tmp_path, capsys):
    SC.main(["matrix"])
    rows = json.loads(capsys.readouterr().out)["apps"]
    assert any(r["app"] == "blender" for r in rows)
    fp = tmp_path / "flow.json"
    with capsys.disabled():
        SC.main(["init", "prop-3d-godot", "--out", str(fp)])
    assert fp.exists()
    SC.main(["validate", str(fp)])
    out = capsys.readouterr().out
    assert json.loads(out[out.index("{"):])["valid"] is True
