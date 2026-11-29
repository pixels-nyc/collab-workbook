"""Tests for the runtime-agnostic flow pipeline (zero live GPUs)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.flow as F


def _flow(tmp_path):
    fp = tmp_path / "flow.json"
    fp.write_text(json.dumps({"name": "t", "stages": [
        {"id": "concept", "runner": "comfy", "workflow": "x.json",
         "gate": "approve", "out": "c.png"},
        {"id": "godot", "runner": "export", "dest": str(tmp_path / "out")},
    ]}))
    return str(fp)


def test_enqueue_all_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "JOBS_DIR", str(tmp_path / "jobs"))
    job = F.enqueue_job(_flow(tmp_path), "p", name="t")
    assert all(s["status"] == "pending" for s in job["stages"])
    assert job["backend"] == "colab"


def test_gate_approve_resume_and_provenance(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "JOBS_DIR", str(tmp_path / "jobs"))
    (tmp_path / "fake.png").write_bytes(b"PNG")
    real_run_stage = F._run_stage
    def _fake(job, st, prev, **k):
        if st["runner"] == "comfy":
            return str(tmp_path / "fake.png")
        return real_run_stage(job, st, prev, **k)
    monkeypatch.setattr(F, "_run_stage", _fake)
    job = F.enqueue_job(_flow(tmp_path), "p", name="t")
    job = F.run_job(job["job_id"])
    assert job["stages"][0]["status"] == "waiting_approval"
    F.approve_job(job["job_id"])
    job = F.run_job(job["job_id"])
    assert job["stages"][0]["status"] == "done"
    assert job["stages"][1]["status"] == "done"
    prov = list((tmp_path / "out").glob("*.provenance.json"))
    assert prov and "t-" in json.loads(prov[0].read_text())["job_id"]


def test_from_stage_resets_downstream(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "JOBS_DIR", str(tmp_path / "jobs"))
    (tmp_path / "fake.png").write_bytes(b"PNG")
    calls = []
    def _fake(job, st, prev, **k):
        calls.append(st["id"])
        return str(tmp_path / "fake.png")
    monkeypatch.setattr(F, "_run_stage", _fake)
    job = F.enqueue_job(_flow(tmp_path), "p", name="t")
    F.run_job(job["job_id"])
    F.approve_job(job["job_id"])
    F.run_job(job["job_id"])
    assert calls[0] == "concept"
    F.run_job(job["job_id"], from_stage="godot")
    assert calls[-1] == "godot"
