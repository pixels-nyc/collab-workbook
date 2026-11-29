"""Base classes for declarative + Python site plugins."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..capabilities import (
    BrowserCaps,
    ClipboardCaps,
    InputCaps,
    InspectCaps,
    LocatorCaps,
    NetworkCaps,
    SelectorSpec,
    StorageCaps,
    UploadCaps,
    WaitCaps,
)
from ..core.cdp import CdpConnection
from ..core.errors import AuthRequired, QuotaExceeded, RateLimited
from ..core.errors_detect import ErrorClassifier
from ..core.safety import GateGuard
from ..core.throttle import SiteThrottle


@dataclass
class SiteManifest:
    """Declarative metadata for a site plugin loaded from ``manifest.json``."""

    name: str
    origins: list[str]
    home_url: str
    driver: str = ""
    patterns: list[str] = field(default_factory=list)
    capabilities: list[str] = field(default_factory=list)
    version: str = "0.1.0"
    description: str = ""
    source_dir: str = ""
    rate_limit: dict[str, Any] = field(default_factory=dict)
    endpoints: list[dict[str, Any]] = field(default_factory=list)
    transport: str = "hybrid"

    @classmethod
    def from_json(cls, path: str | Path) -> "SiteManifest":
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        return cls(
            name=str(data["name"]),
            origins=list(data.get("origins", [])),
            home_url=str(data.get("home_url", "")),
            driver=str(data.get("driver", "")),
            patterns=list(data.get("patterns", [])),
            capabilities=list(data.get("capabilities", [])),
            version=str(data.get("version", "0.1.0")),
            description=str(data.get("description", "")),
            source_dir=str(p.parent),
            rate_limit=dict(data.get("rate_limit", {})),
            endpoints=list(data.get("endpoints", [])),
            transport=str(data.get("transport", "hybrid")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "origins": list(self.origins),
            "home_url": self.home_url,
            "driver": self.driver,
            "patterns": list(self.patterns),
            "capabilities": list(self.capabilities),
            "version": self.version,
            "description": self.description,
            "rate_limit": dict(self.rate_limit),
            "endpoints": list(self.endpoints),
            "transport": self.transport,
        }


class SiteDriver:
    """Base class for site drivers: owns one CDP page connection and binds all capabilities."""

    name: str = "site"
    origin: str = ""
    home_url: str = ""
    selectors: dict[str, SelectorSpec] = {}

    def __init__(
        self,
        port: int,
        profile: str = "",
        target_id: Optional[str] = None,
        timeout: float = 30.0,
        lease: Any = None,
    ):
        self.port = port
        self.profile = profile
        self.lease = lease
        tid = target_id or getattr(lease, "target_id", None)
        self.conn = CdpConnection.to_page(port, target_id=tid, timeout=timeout)
        self.guard = GateGuard()
        self.browser = BrowserCaps(self.conn, port)
        self.locator = LocatorCaps(self.conn)
        self.input = InputCaps(self.conn)
        self.upload = UploadCaps(self.conn)
        self.clipboard = ClipboardCaps(self.conn, self.origin)
        self.storage = StorageCaps(self.conn)
        self.network = NetworkCaps(self.conn)
        self.inspect = InspectCaps(self.conn)
        self.wait = WaitCaps(self.conn, guard=self.guard)
        self.throttle = SiteThrottle(profile or f"port-{port}", self.name)

    def ensure_on_site(self) -> None:
        url = self.conn.evaluate("location.href") or ""
        if self.origin and self.origin not in url:
            self.browser.goto(self.home_url)
            self.wait.until(
                lambda: bool(
                    self.conn.evaluate(
                        "document.readyState === 'complete' || document.readyState === 'interactive'"
                    )
                ),
                timeout=15.0,
                what="site load",
            )
        self.check_gate()

    def check_gate(self) -> None:
        cur = (
            self.conn.evaluate(
                "({u: location.href, t: (document.body && document.body.innerText || '').slice(0, 2000)})"
            )
            or {}
        )
        url = cur.get("u", "")
        text = cur.get("t", "")
        self.guard.check(
            url,
            text,
            profile=self.profile,
            site=self.name,
        )
        err = ErrorClassifier.classify_dom(text, url)
        if err is not None:
            if isinstance(err, (RateLimited, QuotaExceeded)):
                self.throttle.record_error(err)
            raise err

    def probe(self) -> dict[str, Any]:
        return self.locator.probe(self.selectors)

    def doctor(self) -> dict[str, Any]:
        """Run health diagnostics: gate check, DOM error banner, selector probe, and throttle status."""
        url = ""
        text = ""
        auth_ok = True
        auth_error: Optional[dict[str, Any]] = None
        dom_error: Optional[dict[str, Any]] = None
        try:
            cur = (
                self.conn.evaluate(
                    "({u: location.href, t: (document.body && document.body.innerText || '').slice(0, 2000)})"
                )
                or {}
            )
            url = cur.get("u", "")
            text = cur.get("t", "")
            try:
                self.guard.check(url, text, profile=self.profile, site=self.name)
            except AuthRequired as e:
                auth_ok = False
                auth_error = e.to_dict()
            err = ErrorClassifier.classify_dom(text, url)
            if err is not None:
                dom_error = err.to_dict()
        except Exception as e:
            dom_error = {"error": str(e)}

        selectors = self.probe()
        total = len(selectors)
        passed = sum(1 for v in selectors.values() if isinstance(v, dict) and v.get("ok"))
        throttle_status = self.throttle.status()
        healthy = auth_ok and dom_error is None and (total == 0 or passed == total)
        return {
            "site": self.name,
            "url": url,
            "auth_ok": auth_ok,
            "auth_error": auth_error,
            "dom_error": dom_error,
            "selectors": selectors,
            "probe_passed": passed,
            "probe_total": total,
            "probe_rate": f"{passed}/{total}",
            "throttle": throttle_status,
            "healthy": healthy,
        }

    def close(self) -> None:
        try:
            self.conn.close()
        finally:
            if self.lease is not None:
                release = getattr(self.lease, "release", None) or getattr(self.lease, "close", None)
                if callable(release):
                    release()
                else:
                    exit_fn = getattr(self.lease, "__exit__", None)
                    if callable(exit_fn):
                        exit_fn(None, None, None)
                self.lease = None

    def __enter__(self) -> "SiteDriver":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Catalog (API-only) adapter contract — WO-STUDIO-BUS-001.
#
# This lives alongside, NOT instead of, SiteDriver above. SiteDriver owns CDP
# browser drivers; SiteAdapter owns REST/API catalog ingest (HF Hub, Civitai
# REST v1) that feeds cli/src/compute/catalog_db.py. The canonical
# implementation is box/catalog/base.py; the names below are re-exported here
# so both `box.sites.base` and `box.catalog.base` resolve the same registry.
# ---------------------------------------------------------------------------

from box.catalog.base import (  # noqa: E402,F401
    ADAPTER_REGISTRY as SITE_REGISTRY,
    CatalogAdapter as SiteAdapter,
    resolve_adapter as resolve_site,
    register_adapter as register_site,
)
