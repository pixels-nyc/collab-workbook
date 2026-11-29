"""Unit tests for pix colab agentic — mocked network/subprocess, 0 live CU."""
import argparse
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.agentic as A


def _ns(**kw):
    return argparse.Namespace(**kw)


def test_exit_codes_and_emit_event(capsys):
    assert (A.EXIT_OK, A.EXIT_BAD_INPUT, A.EXIT_POLICY_BLOCKED,
            A.EXIT_RESOURCE_LIMIT, A.EXIT_GATE_PAUSED,
            A.EXIT_UNREACHABLE, A.EXIT_TIMEOUT) == (0, 2, 3, 4, 5, 6, 7)
    assert A.emit_event("x", {}, ndjson=False) is None
    row = A.emit_event("stage.start", {"a": 1}, ndjson=True)
    assert row["event"] == "stage.start" and "ts" in row
    out = capsys.readouterr().out.strip()
    assert json.loads(out)["event"] == "stage.start"


def test_synthesize_flow_godot_prop3d():
    insp = {"url": "u", "kind": "hf_model", "nsfw": False, "poi": False}
    doc = A.synthesize_flow(insp, "make sword", engine="godot",
                            asset_type="prop-3d", poly_budget=5000,
                            set_overrides={"KSampler.cfg": 6.5})
    ids = [s["id"] for s in doc["stages"]]
    assert ids == ["concept", "mesh_3d", "prep_engine", "stage_media",
                   "export"]
    assert doc["stages"][0]["gate"] == "approve"
    assert doc["stages"][2]["args"] == {"max-tris": 5000}
    assert doc["stages"][-1]["dest"] == "~/godot/assets"


def test_cmd_create_plan_zero_cu(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(A, "inspect_url_deep",
                        lambda url, cm=None: {"url": url, "kind": "hf_model",
                                             "nsfw": False, "poi": False,
                                             "est_cu_hr": 2.0})
    args = _ns(url="https://huggingface.co/x/y", instruction="make rock",
               instruction_file=None, style=None, seamless=False,
               fictional_only=True, max_cu=None, set_=None, plan=True,
               engine="godot", asset_type="prop-3d", backend="colab",
               poly_budget=None, negative=None, push_peer=False,
               json=True, enqueue_only=False, name=None, seed=42,
               port=8188, on_gate="exit", ndjson=False, auto_down=False)
    with mock.patch("colab.flow.enqueue_job") as menq:
        out = A.cmd_create(args, colab_mod=mock.Mock(PIX_COLAB_DIR=str(tmp_path),
                                                     CU_PER_HR={"L4": 2.0}))
    assert menq.call_count == 0
    assert out["engine"] == "godot"


def test_cmd_create_poi_exits_3(monkeypatch):
    monkeypatch.setattr(A, "inspect_url_deep",
                        lambda url, cm=None: {"url": url, "poi": True,
                                             "nsfw": False})
    args = _ns(url="u", instruction=None, instruction_file=None, style=None,
               seamless=False, fictional_only=True, max_cu=None, set_=None)
    with pytest.raises(SystemExit) as e:
        A.cmd_create(args, colab_mod=mock.Mock())
    assert e.value.code == 3


def test_cmd_create_max_cu_exits_4(monkeypatch):
    monkeypatch.setattr(A, "inspect_url_deep",
                        lambda url, cm=None: {"url": url, "poi": False,
                                             "nsfw": False, "est_cu_hr": 9.0})
    args = _ns(url="u", instruction=None, instruction_file=None, style=None,
               seamless=False, fictional_only=True, max_cu=1.0, set_=None)
    with pytest.raises(SystemExit) as e:
        A.cmd_create(args, colab_mod=mock.Mock())
    assert e.value.code == 4


def test_export_tool_schema_openai():
    mod = mock.Mock(spec=["build_parser"])
    sub = mock.Mock()
    sub.description = "do things"
    act = mock.Mock(option_strings=["--foo"], dest="foo", required=False)
    act.help = "a foo"
    sub._actions = [act]
    parser = mock.Mock()
    parser._subparsers = mock.Mock()
    parser._subparsers._group_actions = [mock.Mock(choices={"run": sub})]
    mod.build_parser.return_value = parser
    schema = A.export_tool_schema(mod, fmt="openai")
    assert schema[0]["type"] == "function"
    assert schema[0]["function"]["name"] == "run"


def test_bundle_job_writes_replay(tmp_path, monkeypatch):
    import colab.flow as F
    monkeypatch.setattr(F, "JOBS_DIR", str(tmp_path / "jobs"))
    art = tmp_path / "art.png"
    art.write_bytes(b"ART")
    (tmp_path / "art.png.meta.json").write_text('{"k": 1}')
    job = {"job_id": "j1", "flow_name": "f", "backend": "colab",
           "prompt": "p", "seed": 1, "loras": [],
           "created_at": "t",
           "stages": [{"id": "s1", "runner": "export", "status": "done",
                       "artifact": str(art), "sha256": "x", "duration_s": 0,
                       "error": ""}]}
    F.save_job(job)
    out = A.bundle_job(job["job_id"], str(tmp_path / "bundle"))
    rp = tmp_path / "bundle" / "replay.sh"
    assert rp.exists() and (tmp_path / "bundle" / "art.png").exists()
    import os as _os
    assert _os.access(rp, _os.X_OK)
    assert out["job_id"] == job["job_id"]
