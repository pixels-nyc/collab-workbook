"""Site plugin registry: discovers built-in and user-overlay site manifests."""
from __future__ import annotations

import importlib
import importlib.util
import os
import sys
import types
from pathlib import Path
from typing import Any, Optional

from ..core.errors import Unsupported
from .base import SiteDriver, SiteManifest

BUILTIN_SITES_DIR = Path(__file__).resolve().parent


def _default_overlay_dir() -> Path:
    env = os.environ.get("BOX_SITES_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    return Path.home() / ".config" / "box" / "sites"


class SiteRegistry:
    """Discovers ``*/manifest.json`` in built-in and user overlay directories."""

    def __init__(
        self,
        builtin_dir: Optional[Path] = None,
        overlay_dir: Optional[Path] = None,
    ):
        self.builtin_dir = builtin_dir or BUILTIN_SITES_DIR
        self.overlay_dir = overlay_dir or _default_overlay_dir()
        self._manifests: dict[str, SiteManifest] = {}
        self.refresh()

    def refresh(self) -> None:
        self._manifests.clear()
        for root in (self.builtin_dir, self.overlay_dir):
            if not root or not root.is_dir():
                continue
            for manifest_path in sorted(root.glob("*/manifest.json")):
                manifest = SiteManifest.from_json(manifest_path)
                self._manifests[manifest.name] = manifest

    def available(self) -> list[str]:
        return sorted(self._manifests)

    def list_sites(self) -> list[dict[str, Any]]:
        return [self._manifests[name].to_dict() for name in self.available()]

    def get_manifest(self, name: str) -> SiteManifest:
        if name not in self._manifests:
            raise Unsupported(f"unknown site {name!r}", available=self.available())
        return self._manifests[name]

    def get_site_class(self, name: str) -> type[SiteDriver]:
        manifest = self.get_manifest(name)
        if not manifest.driver or ":" not in manifest.driver:
            raise Unsupported(f"site {name!r} has no valid driver entry", driver=manifest.driver)
        mod_ref, cls_name = manifest.driver.split(":", 1)
        site_dir = Path(manifest.source_dir)

        if "." in mod_ref:
            module = importlib.import_module(mod_ref)
        elif site_dir.parent.resolve() == self.builtin_dir.resolve():
            module = importlib.import_module(f"box.sites.{site_dir.name}.{mod_ref}")
        else:
            mod_file = site_dir / f"{mod_ref}.py"
            if not mod_file.is_file():
                raise Unsupported(f"driver module not found for {name!r}", path=str(mod_file))
            pkg_name = f"_box_overlay_{site_dir.name}"
            if pkg_name not in sys.modules:
                pkg = types.ModuleType(pkg_name)
                pkg.__path__ = [str(site_dir)]
                sys.modules[pkg_name] = pkg
            full_name = f"{pkg_name}.{mod_ref}"
            spec = importlib.util.spec_from_file_location(full_name, mod_file)
            if spec is None or spec.loader is None:
                raise Unsupported(f"failed to load driver spec for {name!r}", path=str(mod_file))
            module = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = module
            spec.loader.exec_module(module)

        cls = getattr(module, cls_name, None)
        if cls is None:
            raise Unsupported(f"driver class {cls_name!r} not found in {mod_ref!r}")
        return cls


def available() -> list[str]:
    return SiteRegistry().available()


def list_sites() -> list[dict[str, Any]]:
    return SiteRegistry().list_sites()


def get_manifest(name: str) -> SiteManifest:
    return SiteRegistry().get_manifest(name)


def get_site_class(name: str) -> type[SiteDriver]:
    return SiteRegistry().get_site_class(name)
