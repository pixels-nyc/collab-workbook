"""Unit tests for capsule/popover UX polish (no GTK/network)."""
import ast
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "cli" / "src"))
sys.path.insert(0, str(Path(__file__).parent.parent))
import compute.capsule_state as CS


def test_queued_counts_ignores_done(tmp_path, monkeypatch):
    colab = tmp_path / "c"
    colab.mkdir()
    (colab / "queues.jsonl").write_text(
        '{"file_type": "a"}\n'
        '{"file_type": "a", "status": "done"}\n'
        '{"file_type": "b", "status": "cancelled"}\n'
        '{"file_type": "b"}\n'
        'not json\n')
    monkeypatch.setenv("PIX_COLAB_DIR", str(colab))
    assert CS._queued_counts() == {"a": 1, "b": 1}


def test_pinned_normalizes_session_and_name(tmp_path, monkeypatch):
    colab = tmp_path / "c"
    colab.mkdir()
    (colab / "services.json").write_text(json.dumps([
        {"session": "coder", "mode": "llm"},
        {"name": "inpaint", "mode": "gpu"},
        "junk",
    ]))
    monkeypatch.setenv("PIX_COLAB_DIR", str(colab))
    svcs = CS._pinned_services()
    assert svcs[0]["name"] == "coder" and svcs[0]["session"] == "coder"
    assert svcs[1]["name"] == "inpaint" and svcs[1]["session"] == "inpaint"
    assert all(isinstance(s, dict) for s in svcs) and len(svcs) == 2


POPOVER_DIR = str(Path(__file__).parent.parent.parent.parent
                      / "gtk" / "views")
if POPOVER_DIR not in sys.path:
    sys.path.insert(0, POPOVER_DIR)


def test_approve_uses_feedback_not_inject(tmp_path, monkeypatch):
    import studio_capsule_popover as P
    sent = []

    class FakeFlow:
        @staticmethod
        def approve_job(jid):
            return {"job_id": jid}

    monkeypatch.setitem(sys.modules, "colab.flow", FakeFlow)
    monkeypatch.setattr(P, "_tui_feedback",
                        lambda msg, kind="ok": sent.append(
                            {"cmd": "feedback", "msg": msg,
                             "kind": kind}))
    monkeypatch.setattr(P, "_refresh_snapshot_disk", lambda: None)
    P.approve_gate("job9")
    assert sent and sent[0]["cmd"] == "feedback"
    assert "job9" in sent[0]["msg"]


def test_terminal_resolver(monkeypatch):
    import studio_capsule_popover as P
    monkeypatch.setenv("TERMINAL", "myterm")
    monkeypatch.setattr(P.shutil, "which",
                        lambda b: f"/usr/bin/{b}" if b == "myterm" else None)
    assert P.resolve_terminal_cmd() == ["myterm", "-e"]
    monkeypatch.delenv("TERMINAL")
    monkeypatch.setattr(P.shutil, "which", lambda b: None)
    assert P.resolve_terminal_cmd() == ["foot"]


def test_popover_syntax():
    here = Path(__file__).parent.parent.parent.parent
    pop = here / "gtk" / "views" / "studio_capsule_popover.py"
    src = pop.read_text()
    ast.parse(src)
    for token in ("Gio.FileMonitor", "FlowBox", "ScrolledWindow",
                  "KEY_Escape", "do_activate" if False else "activate",
                  "POPOVER_CSS", "boot_overhead_warn",
                  "_selected_host", "_set_toast", "resolve_terminal_cmd"):
        assert token in src, token
    assert "x-terminal-emulator" not in src or "$TERMINAL" in src
