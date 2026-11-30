"""Semantic model alias resolver for PixOS :8400 (OpenRouter + HF + Colab)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

_REPO_ALIASES = Path(__file__).resolve().parents[3] / "config" / "runtimes" / "model_aliases.json"
_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_model_aliases(
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_path: Path = _REPO_ALIASES,
) -> dict[str, dict[str, Any]]:
    base = _read_json(repo_path).get("aliases") or {}
    user = _read_json(pix_dir / "model_aliases.json").get("aliases") or {}
    merged = {k: dict(v) for k, v in base.items()}
    for k, v in user.items():
        if k in merged and isinstance(v, dict):
            merged[k].update(v)
        else:
            merged[k] = dict(v)
    return merged


def _upstream_family(upstream_name: str) -> str:
    low = (upstream_name or "").lower()
    if low.startswith("colab"):
        return "colab"
    for fam in ("openrouter", "hf_inference", "groq", "gemini"):
        if fam in low:
            return fam
    return low


def resolve_model_for_upstream(
    requested_model: str,
    upstream_name: str,
    aliases: dict[str, dict[str, Any]],
) -> str:
    """Rewrite a semantic alias (`pixos/coder`) to the upstream's native model ID."""
    entry = aliases.get(requested_model)
    if not entry:
        return requested_model
    fam = _upstream_family(upstream_name)
    targets = entry.get("targets") or {}
    return str(targets.get(fam) or requested_model)


def sort_indices_for_alias(
    indices: list[int],
    upstream_names: list[str],
    requested_model: str,
    aliases: dict[str, dict[str, Any]],
) -> list[int]:
    """Reorder candidate upstream indices by the alias's preferred_prefixes."""
    entry = aliases.get(requested_model)
    if not entry:
        return indices
    prefs = list(entry.get("preferred_prefixes") or [])
    if not prefs:
        return indices

    def _rank(idx: int) -> tuple[int, int]:
        name = upstream_names[idx]
        for pos, pref in enumerate(prefs):
            if name.startswith(pref):
                return pos, indices.index(idx)
        return len(prefs), indices.index(idx)

    return sorted(indices, key=_rank)
