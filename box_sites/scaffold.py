"""Site plugin scaffolder and endpoint merger for /pixos/box."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

from ..core.errors import BoxError
from .registry import BUILTIN_SITES_DIR, SiteRegistry, _default_overlay_dir

_SITE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_VALID_PRESETS = ("scraper", "chat", "form", "api-first")

_PRESET_CONFIG: dict[str, dict[str, Any]] = {
    "scraper": {
        "patterns": ["extract", "api_tap"],
        "bases": ["ExtractPattern", "ApiTapPattern", "SiteDriver"],
        "capabilities": ["locator", "network", "browser", "storage"],
        "transport": "hybrid",
        "selectors": {
            "item_container": ["main article", "[data-testid='item']", ".item", "main li"],
            "item_title": ["h1", "h2", "h3", ".title"],
            "next_page": ["a[rel='next']", "button[aria-label*='Next' i]", ".pagination .next"],
        },
    },
    "chat": {
        "patterns": ["chat", "rich_editor"],
        "bases": ["ChatInterfacePattern", "RichEditorPattern", "SiteDriver"],
        "capabilities": ["locator", "input", "network", "browser", "storage"],
        "transport": "hybrid",
        "selectors": {
            "prompt_box": ["textarea", "[contenteditable='true'][role='textbox']", "[contenteditable='true']"],
            "send_button": ["button[type='submit']", "button[aria-label*='Send' i]"],
            "stop_button": ["button[aria-label*='Stop' i]"],
            "user_turn": ["[data-role='user']", ".user-message"],
            "model_turn": ["[data-role='assistant']", ".assistant-message"],
            "model_text": [".markdown", ".message-text"],
        },
    },
    "form": {
        "patterns": ["form"],
        "bases": ["FormWorkflowPattern", "SiteDriver"],
        "capabilities": ["locator", "input", "upload", "browser", "storage"],
        "transport": "hybrid",
        "selectors": {
            "form_root": ["form", "main form"],
            "submit_button": ["button[type='submit']", "input[type='submit']"],
        },
    },
    "api-first": {
        "patterns": ["api_tap", "extract"],
        "bases": ["ApiTapPattern", "ExtractPattern", "SiteDriver"],
        "capabilities": ["network", "storage", "browser"],
        "transport": "api",
        "selectors": {
            "app_root": ["#app", "#root", "main"],
        },
    },
}


def _class_name(site_name: str) -> str:
    parts = re.split(r"[-_]+", site_name)
    return "".join(p.capitalize() for p in parts if p) + "Driver"


def _origin_from_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return url.rstrip("/")


def _endpoint_key(ep: dict[str, Any]) -> tuple[str, str]:
    method = str(ep.get("method", "GET")).upper()
    path = str(ep.get("path") or ep.get("normalized_path") or ep.get("url") or "")
    return (method, path)


def _normalize_selectors(
    selectors: Optional[Any],
    preset_defaults: dict[str, list[str]],
) -> list[dict[str, Any]]:
    if not selectors:
        return [
            {"name": k, "candidates": list(v), "pierce_shadow": True}
            for k, v in preset_defaults.items()
        ]
    items: list[dict[str, Any]] = []
    if isinstance(selectors, dict):
        for k, v in selectors.items():
            if isinstance(v, dict):
                items.append(
                    {
                        "name": str(v.get("name", k)),
                        "candidates": list(v.get("candidates", [])),
                        "pierce_shadow": bool(v.get("pierce_shadow", True)),
                    }
                )
            elif hasattr(v, "candidates"):
                items.append(
                    {
                        "name": str(getattr(v, "name", k)),
                        "candidates": list(v.candidates),
                        "pierce_shadow": bool(getattr(v, "pierce_shadow", True)),
                    }
                )
            elif isinstance(v, list):
                items.append({"name": str(k), "candidates": [str(x) for x in v], "pierce_shadow": True})
        return items

    if isinstance(selectors, list):
        for idx, entry in enumerate(selectors):
            if isinstance(entry, dict):
                name = str(entry.get("name") or f"el_{idx}")
                cands = list(entry.get("candidates", []))
                if not cands and entry.get("selector"):
                    cands = [str(entry["selector"])]
                items.append(
                    {
                        "name": name,
                        "candidates": cands,
                        "pierce_shadow": bool(entry.get("pierce_shadow", True)),
                    }
                )
            elif hasattr(entry, "candidates"):
                items.append(
                    {
                        "name": str(getattr(entry, "name", f"el_{idx}")),
                        "candidates": list(entry.candidates),
                        "pierce_shadow": bool(getattr(entry, "pierce_shadow", True)),
                    }
                )
    return items


def scaffold_site(
    name: str,
    url: str,
    preset: str = "scraper",
    builtin: bool = False,
    target_dir: Optional[str | Path] = None,
    selectors: Optional[Any] = None,
    endpoints: Optional[list[dict[str, Any]]] = None,
    force: bool = False,
) -> dict[str, Any]:
    """Generate a complete site plugin directory (manifest, selectors, driver, test)."""
    if not _SITE_NAME_RE.match(name):
        raise BoxError(
            f"invalid site name {name!r}: must match ^[a-z][a-z0-9_-]{{0,31}}$",
            code="invalid_argument",
            exit_code=1,
        )
    if preset not in _VALID_PRESETS:
        raise BoxError(
            f"invalid preset {preset!r}: expected one of {_VALID_PRESETS}",
            code="invalid_argument",
            exit_code=1,
        )

    out_dir = (
        Path(target_dir).expanduser()
        if target_dir is not None
        else (BUILTIN_SITES_DIR / name if builtin else _default_overlay_dir() / name)
    )
    if (out_dir / "manifest.json").exists() and not force:
        raise BoxError(
            f"site {name!r} already exists at {out_dir} (pass force=True to overwrite)",
            code="already_exists",
            exit_code=1,
        )

    cfg = _PRESET_CONFIG[preset]
    cls_name = _class_name(name)
    origin = _origin_from_url(url)
    ep_list = list(endpoints or [])
    sel_items = _normalize_selectors(selectors, cfg["selectors"])

    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []

    manifest = {
        "name": name,
        "origins": [origin],
        "home_url": url,
        "driver": f"driver:{cls_name}",
        "patterns": list(cfg["patterns"]),
        "capabilities": list(cfg["capabilities"]),
        "transport": cfg["transport"],
        "endpoints": ep_list,
        "rate_limit": {},
        "version": "0.1.0",
        "description": f"Scaffolded {preset} driver for {origin}",
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    written.append(str(manifest_path))

    if ep_list:
        ep_path = out_dir / "endpoints.json"
        ep_path.write_text(json.dumps(ep_list, indent=2) + "\n", encoding="utf-8")
        written.append(str(ep_path))

    init_path = out_dir / "__init__.py"
    init_path.write_text(
        f'"""Site plugin for {name}."""\n'
        f"from __future__ import annotations\n\n"
        f"from .driver import {cls_name}\n\n"
        f'__all__ = ["{cls_name}"]\n',
        encoding="utf-8",
    )
    written.append(str(init_path))

    sel_lines = [
        f'"""Declarative SelectorSpec fallback chains for {name}."""',
        "from __future__ import annotations",
        "",
        "from box.capabilities.locator import SelectorSpec",
        "",
        "SELECTORS: dict[str, SelectorSpec] = {",
    ]
    for item in sel_items:
        sel_lines.append(
            f"    {item['name']!r}: SelectorSpec({item['name']!r}, {item['candidates']!r}, pierce_shadow={item['pierce_shadow']!r}),"
        )
    sel_lines.append("}")
    sel_path = out_dir / "selectors.py"
    sel_path.write_text("\n".join(sel_lines) + "\n", encoding="utf-8")
    written.append(str(sel_path))

    pattern_imports = [b for b in cfg["bases"] if b != "SiteDriver"]
    bases_str = ", ".join(cfg["bases"])
    extra_attr = f"    NEW_CHAT_URL = {url!r}\n" if preset == "chat" else ""
    driver_code = (
        f'"""{preset} site driver for {origin}."""\n'
        "from __future__ import annotations\n\n"
        f"from box.patterns import {', '.join(pattern_imports)}\n"
        "from box.sites.base import SiteDriver\n"
        "from .selectors import SELECTORS\n\n\n"
        f"class {cls_name}({bases_str}):\n"
        f'    """Scaffolded {preset} driver for {name}."""\n\n'
        f"    name = {name!r}\n"
        f"    origin = {origin!r}\n"
        f"    home_url = {url!r}\n"
        f"{extra_attr}"
        "    selectors = SELECTORS\n"
    )
    driver_path = out_dir / "driver.py"
    driver_path.write_text(driver_code, encoding="utf-8")
    written.append(str(driver_path))

    test_code = (
        f'"""Hermetic tests for {name} site plugin."""\n'
        "from __future__ import annotations\n\n"
        "import sys\n"
        "import unittest\n"
        "from pathlib import Path\n\n"
        "sys.path.insert(0, '/home/super/pixos')\n"
        "sys.path.insert(0, '/home/super/pixos/box/tests')\n\n"
        "from box.sites.registry import SiteRegistry\n"
        "from mock_cdp import MockCdpServer\n\n\n"
        f"class Test{cls_name}(unittest.TestCase):\n"
        "    def setUp(self) -> None:\n"
        "        self.server = MockCdpServer().start()\n\n"
        "    def tearDown(self) -> None:\n"
        "        self.server.stop()\n\n"
        "    def test_load_and_doctor(self) -> None:\n"
        "        reg = SiteRegistry(overlay_dir=Path(__file__).resolve().parent.parent)\n"
        f"        cls = reg.get_site_class({name!r})\n"
        "        with cls(self.server.port) as drv:\n"
        "            report = drv.doctor()\n"
        f"            self.assertEqual(report['site'], {name!r})\n"
        "            self.assertIn('throttle', report)\n"
        "            self.assertIn('probe_rate', report)\n\n\n"
        'if __name__ == "__main__":\n'
        "    unittest.main()\n"
    )
    test_path = out_dir / f"test_{name.replace('-', '_')}.py"
    test_path.write_text(test_code, encoding="utf-8")
    written.append(str(test_path))

    return {
        "site": name,
        "preset": preset,
        "dir": str(out_dir),
        "driver": f"driver:{cls_name}",
        "files": written,
    }


def merge_endpoints(
    site_name: str,
    endpoints: list[dict[str, Any]],
    registry: Optional[SiteRegistry] = None,
) -> dict[str, Any]:
    """Merge discovered endpoints (deduped by method+path) into endpoints.json and manifest.json."""
    reg = registry or SiteRegistry()
    manifest = reg.get_manifest(site_name)
    site_dir = Path(manifest.source_dir)
    ep_path = site_dir / "endpoints.json"
    manifest_path = site_dir / "manifest.json"

    existing: list[dict[str, Any]] = []
    if ep_path.is_file():
        raw = json.loads(ep_path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            existing = list(raw)
        elif isinstance(raw, dict) and isinstance(raw.get("endpoints"), list):
            existing = list(raw["endpoints"])
    elif manifest.endpoints:
        existing = list(manifest.endpoints)

    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for ep in existing:
        if isinstance(ep, dict):
            by_key[_endpoint_key(ep)] = dict(ep)

    before_count = len(by_key)
    for ep in endpoints:
        if isinstance(ep, dict):
            k = _endpoint_key(ep)
            if k in by_key:
                merged_ep = dict(by_key[k])
                merged_ep.update(ep)
                by_key[k] = merged_ep
            else:
                by_key[k] = dict(ep)

    merged = list(by_key.values())
    ep_path.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")

    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_data["endpoints"] = merged
    manifest_path.write_text(json.dumps(manifest_data, indent=2) + "\n", encoding="utf-8")

    return {
        "site": site_name,
        "total": len(merged),
        "added": len(merged) - before_count,
        "endpoints": merged,
    }
