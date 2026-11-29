"""Cookies, web storage, and 0600 auth-state export/import."""
from __future__ import annotations

import json
import os
import time
from typing import Dict, List, Optional

from ..core.cdp import CdpConnection
from ..core.safety import looks_secret, redact_cookie

_COOKIE_FIELDS = ("name", "value", "domain", "path", "secure", "httpOnly", "sameSite", "expires")


class StorageCaps:
    def __init__(self, conn: CdpConnection):
        self.c = conn

    def cookies(self, urls: Optional[List[str]] = None, reveal: bool = False) -> List[dict]:
        params = {"urls": urls} if urls else {}
        method = "Network.getCookies" if urls else "Storage.getCookies"
        cs = self.c.call(method, params).get("cookies", [])
        return cs if reveal else [redact_cookie(c) for c in cs]

    def set_cookie(self, **cookie) -> dict:
        return self.c.call("Network.setCookie", cookie)

    def clear_cookies(self, domain: Optional[str] = None) -> dict:
        if not domain:
            self.c.call("Network.clearBrowserCookies")
            return {"cleared": "all"}
        n = 0
        target = domain.lstrip(".")
        for ck in self.c.call("Storage.getCookies").get("cookies", []):
            if ck.get("domain", "").lstrip(".").endswith(target):
                self.c.call("Network.deleteCookies", {"name": ck["name"], "domain": ck["domain"], "path": ck.get("path", "/")})
                n += 1
        return {"cleared": n, "domain": domain}

    def web_storage(self, kind: str = "local", reveal: bool = False) -> Dict[str, str]:
        if kind not in ("local", "session"):
            raise ValueError(f"invalid storage kind: {kind!r}")
        data = self.c.evaluate(f"Object.fromEntries(Object.entries({kind}Storage))") or {}
        return data if reveal else {k: ("<masked>" if looks_secret(k) else v) for k, v in data.items()}

    def export_state(self, path: str) -> dict:
        state = {
            "exported": time.time(),
            "cookies": self.c.call("Storage.getCookies").get("cookies", []),
            "localStorage": self.web_storage("local", reveal=True),
        }
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.chmod(path, 0o600)
        return {"path": path, "cookies": len(state["cookies"])}

    def import_state(self, path: str) -> dict:
        with open(path) as f:
            state = json.load(f)
        self.c.call("Network.enable")
        cookies = [{k: v for k, v in ck.items() if k in _COOKIE_FIELDS} for ck in state.get("cookies", [])]
        self.c.call("Storage.setCookies", {"cookies": cookies})
        return {"cookies": len(cookies)}
