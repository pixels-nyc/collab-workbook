"""Browser clipboard via CDP plus PiX OS ``clip`` CLI system bridge."""
from __future__ import annotations

import json
import shutil
import subprocess

from ..core.cdp import CdpConnection
from ..core.errors import BoxError


class ClipboardCaps:
    def __init__(self, conn: CdpConnection, origin: str = ""):
        self.c = conn
        self.origin = origin

    def grant(self, origin: str = "") -> None:
        params: dict = {"permissions": ["clipboardReadWrite", "clipboardSanitizedWrite"]}
        eff = origin or self.origin
        if eff:
            params["origin"] = eff
        self.c.call("Browser.grantPermissions", params)

    def read_page(self) -> str:
        return self.c.evaluate("navigator.clipboard.readText()", user_gesture=True)

    def write_page(self, text: str) -> dict:
        self.c.evaluate(f"navigator.clipboard.writeText({json.dumps(text)})", user_gesture=True)
        return {"chars": len(text)}

    def paste_into_focused(self, text: str) -> dict:
        self.c.call("Input.insertText", {"text": text})
        return {"chars": len(text)}

    @staticmethod
    def system_get() -> str:
        exe = shutil.which("clip")
        if not exe:
            raise BoxError("PiX OS `clip` CLI not on PATH")
        return subprocess.run([exe, "paste", "--raw"], capture_output=True, text=True, timeout=10, check=True).stdout

    @staticmethod
    def system_set(text: str) -> dict:
        exe = shutil.which("clip")
        if not exe:
            raise BoxError("PiX OS `clip` CLI not on PATH")
        subprocess.run([exe, "copy"], input=text, text=True, timeout=10, check=True)
        return {"chars": len(text)}
