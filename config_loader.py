#!/usr/bin/env python3
"""Centralized data-driven config loader: <repo>/config/ + ~/.config/pix/ overrides."""
import json
import os

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
SYS_CONFIG_DIR = os.path.join(REPO_ROOT, "config")
USER_CONFIG_DIR = os.path.join(
    os.environ.get("REAL_HOME") or os.path.expanduser("~"), ".config", "pix"
)


def _deep_merge(base, override):
    if isinstance(base, dict) and isinstance(override, dict):
        merged = dict(base)
        for k, v in override.items():
            merged[k] = _deep_merge(merged.get(k), v)
        return merged
    return override if override is not None else base


def load_config_json(rel_path, sys_dir=SYS_CONFIG_DIR, user_dir=USER_CONFIG_DIR):
    """Load <sys_dir>/<rel_path> and deep-merge optional <user_dir>/<rel_path>."""
    data = {}
    for root in (sys_dir, user_dir):
        if not root:
            continue
        p = os.path.join(root, rel_path)
        if os.path.isfile(p):
            with open(p) as f:
                data = _deep_merge(data, json.load(f))
    return data


def load_compute_tiers(sys_dir=SYS_CONFIG_DIR, user_dir=USER_CONFIG_DIR):
    return load_config_json("schemas/compute_tiers.json", sys_dir, user_dir).get("tiers", {})


def load_runtime_templates(sys_dir=SYS_CONFIG_DIR, user_dir=USER_CONFIG_DIR):
    """Discover all config/runtimes/*.json + user ~/.config/pix/runtimes/*.json."""
    out = {}
    for root in (sys_dir, user_dir):
        if not root:
            continue
        rdir = os.path.join(root, "runtimes")
        if not os.path.isdir(rdir):
            continue
        for fname in sorted(os.listdir(rdir)):
            if not fname.endswith(".json"):
                continue
            with open(os.path.join(rdir, fname)) as f:
                spec = json.load(f)
            name = spec.get("name") or os.path.splitext(fname)[0]
            out[name] = _deep_merge(out.get(name, {}), spec)
    return out


def load_scoring_rubrics(sys_dir=SYS_CONFIG_DIR, user_dir=USER_CONFIG_DIR):
    return load_config_json("schemas/scoring_rubrics.json", sys_dir, user_dir)


def load_safety_rules(sys_dir=SYS_CONFIG_DIR, user_dir=USER_CONFIG_DIR):
    return load_config_json("schemas/safety_rules.json", sys_dir, user_dir)


def load_file_types(sys_dir=SYS_CONFIG_DIR, user_dir=USER_CONFIG_DIR):
    return load_config_json("schemas/file_types.json", sys_dir, user_dir).get("extensions", {})
