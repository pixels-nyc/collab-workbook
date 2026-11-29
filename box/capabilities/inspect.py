"""DOM inspection: compact Accessibility tree and Shadow-DOM-piercing selector suggestions."""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List

from ..core.cdp import CdpConnection
from ..core.errors import CdpError

_LANDMARK_ROLES = frozenset({
    "RootWebArea", "main", "navigation", "banner", "contentinfo", "complementary",
    "region", "search", "form", "dialog", "alertdialog", "heading", "list",
    "listitem", "table", "row", "cell", "button", "link", "textbox", "searchbox",
    "combobox", "checkbox", "radio", "switch", "tab", "tabpanel", "menuitem",
    "menu", "slider", "spinbutton", "img",
})

_SUGGEST_JS = r"""
((maxElements, pierce) => {
  const HASHED_CLS = /^(?:css-|sc-|jsx-|emotion-|_|[a-z]{1,3}-[0-9a-f]{4,}|[a-z0-9]{1,4}_[a-z0-9]{5,})/i;
  const HASHED_ID = /^(?::r\d+:|ember\d+|react-|mui-|radix-|headlessui-|css-|\d+$|[0-9a-f]{8,})/i;
  const INTERACTIVE = 'a[href],button,input,select,textarea,[role],[contenteditable="true"],[data-testid],[data-test-id],[data-test]';

  const collect = (root, out) => {
    try {
      for (const el of root.querySelectorAll(INTERACTIVE)) {
        out.push(el);
        if (out.length >= maxElements * 3) return;
      }
    } catch (e) {}
    if (!pierce) return;
    try {
      for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) {
          collect(el.shadowRoot, out);
          if (out.length >= maxElements * 3) return;
        }
      }
    } catch (e) {}
  };

  const esc = (v) => String(v).replace(/\\/g, '\\\\').replace(/"/g, '\\"');
  const isVisible = (el) => {
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
    const st = getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && (r.width > 0 || r.height > 0);
  };

  const els = [];
  collect(document, els);
  const seenEl = new Set();
  const results = [];

  for (const el of els) {
    if (seenEl.has(el) || !isVisible(el)) continue;
    seenEl.add(el);

    const tag = (el.tagName || '').toLowerCase();
    const testid = el.getAttribute('data-testid') || el.getAttribute('data-test-id') || el.getAttribute('data-test');
    const aria = el.getAttribute('aria-label');
    const role = el.getAttribute('role');
    const nameAttr = el.getAttribute('name');
    const placeholder = el.getAttribute('placeholder');
    const id = el.id || '';
    const classes = Array.from(el.classList || []).filter(c => c && c.length <= 40 && !HASHED_CLS.test(c));

    const cands = [];
    let rank = 99;
    let label = '';

    if (el.hasAttribute('data-testid')) {
      cands.push(`[data-testid="${esc(testid)}"]`);
      rank = Math.min(rank, 1);
      label = label || testid;
    } else if (el.hasAttribute('data-test-id')) {
      cands.push(`[data-test-id="${esc(testid)}"]`);
      rank = Math.min(rank, 1);
      label = label || testid;
    } else if (el.hasAttribute('data-test')) {
      cands.push(`[data-test="${esc(testid)}"]`);
      rank = Math.min(rank, 1);
      label = label || testid;
    }

    if (aria) {
      cands.push(`[aria-label="${esc(aria)}"]`);
      rank = Math.min(rank, 2);
      label = label || aria;
    }

    if (role && aria) {
      cands.push(`${tag}[role="${esc(role)}"][aria-label="${esc(aria)}"]`);
      rank = Math.min(rank, 3);
      label = label || `${role}_${aria}`;
    } else if (role && nameAttr) {
      cands.push(`${tag}[role="${esc(role)}"][name="${esc(nameAttr)}"]`);
      rank = Math.min(rank, 3);
      label = label || `${role}_${nameAttr}`;
    } else if (role && placeholder) {
      cands.push(`${tag}[role="${esc(role)}"][placeholder="${esc(placeholder)}"]`);
      rank = Math.min(rank, 3);
      label = label || `${role}_${placeholder}`;
    } else if (nameAttr) {
      cands.push(`${tag}[name="${esc(nameAttr)}"]`);
      rank = Math.min(rank, 3);
      label = label || nameAttr;
    } else if (placeholder) {
      cands.push(`${tag}[placeholder="${esc(placeholder)}"]`);
      rank = Math.min(rank, 3);
      label = label || placeholder;
    }

    if (id && !HASHED_ID.test(id)) {
      cands.push(`#${id.replace(/([^\w-])/g, '\\$1')}`);
      rank = Math.min(rank, 4);
      label = label || id;
    }

    if (classes.length) {
      cands.push(`${tag}.${classes.slice(0, 2).join('.')}`);
      rank = Math.min(rank, 5);
      label = label || classes[0];
    }

    if (!cands.length) continue;
    const text = (el.innerText || el.value || '').trim().slice(0, 60);
    label = label || text || tag;
    results.push({rank, label, tag, candidates: cands});
  }

  results.sort((a, b) => a.rank - b.rank);
  return results.slice(0, maxElements);
})
"""

_A11Y_FALLBACK_JS = r"""
((maxNodes) => {
  const q = 'header,nav,main,aside,footer,form,section[aria-label],h1,h2,h3,a[href],button,input,select,textarea,[role],[contenteditable="true"]';
  const out = [];
  const walk = (root) => {
    try {
      for (const el of root.querySelectorAll(q)) {
        if (out.length >= maxNodes) return;
        const tag = (el.tagName || '').toLowerCase();
        const role = el.getAttribute('role') || ({
          a: 'link', button: 'button', nav: 'navigation', main: 'main',
          header: 'banner', footer: 'contentinfo', aside: 'complementary',
          form: 'form', h1: 'heading', h2: 'heading', h3: 'heading',
          select: 'combobox', textarea: 'textbox',
        }[tag] || (tag === 'input' ? (el.type || 'textbox') : tag));
        const name = (
          el.getAttribute('aria-label') || el.getAttribute('placeholder') ||
          el.getAttribute('alt') || el.getAttribute('title') ||
          el.innerText || el.value || ''
        ).trim().slice(0, 120);
        if (!name && !el.getAttribute('role')) continue;
        const node = {role, name};
        if (el.disabled) node.disabled = true;
        out.push(node);
      }
    } catch (e) {}
    try {
      for (const el of root.querySelectorAll('*')) {
        if (out.length >= maxNodes) return;
        if (el.shadowRoot) walk(el.shadowRoot);
      }
    } catch (e) {}
  };
  walk(document);
  return out.slice(0, maxNodes);
})
"""


def _slugify(text: str, fallback: str = "el") -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", (text or "").strip().lower()).strip("_")
    if not s:
        s = fallback
    if s[0].isdigit():
        s = f"el_{s}"
    return s[:40]


class InspectCaps:
    """Compact accessibility-tree and Shadow-DOM-piercing selector inspection."""

    def __init__(self, conn: CdpConnection):
        self.c = conn

    def a11y_tree(self, max_nodes: int = 120) -> List[Dict[str, Any]]:
        try:
            try:
                self.c.call("Accessibility.enable")
            except CdpError:
                pass
            res = self.c.call("Accessibility.getFullAXTree")
            raw_nodes = res.get("nodes", []) if isinstance(res, dict) else []
            compact: List[Dict[str, Any]] = []
            for n in raw_nodes:
                if n.get("ignored"):
                    continue
                role = (n.get("role") or {}).get("value", "")
                name = ((n.get("name") or {}).get("value") or "").strip()
                if not name and role not in _LANDMARK_ROLES:
                    continue
                if role in ("none", "generic", "InlineTextBox", "StaticText") and not name:
                    continue
                entry: Dict[str, Any] = {"role": role, "name": name[:160]}
                val = (n.get("value") or {}).get("value")
                if val is not None and val != "":
                    entry["value"] = str(val)[:160]
                for prop in n.get("properties") or ():
                    pname = prop.get("name")
                    if pname in ("level", "checked", "disabled", "expanded", "focused", "required"):
                        pval = (prop.get("value") or {}).get("value")
                        if pval is not None:
                            entry[pname] = pval
                compact.append(entry)
                if len(compact) >= max_nodes:
                    break
            return compact
        except CdpError:
            return self.c.evaluate(f"({_A11Y_FALLBACK_JS})({int(max_nodes)})") or []

    def suggest_selectors(
        self, max_elements: int = 60, pierce_shadow: bool = True
    ) -> List[Dict[str, Any]]:
        raw = self.c.evaluate(
            f"({_SUGGEST_JS})({int(max_elements)}, {json.dumps(bool(pierce_shadow))})"
        ) or []
        used_names: Dict[str, int] = {}
        out: List[Dict[str, Any]] = []
        for item in raw:
            base = _slugify(item.get("label", ""), fallback=item.get("tag", "el"))
            idx = used_names.get(base, 0) + 1
            used_names[base] = idx
            name = base if idx == 1 else f"{base}_{idx}"
            out.append({
                "name": name,
                "candidates": list(item.get("candidates", [])),
                "pierce_shadow": bool(pierce_shadow),
            })
        return out
