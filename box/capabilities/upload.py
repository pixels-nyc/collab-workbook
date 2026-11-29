"""File upload via CDP DOM.setFileInputFiles, Page.fileChooserOpened, or DataTransfer."""
from __future__ import annotations

import base64
import json
import mimetypes
from pathlib import Path
from typing import List

from ..core.cdp import CdpConnection
from ..core.errors import CdpError, SelectorNotFound, Timeout, UploadError
from .locator import _SHADOW_HELPERS_JS, SpecLike, _normalize


def _validate_paths(paths: List[str]) -> List[str]:
    if not paths:
        raise UploadError("no files specified for upload")
    abs_paths = [str(Path(p).expanduser().resolve()) for p in paths]
    for p in abs_paths:
        if not Path(p).is_file():
            raise UploadError(f"upload file not found: {p}", path=p)
    return abs_paths


class UploadCaps:
    def __init__(self, conn: CdpConnection):
        self.c = conn

    def set_files(self, selector_or_spec: SpecLike, paths: List[str]) -> dict:
        abs_paths = _validate_paths(paths)
        s = _normalize(selector_or_spec)
        self.c.call("DOM.enable")
        root = self.c.call("DOM.getDocument", {"depth": 0})["root"]["nodeId"]
        matched, node = None, 0
        for sel in s.candidates:
            res = self.c.call("DOM.querySelector", {"nodeId": root, "selector": sel})
            if res.get("nodeId"):
                matched, node = sel, res["nodeId"]
                break
        if not node:
            raise SelectorNotFound(f"no element matches {s.name!r}", selector=s.name, candidates=s.candidates)
        self.c.call("DOM.setFileInputFiles", {"nodeId": node, "files": abs_paths})
        self.c.evaluate(
            f"((sel)=>{{const e=document.querySelector(sel);"
            f"e&&e.dispatchEvent(new Event('change',{{bubbles:true}}));return true}})({json.dumps(matched)})"
        )
        return {"selector": matched, "files": abs_paths}

    def intercept_chooser(self, trigger_js: str, paths: List[str], timeout: float = 10.0) -> dict:
        abs_paths = _validate_paths(paths)
        self.c.call("Page.enable")
        self.c.call("Page.setInterceptFileChooserDialog", {"enabled": True})
        try:
            self.c.evaluate(trigger_js, user_gesture=True, await_promise=False)
            ev = self.c.wait_event("Page.fileChooserOpened", timeout=timeout)
            self.c.call("DOM.setFileInputFiles", {"files": abs_paths, "backendNodeId": ev["backendNodeId"]})
        except (Timeout, CdpError) as e:
            raise UploadError(f"file chooser interception failed: {e}", cause=str(e)) from e
        finally:
            try:
                self.c.call("Page.setInterceptFileChooserDialog", {"enabled": False})
            except Exception:
                pass
        return {"files": abs_paths, "via": "file-chooser"}

    def drop_or_paste_files(self, spec: SpecLike, paths: List[str]) -> dict:
        abs_paths = _validate_paths(paths)
        s = _normalize(spec)
        payload = []
        for p in abs_paths:
            mime = mimetypes.guess_type(p)[0] or "application/octet-stream"
            b64 = base64.b64encode(Path(p).read_bytes()).decode("ascii")
            payload.append({"name": Path(p).name, "mime": mime, "b64": b64})
        js = (
            f"(() => {{{_SHADOW_HELPERS_JS}"
            f"let el = null, matched = null;"
            f"for (const sel of {json.dumps(s.candidates)}) {{"
            f"  el = __boxOne(sel, {json.dumps(s.pierce_shadow)});"
            f"  if (el) {{ matched = sel; break; }}"
            f"}}"
            f"if (!el) return null;"
            f"const dt = new DataTransfer();"
            f"for (const item of {json.dumps(payload)}) {{"
            f"  const bin = atob(item.b64);"
            f"  const bytes = new Uint8Array(bin.length);"
            f"  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);"
            f"  dt.items.add(new File([bytes], item.name, {{type: item.mime}}));"
            f"}}"
            f"for (const evType of ['dragenter', 'dragover', 'drop']) {{"
            f"  el.dispatchEvent(new DragEvent(evType, {{bubbles: true, cancelable: true, dataTransfer: dt}}));"
            f"}}"
            f"return matched; }})()"
        )
        matched = self.c.evaluate(js, user_gesture=True)
        if not matched:
            raise SelectorNotFound(f"no element matches {s.name!r}", selector=s.name, candidates=s.candidates)
        return {"selector": matched, "files": abs_paths, "via": "drop"}
