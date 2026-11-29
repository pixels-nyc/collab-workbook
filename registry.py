#!/usr/bin/env python3
"""Flat JSON model registry & adaptation metadata tagger for `pixos colab`."""
import json
import os
import re
from datetime import datetime, timezone

REAL_HOME = os.environ.get("REAL_HOME") or (
    "/home/super" if os.path.exists("/home/super") else os.path.expanduser("~")
)
REGISTRY_FILE = os.path.join(REAL_HOME, ".config", "pix", "colab", "models_registry.json")

MARKER_PATTERNS = {
    "abliterated": re.compile(r"\b(abliterat\w*|obliterat\w*|uncensor\w*|heretic|orthogonaliz\w*)\b", re.I),
    "red{nsfw}":   re.compile(r"\b(nsfw|explicit|erotic|pony|illustrious|noobai|chroma)\b", re.I),
    "distilled":   re.compile(r"\b(turbo|schnell|klein|flash|lightning|distill\w*)\b", re.I),
    "quantized":   re.compile(r"\b(fp8|gguf|awq|gptq|int4|int8|q4_k|q8_0|nf4|bnb)\b", re.I),
}


def load_registry(path=None):
    target = path or REGISTRY_FILE
    try:
        with open(target) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {"models": {}}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {"models": {}}


def save_registry(data, path=None):
    target = path or REGISTRY_FILE
    os.makedirs(os.path.dirname(target), mode=0o700, exist_ok=True)
    with open(target, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")


def detect_markers(repo_id, tags=None, explicit_markers=None):
    """Infer adaptation & safety-testing markers from repo name, Hub tags, and explicit flags."""
    haystack = " ".join([repo_id or ""] + list(tags or []))
    found = set(explicit_markers or [])
    for marker, pat in MARKER_PATTERNS.items():
        if pat.search(haystack):
            found.add(marker)
    if not (found & {"abliterated", "red{nsfw}"}):
        found.add("standard")
    return sorted(found)


def import_hf_model(colab_mod, raw_repo, explicit_markers=None, notes="", path=None):
    """Fetch HF Hub metadata, infer adaptation/safety markers, and upsert into models_registry.json."""
    repo = colab_mod._normalize_hf_repo(raw_repo)
    meta = colab_mod._hf_model_meta_stdlib(repo)
    import urllib.request
    req = urllib.request.Request(
        f"https://huggingface.co/api/models/{repo}",
        headers={"User-Agent": "pixos-colab/1.0"},
    )
    tok = colab_mod._hf_token()
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    raw_tags, base_model = [], ""
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            card = json.loads(r.read().decode())
        raw_tags = card.get("tags") or []
        bm = (card.get("cardData") or {}).get("base_model")
        if isinstance(bm, list):
            base_model = bm[0] if bm else ""
        elif isinstance(bm, str):
            base_model = bm
    except Exception:
        pass

    markers = detect_markers(repo, raw_tags, explicit_markers)
    entry = {
        "repo": repo,
        "source": "huggingface",
        "pipeline": meta.get("pipeline", "unknown"),
        "base_model": base_model,
        "markers": markers,
        "fictional_only": bool(set(markers) & {"abliterated", "red{nsfw}"}),
        "license": meta.get("license", "unknown"),
        "commercial_safe": bool(meta.get("commercial_safe")),
        "gated": bool(meta.get("gated")),
        "size_gb": meta.get("size_gb", 0.0),
        "recommended_gpu": meta.get("gpu", "L4"),
        "notes": notes,
        "imported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    reg = load_registry(path)
    reg.setdefault("models", {})[repo] = entry
    save_registry(reg, path)
    return entry


def query_registry(marker=None, pipeline=None, commercial_only=False, path=None):
    """Filter registered models for CLI, TUI, or downstream scraping/testing pipelines."""
    models = list(load_registry(path).get("models", {}).values())
    if marker:
        models = [m for m in models if marker in (m.get("markers") or [])]
    if pipeline:
        models = [m for m in models if m.get("pipeline") == pipeline]
    if commercial_only:
        models = [m for m in models if m.get("commercial_safe")]
    return sorted(models, key=lambda m: m.get("repo", ""))
