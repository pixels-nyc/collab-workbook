#!/usr/bin/env python3
"""Local disk weight scanner: indexes GGUF/safetensors so local files appear
in catalog.db and search_catalog() with source="local" (0 CU)."""
import hashlib
import os

from box.catalog.base import CatalogAdapter, register_adapter

SCAN_DIRS = ("~/pixos/media", "~/.cache/huggingface/hub", "/tmp/hf_cache")
SCAN_EXTS = (".gguf", ".safetensors", ".bin", ".pt")


def _sha12(path, limit_mb=64):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            remaining = limit_mb * 1024 * 1024
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                h.update(chunk)
                remaining -= len(chunk)
    except OSError:
        return "unknown"
    return h.hexdigest()[:12]


class LocalScanAdapter(CatalogAdapter):
    name = "local"
    provider = "local"
    domains = ("local://",)

    def can_handle(self, url):
        return (url or "").startswith("local://") or (
            url and os.path.isdir(os.path.expanduser(url)))

    def fetch_item(self, url, account=None):
        target = os.path.expanduser(url.replace("local://", "", 1) if url else "~")
        models, edges = [], []
        if os.path.isfile(target):
            models.append(self._record(target))
        return {"models": models, "edges": edges}

    def sync_batch(self, limit=500, pages=1, account=None, dirs=None):
        models = []
        for d in (dirs or SCAN_DIRS):
            root = os.path.expanduser(d)
            if not os.path.isdir(root):
                continue
            for dirpath, _dn, fns in os.walk(root):
                for fn in fns:
                    if not fn.lower().endswith(SCAN_EXTS):
                        continue
                    full = os.path.join(dirpath, fn)
                    models.append(self._record(full))
                    if len(models) >= limit:
                        return {"models": models, "edges": []}
        return {"models": models, "edges": []}

    def _record(self, path):
        ext = os.path.splitext(path)[1].lower().lstrip(".") or "bin"
        quant = "gguf" if ext == "gguf" else "safetensors"
        sha = _sha12(path)
        size_gb = None
        try:
            size_gb = round(os.path.getsize(path) / 1e9, 2)
        except OSError:
            pass
        return {
            "id": f"local:{sha}", "source": "local", "kind": "local_weight",
            "name": os.path.basename(path), "base_model": "", "library": ext,
            "license": "local", "sha256": sha, "trained_words": "[]",
            "downloads": 0, "likes": 0, "nsfw": 0, "poi": 0, "gated": 0,
            "url": f"local://{path}",
            "_size_gb": size_gb, "_quant": quant,
        }


register_adapter(LocalScanAdapter())
