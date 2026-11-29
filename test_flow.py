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


def test_media_runner_stages_and_pushes(tmp_path, monkeypatch):
    import colab.media as M
    monkeypatch.setattr(F, "JOBS_DIR", str(tmp_path / "jobs"))
    src = tmp_path / "art.png"
    src.write_bytes(b"ART")
    fp = tmp_path / "flow.json"
    fp.write_text(json.dumps({"name": "m", "stages": [
        {"id": "stage_media", "runner": "media", "bucket": "approved",
         "push_peer": "peer9", "out": "m.out"},
    ]}))
    import colab.flow as F2
    monkeypatch.setattr(M, "push_bundle",
                        lambda p, peer_host=None, remote_bucket="inbox", **k: {"pushed": True})
    monkeypatch.setattr(M, "stage_asset",
                        lambda path, bucket="inbox", meta=None, **k:
                        {"path": str(tmp_path / "fake.png"), "bucket": bucket,
                         "meta": meta, "sha256": "x", "deduped": False})
    job = F2.enqueue_job(str(fp), "p", name="m")
    monkeypatch.setattr(M, "push_bundle",
                        lambda p, peer_host=None, remote_bucket="inbox", **k: {"pushed": True})
    job = F2.run_job(job["job_id"])
    assert job["stages"][0]["status"] == "done"
    assert job["stages"][0]["artifact"] == str(tmp_path / "fake.png")


def test_on_gate_auto_runs_past_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "JOBS_DIR", str(tmp_path / "jobs"))
    (tmp_path / "fake.png").write_bytes(b"PNG")
    monkeypatch.setattr(F, "_run_stage", lambda job, st, prev, **k: str(tmp_path / "fake.png"))
    job = F.enqueue_job(_flow(tmp_path), "p", name="t")
    job = F.run_job(job["job_id"], on_gate="auto")
    assert all(s["status"] == "done" for s in job["stages"])


def test_verify_detects_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "JOBS_DIR", str(tmp_path / "jobs"))
    (tmp_path / "fake.png").write_bytes(b"PNG")
    monkeypatch.setattr(F, "_run_stage", lambda job, st, prev, **k: str(tmp_path / "fake.png"))
    job = F.enqueue_job(_flow(tmp_path), "p", name="t")
    job = F.run_job(job["job_id"], on_gate="auto")
    rep = F.verify_job(job["job_id"])
    assert rep["ok"] is True and rep["checked"] >= 1
    (tmp_path / "fake.png").write_bytes(b"CHANGED")
    rep2 = F.verify_job(job["job_id"])
    assert rep2["ok"] is False and rep2["failures"]
