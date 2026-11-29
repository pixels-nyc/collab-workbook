#!/usr/bin/env python3
"""Unit tests for data-driven compute config core (zero live network/GPU)."""
import json
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
CLI_SRC = os.path.join(REPO_ROOT, "cli", "src")
if CLI_SRC not in sys.path:
    sys.path.insert(0, CLI_SRC)

from compute import config_loader


def test_compute_tiers_parse(tmp_path):
    tiers = config_loader.load_compute_tiers()
    assert tiers["T4"]["vram_gb"] == 16
    assert tiers["L4"]["cu_per_hr"] == 1.94
    assert tiers["A100"]["vram_gb"] == 40
    assert tiers["A100-80"]["vram_gb"] == 80
    assert tiers["CPU"]["cu_per_hr"] == 0.0


def test_user_override_merges(tmp_path):
    user = tmp_path / "u"
    (user / "schemas").mkdir(parents=True)
    with open(user / "schemas" / "compute_tiers.json", "w") as f:
        json.dump({"tiers": {"RTX-4090": {"provider": "local", "vram_gb": 24, "cu_per_hr": 0.0}}}, f)
    tiers = config_loader.load_compute_tiers(user_dir=str(user))
    assert tiers["RTX-4090"]["vram_gb"] == 24
    assert tiers["T4"]["vram_gb"] == 16


def test_runtime_templates_discovered_and_custom(tmp_path):
    tmpl = config_loader.load_runtime_templates()
    for name in ("comfyui", "vllm", "llama-server", "diffusers", "gradio-zerogpu"):
        assert name in tmpl, f"missing runtime {name}"
        assert tmpl[name]["default_port"]
        assert tmpl[name]["launch_cmd"]
    user = tmp_path / "u2"
    (user / "runtimes").mkdir(parents=True)
    with open(user / "runtimes" / "custom_tts.json", "w") as f:
        json.dump({"name": "custom_tts", "default_port": 9000,
                   "install_cmds": ["pip install -q mytts"],
                   "launch_cmd": "mytts --port {port}"}, f)
    tmpl2 = config_loader.load_runtime_templates(user_dir=str(user))
    assert tmpl2["custom_tts"]["launch_cmd"] == "mytts --port {port}"
    assert "install_cmds" in tmpl2["custom_tts"]


def test_rubrics_safety_filetypes_parse():
    rub = config_loader.load_scoring_rubrics()
    assert "anatomically-correct" in rub["visual_criteria"]
    assert "IP-not-present" in rub["visual_criteria"]
    assert ["IP-present", "IP-not-present"] in rub["mutually_exclusive"]
    rules = config_loader.load_safety_rules()
    assert "mlabonne" in rules["abliteration_orgs"]
    assert rules["abliterated_patterns"]
    exts = config_loader.load_file_types()
    assert exts[".png"]["queue_bucket"] == "image"
    assert exts[".psd"]["data_type"] == "raster_layered"
    assert exts[".glb"]["queue_bucket"] == "asset3d"


def test_all_runtime_json_parse():
    rdir = os.path.join(REPO_ROOT, "config", "runtimes")
    for fname in sorted(os.listdir(rdir)):
        if not fname.endswith(".json"):
            continue
        with open(os.path.join(rdir, fname)) as f:
            spec = json.load(f)
        assert spec.get("name"), fname
        assert spec.get("launch_cmd"), fname
        assert spec.get("default_port"), fname
