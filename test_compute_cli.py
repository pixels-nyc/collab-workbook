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


def test_launch_parser_accepts_no_drive(capsys):
    from colab import launch as L
    with pytest.raises(SystemExit) as ei:
        L.main(["--help"])
    assert ei.value.code == 0


def test_notebook_cell_falls_back_to_tmp():
    import sys
    sys.path.insert(0, "/home/super/pixos/cli/src")
    from compute import notebook_kit as nk
    prof = {"model_id": "hf:x/y", "model_name": "x/y",
            "target_gpu": "T4", "runtime": "diffusers",
            "quant_format": "safetensors", "exec_mode": "batch",
            "refusal_posture": "aligned", "content_tier": "standard",
            "safety_basis": "implicit", "safety_confidence": 0.5}
    cells = nk.build_env_cell(prof, "slug")
    src = "\n".join("".join(c["source"]) for c in cells)
    assert "/tmp/pixos_out" in src
    assert "Drive mount skipped" in src


def test_ssh_host_sanitizes_email_accounts():
    import sys
    sys.path.insert(0, "/home/super/pixos/cli/src")
    from colab.colab import _ssh_host
    assert _ssh_host("comfyui", "pixelsbyparada@gmail.com") == \
        "colab-pixelsbyparada-gmail-com-comfyui"
    assert "@" not in _ssh_host("comfyui", "a@b.com")
    assert _ssh_host("comfyui") == "colab-comfyui"


def test_comfy_bootstrap_installs_requirements():
    import sys
    sys.path.insert(0, "/home/super/pixos/cli/src")
    from colab.comfy import comfy_bootstrap_cmd
    cmd = comfy_bootstrap_cmd("/tmp/pixos_out/comfy")
    assert "pip install -q -r" in cmd and "requirements.txt" in cmd
    assert "--depth 1" in cmd


def test_account_env_hydrates_keyring_from_pix_keys(tmp_path, monkeypatch):
    import json as _json
    import sys
    sys.path.insert(0, "/home/super/pixos/cli/src")
    from colab import colab as C
    pixdir = tmp_path / "pixhome" / ".config" / "pix"
    pixdir.mkdir(parents=True)
    (pixdir / "keys.json").write_text(_json.dumps(
        {"accounts": {"t@x.com": {"colab": {"key": "tok123"}}}}))
    colabdir = tmp_path / "colabhome"
    monkeypatch.setenv("REAL_HOME", str(tmp_path / "pixhome"))
    monkeypatch.setattr(C, "REAL_HOME", str(tmp_path / "pixhome"))
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(colabdir))
    env = C._account_env("t@x.com")
    kr = os.path.join(str(colabdir), "t@x.com", "data",
                      "python_keyring", "keyring_pass.cfg")
    assert os.path.isfile(kr)
    assert "tok123" in open(kr).read()
    assert env["PYTHON_KEYRING_BACKEND"] == "keyrings.alt.file.PlaintextKeyring"
