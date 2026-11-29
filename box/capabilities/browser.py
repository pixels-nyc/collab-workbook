"""System-level browser control and introspection."""
from __future__ import annotations

import base64
from typing import Any, Dict, List

from ..core.cdp import CdpConnection, create_target, list_targets


class BrowserCaps:
    def __init__(self, conn: CdpConnection, port: int):
        self.c = conn
        self.port = port

    def info(self) -> Dict[str, Any]:
        page = self.c.evaluate(
            "({url:location.href,title:document.title,ua:navigator.userAgent,"
            "lang:navigator.language,w:innerWidth,h:innerHeight,dpr:devicePixelRatio})"
        )
        return {"port": self.port, "page": page, "targets": self.tabs()}

    def tabs(self) -> List[Dict[str, Any]]:
        return [
            {"id": t.get("id", ""), "type": t.get("type", ""), "title": t.get("title", ""), "url": t.get("url", "")}
            for t in list_targets(self.port)
        ]

    def goto(self, url: str, timeout: float = 30.0) -> dict:
        self.c.call("Page.enable")
        self.c.call("Page.navigate", {"url": url}, timeout=timeout)
        try:
            self.c.wait_event("Page.loadEventFired", timeout=timeout)
        except Exception:
            pass
        return {"url": self.c.evaluate("location.href")}

    def screenshot(self, path: str, full_page: bool = False) -> dict:
        r = self.c.call("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": full_page})
        with open(path, "wb") as f:
            f.write(base64.b64decode(r["data"]))
        return {"path": path}

    def new_tab(self, url: str = "about:blank") -> dict:
        return create_target(self.port, url=url)

    def focus(self) -> dict:
        self.c.call("Page.bringToFront")
        return {"focused": True}

    def set_viewport(self, w: int, h: int, dpr: float = 1.0) -> dict:
        self.c.call(
            "Emulation.setDeviceMetricsOverride",
            {"width": w, "height": h, "deviceScaleFactor": dpr, "mobile": False},
        )
        return {"width": w, "height": h, "dpr": dpr}

    def set_user_agent(self, ua: str) -> dict:
        self.c.call("Emulation.setUserAgentOverride", {"userAgent": ua})
        return {"ua": ua}
