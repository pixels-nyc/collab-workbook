#!/usr/bin/env python3
"""test_compute_cli.py — unified pixos-studio controller.

Zero live network/GPU/TTY. queue state isolated via PIX_COLAB_DIR.
"""
import importlib.util
import json
import os
import stat
import sys

import pytest

COMPUTE_DIR = os.path.join(os.path.dirname(__file__))
REPO_ROOT = os.path.join(COMPUTE_DIR, "..", "..", "..")
sys.path.insert(0, os.path.join(COMPUTE_DIR, ".."))


def _load_cli():
    spec = importlib.util.spec_from_file_location(
        "compute_cli_test", os.path.join(COMPUTE_DIR, "cli.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["compute.cli"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_doctor_json_keys():
    C = _load_cli()
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = C.main(["doctor", "--json"])
    assert rc == 0
    rep = json.loads(buf.getvalue())
    for key in ("modules", "schemas", "apps", "tui_socket", "waypipe"):
        assert key in rep, key
    assert isinstance(rep["modules"], dict)


def test_completions_all_shells():
    C = _load_cli()
    import io
    from contextlib import redirect_stdout
    for shell in ("bash", "zsh", "fish"):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = C.main(["completions", shell])
        assert rc == 0
        text = buf.getvalue()
        assert text.strip()
        for word in ("pixos-studio", "queue", "model", "catalog", "eval",
                     "tui-ctl", "doctor"):
            assert word in text, (shell, word)


def test_stdin_piping_queue_add(tmp_path, monkeypatch):
    monkeypatch.setenv("PIX_COLAB_DIR", str(tmp_path))
    C = _load_cli()
    import io
    monkeypatch.setattr(sys, "stdin",
                        io.StringIO("/w/a.glb\n/w/b.png\n/w/c.mp4\n"))
    import json as _j
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = C.main(["--json", "queue", "add", "-", "--op", "grade"])
    assert rc == 0
    dec = _j.JSONDecoder()
    docs, text = [], buf.getvalue().strip()
    while text:
        doc, idx = dec.raw_decode(text)
        docs.append(doc)
        text = text[idx:].strip()
    assert len(docs) == 3
    assert {d[0]["file_type"] if isinstance(d, list) else d["file_type"]
            for d in docs} == {"mesh_3d", "raster_flat", "video_clip"}


def test_routing_queue_service_model(tmp_path, monkeypatch):
    monkeypatch.setenv("PIX_COLAB_DIR", str(tmp_path))
    C = _load_cli()
    import io
    from contextlib import redirect_stdout
    for argv in (["queue", "ls", "--json"], ["service", "ls", "--json"],
                 ["model", "ls", "--json"]):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = C.main(argv)
        assert rc == 0, argv
        json.loads(buf.getvalue())


def test_missing_module_exit_6(monkeypatch):
    C = _load_cli()
    monkeypatch.setitem(sys.modules, "compute.catalog_db", None)
    monkeypatch.setitem(sys.modules, "catalog_db", None)
    import builtins
    real_import = builtins.__import__

    def _boom(name, *a, **k):
        if name in ("compute.catalog_db", "catalog_db"):
            raise ImportError("nope")
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", _boom)
    rc = C.main(["catalog", "stats"])
    assert rc == 6


def test_wrapper_executable_and_syntax():
    import subprocess as _sp
    p = os.path.join(REPO_ROOT, "cli", "agent-bin", "pixos-studio")
    assert os.path.isfile(p)
    assert os.access(p, os.X_OK), "pixos-studio must be executable"
    r = _sp.run(["bash", "-n", p])
    assert r.returncode == 0
    with open(p) as f:
        head = f.read(400)
    assert "compute.cli" in head and "PYTHONPATH" in head
