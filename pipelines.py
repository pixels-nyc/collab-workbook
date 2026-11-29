#!/usr/bin/env python3
"""Drop-in YAML pipeline discovery for `pixos colab`.

Scans ``pipelines/`` for ``*.yaml``/``*.yml`` manifests and merges them into
an internal pipeline map. Falls back to the legacy monolithic
``config/modalities.json`` when no YAML files are found (backward compat).
Malformed YAML files are skipped, never fatal.
"""
import glob
import json
import os

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML is a declared dep
    yaml = None


def _repo_root(start=None):
    cur = os.path.abspath(start or __file__)
    for _ in range(12):
        cur = os.path.dirname(cur)
        if os.path.isfile(os.path.join(cur, "pixos.toml")):
            return cur
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))


def _load_legacy_modalities(repo_root=None):
    path = os.path.join(repo_root or _repo_root(), "config", "modalities.json")
    try:
        with open(path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    if isinstance(data, dict):
        return data.get("pipelines", data) if isinstance(data, dict) else {}
    return {}


def _parse_pipeline_doc(doc, source):
    if not isinstance(doc, dict):
        return None, f"skipped {source}: top-level mapping expected"
    name = doc.get("name") or os.path.splitext(os.path.basename(source))[0]
    entry = dict(doc)
    entry["name"] = name
    entry.setdefault("modality", "text")
    entry.setdefault("source", source)
    return name, entry


def discover_pipelines(pipelines_dir=None, legacy_fallback=True, repo_root=None):
    """Discover pipelines from ``pipelines/*.yaml`` with legacy JSON fallback.

    Returns ``(pipelines_dict, meta)`` where meta has keys ``loaded`` (list of
    files parsed), ``skipped`` (list of ``{file, error}``), and ``source``.
    """
    root = repo_root or _repo_root()
    pdir = pipelines_dir or os.path.join(root, "pipelines")
    pipelines, loaded, skipped = {}, [], []
    if yaml is None:
        skipped.append({"file": pdir, "error": "PyYAML not installed"})
    else:
        paths = sorted(glob.glob(os.path.join(pdir, "*.yaml"))
                       + glob.glob(os.path.join(pdir, "*.yml")))
        for path in paths:
            try:
                with open(path) as f:
                    doc = yaml.safe_load(f)
                if doc is None:
                    skipped.append({"file": path, "error": "empty document"})
                    continue
                name, entry = _parse_pipeline_doc(doc, path)
                if name is None:
                    skipped.append({"file": path, "error": str(entry)})
                    continue
                pipelines[name] = entry  # YAML wins; later files override
                loaded.append(path)
            except Exception as e:  # graceful: skip bad files, never crash
                skipped.append({"file": path, "error": f"{type(e).__name__}: {e}"})
    source = "yaml" if loaded else "none"
    if not pipelines and legacy_fallback:
        legacy = _load_legacy_modalities(root)
        if legacy:
            pipelines.update(legacy)
            source = "modalities.json"
    return pipelines, {"loaded": loaded, "skipped": skipped, "source": source}


def load_pipelines(*args, **kwargs):
    """Convenience wrapper returning just the pipelines dict."""
    pipelines, _ = discover_pipelines(*args, **kwargs)
    return pipelines
