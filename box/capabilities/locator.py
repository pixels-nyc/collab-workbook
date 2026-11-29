"""Resilient multi-tier locators with Shadow-DOM piercing and live drift probing."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Union

from ..core.cdp import CdpConnection
from ..core.errors import SelectorNotFound

_SHADOW_HELPERS_JS = """
const __boxAll = (sel, pierce) => {
  const out = [];
  const walk = (root) => {
    try { out.push(...root.querySelectorAll(sel)); } catch (e) {}
    if (!pierce) return;
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  return out;
};
const __boxOne = (sel, pierce) => __boxAll(sel, pierce)[0] || null;
"""


@dataclass
class SelectorSpec:
    name: str
    candidates: List[str]
    pierce_shadow: bool = True


SpecLike = Union[SelectorSpec, str]


def _normalize(spec: SpecLike) -> SelectorSpec:
    if isinstance(spec, SelectorSpec):
        return spec
    return SelectorSpec(name=spec, candidates=[spec], pierce_shadow=True)


class LocatorCaps:
    def __init__(self, conn: CdpConnection):
        self.c = conn

    def _find_first(self, spec: SpecLike) -> Optional[str]:
        s = _normalize(spec)
        js = (
            f"(() => {{{_SHADOW_HELPERS_JS}"
            f"for (const sel of {json.dumps(s.candidates)}) {{"
            f"  if (__boxOne(sel, {json.dumps(s.pierce_shadow)})) return sel;"
            f"}} return null; }})()"
        )
        return self.c.evaluate(js)

    def exists(self, spec: SpecLike) -> bool:
        return self._find_first(spec) is not None

    def count(self, spec: SpecLike) -> int:
        s = _normalize(spec)
        js = (
            f"(() => {{{_SHADOW_HELPERS_JS}"
            f"for (const sel of {json.dumps(s.candidates)}) {{"
            f"  const n = __boxAll(sel, {json.dumps(s.pierce_shadow)}).length;"
            f"  if (n > 0) return n;"
            f"}} return 0; }})()"
        )
        return int(self.c.evaluate(js) or 0)

    def click(self, spec: SpecLike) -> dict:
        s = _normalize(spec)
        js = (
            f"(() => {{{_SHADOW_HELPERS_JS}"
            f"for (const sel of {json.dumps(s.candidates)}) {{"
            f"  const el = __boxOne(sel, {json.dumps(s.pierce_shadow)});"
            f"  if (el) {{ el.scrollIntoView({{block:'center'}}); el.click(); return sel; }}"
            f"}} return null; }})()"
        )
        matched = self.c.evaluate(js, user_gesture=True)
        if not matched:
            raise SelectorNotFound(f"no element matches {s.name!r}", selector=s.name, candidates=s.candidates)
        return {"selector": s.name, "matched": matched, "clicked": True}

    def text(self, spec: SpecLike) -> str:
        s = _normalize(spec)
        js = (
            f"(() => {{{_SHADOW_HELPERS_JS}"
            f"for (const sel of {json.dumps(s.candidates)}) {{"
            f"  const el = __boxOne(sel, {json.dumps(s.pierce_shadow)});"
            f"  if (el) return {{matched: sel, text: (el.innerText ?? el.textContent ?? '').trim()}};"
            f"}} return null; }})()"
        )
        res = self.c.evaluate(js)
        if not res:
            raise SelectorNotFound(f"no element matches {s.name!r}", selector=s.name, candidates=s.candidates)
        return res["text"]

    def query_all(self, spec: SpecLike, js_map: str, limit: int = 50) -> List[Any]:
        s = _normalize(spec)
        js = (
            f"(() => {{{_SHADOW_HELPERS_JS}"
            f"const fn = ({js_map});"
            f"for (const sel of {json.dumps(s.candidates)}) {{"
            f"  const els = __boxAll(sel, {json.dumps(s.pierce_shadow)});"
            f"  if (els.length) return els.slice(0, {int(limit)}).map((el, i) => fn(el, i));"
            f"}} return []; }})()"
        )
        return self.c.evaluate(js) or []

    def probe(self, specs: Dict[str, SelectorSpec]) -> Dict[str, dict]:
        report: Dict[str, dict] = {}
        for name, spec in specs.items():
            s = _normalize(spec)
            js = (
                f"(() => {{{_SHADOW_HELPERS_JS}"
                f"for (const sel of {json.dumps(s.candidates)}) {{"
                f"  const n = __boxAll(sel, {json.dumps(s.pierce_shadow)}).length;"
                f"  if (n > 0) return {{found: true, matched: sel, count: n}};"
                f"}} return {{found: false, matched: null, count: 0}}; }})()"
            )
            res = self.c.evaluate(js) or {"found": False, "matched": None, "count": 0}
            res["candidates"] = list(s.candidates)
            report[name] = res
        return report
