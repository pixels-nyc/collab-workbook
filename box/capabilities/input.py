"""Text input & keyboard dispatch across native, React-controlled, and rich editors."""
from __future__ import annotations

import json
from typing import Dict, Tuple

from ..core.cdp import CdpConnection
from ..core.errors import SelectorNotFound
from .locator import _SHADOW_HELPERS_JS, SpecLike, _normalize

_KEY_MAP: Dict[str, Tuple[str, int, str]] = {
    "Enter": ("Enter", 13, "\r"),
    "Tab": ("Tab", 9, "\t"),
    "Escape": ("Escape", 27, ""),
    "Backspace": ("Backspace", 8, ""),
    "Delete": ("Delete", 46, ""),
    "ArrowUp": ("ArrowUp", 38, ""),
    "ArrowDown": ("ArrowDown", 40, ""),
    "ArrowLeft": ("ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", 39, ""),
}


class InputCaps:
    def __init__(self, conn: CdpConnection):
        self.c = conn

    def fill(self, spec: SpecLike, text: str, flavor: str = "auto") -> dict:
        s = _normalize(spec)
        js = (
            f"(() => {{{_SHADOW_HELPERS_JS}"
            f"let el = null, matched = null;"
            f"for (const sel of {json.dumps(s.candidates)}) {{"
            f"  el = __boxOne(sel, {json.dumps(s.pierce_shadow)});"
            f"  if (el) {{ matched = sel; break; }}"
            f"}}"
            f"if (!el) return null;"
            f"el.focus();"
            f"let kind = {json.dumps(flavor)};"
            f"if (kind === 'auto') {{"
            f"  if (el.isContentEditable || el.getAttribute('contenteditable') === 'true') kind = 'contenteditable';"
            f"  else if (Object.keys(el).some(k => k.startsWith('__react'))) kind = 'react_controlled';"
            f"  else kind = 'native';"
            f"}}"
            f"if (kind === 'native') {{"
            f"  el.value = {json.dumps(text)};"
            f"  el.dispatchEvent(new Event('input', {{bubbles: true}}));"
            f"  el.dispatchEvent(new Event('change', {{bubbles: true}}));"
            f"}} else if (kind === 'react_controlled') {{"
            f"  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            f"  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;"
            f"  if (setter) setter.call(el, {json.dumps(text)}); else el.value = {json.dumps(text)};"
            f"  el.dispatchEvent(new Event('input', {{bubbles: true}}));"
            f"  el.dispatchEvent(new Event('change', {{bubbles: true}}));"
            f"}} else {{"
            f"  try {{ document.execCommand('selectAll', false, null); document.execCommand('delete', false, null); }} catch (e) {{}}"
            f"}}"
            f"return {{matched, kind}}; }})()"
        )
        res = self.c.evaluate(js, user_gesture=True)
        if not res:
            raise SelectorNotFound(f"no element matches {s.name!r}", selector=s.name, candidates=s.candidates)
        if res["kind"] in ("contenteditable", "quill", "prosemirror"):
            self.insert_text(text)
        return {"selector": s.name, "matched": res["matched"], "flavor": res["kind"], "chars": len(text)}

    def insert_text(self, text: str) -> dict:
        self.c.call("Input.insertText", {"text": text})
        return {"chars": len(text)}

    def press_key(self, key: str, modifiers: int = 0) -> dict:
        code, vk, txt = _KEY_MAP.get(key, (key, ord(key[0].upper()) if len(key) == 1 else 0, key if len(key) == 1 else ""))
        base = {"key": key, "code": code, "windowsVirtualKeyCode": vk, "modifiers": modifiers}
        down = {**base, "type": "rawKeyDown" if not txt else "keyDown"}
        if txt:
            down["text"] = txt
            down["unmodifiedText"] = txt
        self.c.call("Input.dispatchKeyEvent", down)
        self.c.call("Input.dispatchKeyEvent", {**base, "type": "keyUp"})
        return {"key": key, "modifiers": modifiers}
