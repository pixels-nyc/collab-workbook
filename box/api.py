"""Canonical Box facade powering SDK, CLI, HTTP/UDS daemon, and MCP.

Every method returns a JSON-serializable dict ``{"ok": True, ...}`` and raises
``BoxError`` subclasses on failure.
"""
from __future__ import annotations

from typing import Any, Callable, List, Optional

from .capabilities.clipboard import ClipboardCaps
from .core import session
from .core.errors import BoxError, SessionNotFound
from .core.leases import acquire_tab
from .patterns import ApiTapPattern, ExtractPattern
from .sites.base import SiteDriver
from .sites.registry import get_manifest, get_site_class, list_sites
from .sites.scaffold import merge_endpoints, scaffold_site


class _GenericDriver(ApiTapPattern, ExtractPattern, SiteDriver):
    """Generic driver composing ApiTapPattern + ExtractPattern for Box facade ops."""


class Box:
    """Single-entry facade for PiX OS browser and site automation."""

    def __init__(self, profile: Optional[str] = None, port: Optional[int] = None, timeout: float = 30.0):
        self.profile = profile
        self.port = port
        self.timeout = timeout

    # -- sessions --------------------------------------------------------------

    def start(self, profile: str, url: Optional[str] = None, headless: bool = False) -> dict:
        return {"ok": True, **session.start(profile, url=url, headless=headless)}

    def stop(self, profile: str) -> dict:
        return {"ok": True, **session.stop(profile)}

    def status(self) -> dict:
        return {"ok": True, "sessions": session.status(), "sites": list_sites()}

    # -- site handle & tab lease -----------------------------------------------

    def site(self, name: str, chat_id: Optional[str] = None) -> SiteDriver:
        """Resolve session, acquire a per-tab flock lease, and instantiate site driver."""
        r = session.resolve(self.profile, self.port)
        manifest = get_manifest(name)
        url_prefix = manifest.origins[0] if manifest.origins else None
        lease_profile = r.get("profile") or f"port-{r['port']}"
        lease = acquire_tab(
            lease_profile,
            r["port"],
            url_prefix=url_prefix,
            key=chat_id,
            open_url=manifest.home_url or None,
        )
        try:
            return get_site_class(name)(
                r["port"],
                r.get("profile", ""),
                target_id=lease.target_id,
                timeout=self.timeout,
                lease=lease,
            )
        except Exception:
            lease.__exit__(None, None, None)
            raise

    def _any(self) -> _GenericDriver:
        """Bind a generic SiteDriver to any open page target without forcing site navigation."""
        r = session.resolve(self.profile, self.port)
        return _GenericDriver(r["port"], r.get("profile", ""), timeout=self.timeout)

    # -- generic browser / OS ops ----------------------------------------------

    def info(self) -> dict:
        with self._any() as s:
            return {"ok": True, **s.browser.info()}

    def tabs(self) -> dict:
        with self._any() as s:
            return {"ok": True, "tabs": s.browser.tabs()}

    def goto(self, url: str) -> dict:
        with self._any() as s:
            return {"ok": True, **s.browser.goto(url, timeout=self.timeout)}

    def screenshot(self, path: str, full_page: bool = False) -> dict:
        with self._any() as s:
            return {"ok": True, **s.browser.screenshot(path, full_page)}

    def cookies(self, reveal: bool = False, urls: Optional[List[str]] = None) -> dict:
        with self._any() as s:
            return {"ok": True, "cookies": s.storage.cookies(urls, reveal)}

    def storage(self, kind: str = "local", reveal: bool = False) -> dict:
        with self._any() as s:
            return {"ok": True, "items": s.storage.web_storage(kind, reveal)}

    def tokens(self, url_filter: str = "", seconds: float = 5.0) -> dict:
        with self._any() as s:
            return {"ok": True, "tokens": s.network.capture_headers(url_filter=url_filter, seconds=seconds)}

    def export_auth(self, path: str) -> dict:
        with self._any() as s:
            return {"ok": True, **s.storage.export_state(path)}

    def import_auth(self, path: str) -> dict:
        with self._any() as s:
            return {"ok": True, **s.storage.import_state(path)}

    def upload(self, selector: str, files: List[str]) -> dict:
        with self._any() as s:
            return {"ok": True, **s.upload.set_files(selector, files)}

    def clipboard(self, op: str, text: str = "", system: bool = False) -> dict:
        if system:
            if op == "get":
                return {"ok": True, "text": ClipboardCaps.system_get()}
            return {"ok": True, **ClipboardCaps.system_set(text)}
        with self._any() as s:
            s.clipboard.grant()
            if op == "get":
                return {"ok": True, "text": s.clipboard.read_page()}
            return {"ok": True, **s.clipboard.write_page(text)}

    def sites(self) -> dict:
        return {"ok": True, "sites": list_sites()}

    # -- gemini pilot ops ------------------------------------------------------

    def gemini_ask(
        self,
        prompt: str,
        files: Optional[List[str]] = None,
        chat: Optional[str] = None,
        new_chat: bool = False,
        model: Optional[str] = None,
        wait: bool = True,
        timeout: float = 120.0,
        on_delta: Optional[Callable[[str], None]] = None,
        thread_key: Optional[str] = None,
    ) -> dict:
        with self.site("gemini", chat_id=chat) as g:
            if chat:
                g.open_chat(chat)
            return {
                "ok": True,
                **g.send(
                    prompt,
                    files=files,
                    wait=wait,
                    timeout=timeout,
                    new_chat=new_chat,
                    model=model,
                    on_delta=on_delta,
                    thread_key=thread_key,
                ),
            }

    def gemini_chats(self, limit: int = 50) -> dict:
        with self.site("gemini") as g:
            return {"ok": True, "chats": g.list_chats(limit)}

    def gemini_read(self, chat: Optional[str] = None, last: Optional[int] = None) -> dict:
        with self.site("gemini", chat_id=chat) as g:
            if chat:
                g.open_chat(chat)
            return {"ok": True, "chat_id": g.current_chat_id(), "turns": g.read_chat(last)}

    def gemini_new(self) -> dict:
        with self.site("gemini") as g:
            return {"ok": True, **g.new_chat()}

    def gemini_probe(self) -> dict:
        with self.site("gemini") as g:
            return {"ok": True, "selectors": g.probe()}

    def openrouter_budget(self) -> dict:
        from box.sites.openrouter.driver import fetch_key_budget_via_api
        return fetch_key_budget_via_api()

    def gemini_models(self) -> dict:
        with self.site("gemini") as g:
            return {"ok": True, **g.models()}

    def gemini_model(self, name: Optional[str] = None) -> dict:
        with self.site("gemini") as g:
            if name is None:
                return {"ok": True, **g.models()}
            return {"ok": True, **g.select_model(name)}

    # -- discovery, extraction, resilience, authoring --------------------------

    def inspect(self, max_nodes: int = 120, max_elements: int = 60) -> dict:
        with self._any() as s:
            return {
                "ok": True,
                "a11y": s.inspect.a11y_tree(max_nodes=max_nodes),
                "selectors": s.inspect.suggest_selectors(max_elements=max_elements),
            }

    def discover(self, url_filter: str = "", seconds: float = 10.0, save: Optional[str] = None) -> dict:
        with self._any() as s:
            res = s.network.discover_apis(url_filter=url_filter, seconds=seconds)
        out: dict[str, Any] = {"ok": True, **res}
        if save:
            out["merged"] = merge_endpoints(save, res.get("endpoints", []))
        return out

    def fetch(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Optional[dict[str, str]] = None,
        mode: str = "page",
        expect_json: bool = False,
    ) -> dict:
        if mode not in ("page", "direct"):
            raise BoxError(f"invalid fetch mode {mode!r}: expected 'page' or 'direct'", code="invalid_argument")
        with self._any() as s:
            if mode == "page":
                res = s.page_fetch(url, method=method, body=body, headers=headers, expect_json=expect_json)
            else:
                res = s.direct_fetch(url, method=method, body=body, headers=headers, expect_json=expect_json)
            return {"ok": True, **res}

    def extract(self, spec: dict) -> dict:
        if "payload" in spec:
            items = ExtractPattern().extract_json(
                spec["payload"],
                spec.get("items_path", ""),
                spec.get("fields", []),
                dedupe_key=spec.get("dedupe_key"),
            )
            return {"ok": True, "items": items, "count": len(items)}
        with self._any() as s:
            items = s.extract_dom(spec)
            return {"ok": True, "items": items, "count": len(items)}

    def record(
        self,
        seconds: float = 10.0,
        url_filter: str = "",
        out: Optional[str] = None,
        max_body_kb: int = 64,
    ) -> dict:
        with self._any() as s:
            res = s.network.record_session(
                seconds=seconds,
                url_filter=url_filter,
                out_path=out,
                max_body_kb=max_body_kb,
            )
            return {"ok": True, **res}

    def scaffold(
        self,
        name: str,
        url: str,
        preset: str = "scraper",
        builtin: bool = False,
        force: bool = False,
        from_live: bool = False,
    ) -> dict:
        selectors = None
        endpoints = None
        if from_live:
            with self._any() as s:
                selectors = s.inspect.suggest_selectors(max_elements=40)
                disc = s.network.discover_apis(seconds=3.0)
                endpoints = disc.get("endpoints", [])
        res = scaffold_site(
            name,
            url,
            preset=preset,
            builtin=builtin,
            selectors=selectors,
            endpoints=endpoints,
            force=force,
        )
        return {"ok": True, **res}

    def doctor(self, site: Optional[str] = None) -> dict:
        if site:
            with self.site(site) as s:
                return {"ok": True, **s.doctor()}
        try:
            session.resolve(self.profile, self.port)
        except SessionNotFound:
            return {
                "ok": True,
                "healthy": True,
                "sessions": session.status(),
                "sites": list_sites(),
                "note": "no active browser session",
            }
        with self._any() as s:
            return {"ok": True, **s.doctor(), "sessions": session.status(), "sites": list_sites()}
