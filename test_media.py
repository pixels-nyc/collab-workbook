"""Unit tests for pix colab media — stdlib only, no live ssh."""
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.media as M


def test_stage_copies_asset_and_sidecars(tmp_path):
    src = tmp_path / "a.png"
    src.write_bytes(b"IMGBYTES")
    (tmp_path / "a.png.meta.json").write_text('{"k": 1}')
    (tmp_path / "a.png.provenance.json").write_text('{"p": 2}')
    import os
    os.chdir(tmp_path)
    root = str(tmp_path / "media")
    e = M.stage_asset(str(src), "inbox", root)
    assert Path(e["path"]).read_bytes() == b"IMGBYTES"
    assert Path(e["path"] + ".meta.json").exists() or \
        (Path(root) / "inbox" / (e["sha256"][:10] + "_a.png.meta.json")).exists()
    idx = (Path(root) / "index.jsonl").read_text()
    assert e["sha256"] in idx
    assert e["deduped"] is False


def test_stage_dedup_second_time(tmp_path):
    src = tmp_path / "b.png"
    src.write_bytes(b"SAME")
    root = str(tmp_path / "media")
    e1 = M.stage_asset(str(src), "inbox", root)
    n_before = len((Path(root) / "index.jsonl").read_text().strip().splitlines())
    e2 = M.stage_asset(str(src), "inbox", root)
    n_after = len((Path(root) / "index.jsonl").read_text().strip().splitlines())
    assert e2["deduped"] is True
    assert e2["sha256"] == e1["sha256"]
    assert n_after == n_before


def test_push_skips_scp_when_remote_grep_hits():
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        m = mock.Mock()
        if cmd[0] == "ssh" and "grep" in cmd[2]:
            m.returncode = 0
            m.stdout = "index.jsonl:match\n"
        else:
            m.returncode = 0
            m.stdout = ""
        return m

    with mock.patch.object(M.subprocess, "run", side_effect=fake_run):
        res = M.push_bundle("/tmp/a.png", "host", "~/pixos/media/inbox")
    assert res == {"pushed": False, "reason": "already present"}
    assert not any(c[0] == "scp" for c in calls)


def test_push_greps_remote_index_and_appends(tmp_path):
    import hashlib
    src = tmp_path / "b.png"
    src.write_bytes(b"BBB")
    digest = hashlib.sha256(b"BBB").hexdigest()
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        m = mock.Mock()
        if cmd[0] == "ssh" and "grep -Fq" in cmd[2]:
            assert "$HOME/pixos/media/index.jsonl" in cmd[2], cmd
            assert digest in cmd[2], cmd
            m.returncode = 1
            m.stdout = ""
        else:
            m.returncode = 0
            m.stdout = ""
        return m

    with mock.patch.object(M.subprocess, "run", side_effect=fake_run):
        res = M.push_bundle(str(src), "peer1", remote_bucket="video")
    assert res == {"pushed": True, "files": [str(src)]}
    assert calls[0][0] == "ssh" and calls[1][0] == "ssh"
    assert calls[2][0] == "scp" and calls[2][-1] == "peer1:~/pixos/media/video/"
    assert calls[3][0] == "ssh" and "printf" in calls[3][2]
    assert digest in calls[3][2] and "push_bundle" in calls[3][2]

    def fake_run_hit(cmd, **kw):
        calls.append(cmd)
        m = mock.Mock()
        m.returncode = 0
        m.stdout = ""
        return m

    with mock.patch.object(M.subprocess, "run", side_effect=fake_run_hit):
        res2 = M.push_bundle(str(src), "peer1")
    assert res2 == {"pushed": False, "reason": "already present"}
