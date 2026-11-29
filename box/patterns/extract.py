"""ExtractPattern: declarative DOM & JSON extraction with pagination, dedupe, and SchemaDrift."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

from ..capabilities.locator import SelectorSpec, _SHADOW_HELPERS_JS
from ..core.errors import SchemaDrift


_MISSING = object()


@dataclass
class ExtractField:
    name: str
    selector: str = ""
    attr: str = "text"
    path: str = ""
    required: bool = False
    default: Any = None


@dataclass
class ExtractSpec:
    item_selector: str | SelectorSpec
    fields: list[ExtractField] = field(default_factory=list)
    pagination: str = "none"  # "none" | "next_button" | "infinite_scroll"
    next_selector: str | SelectorSpec = ""
    scroll_container: str = ""
    max_pages: int = 10
    max_items: int = 200
    dedupe_key: Optional[str] = None
    pierce_shadow: bool = True
    pause_s: float = 0.4


def _coerce_field(f: ExtractField | dict[str, Any]) -> ExtractField:
    if isinstance(f, ExtractField):
        return f
    return ExtractField(
        name=str(f["name"]),
        selector=str(f.get("selector", "")),
        attr=str(f.get("attr", "text")),
        path=str(f.get("path", "")),
        required=bool(f.get("required", False)),
        default=f.get("default", None),
    )


def _coerce_spec(spec: ExtractSpec | dict[str, Any]) -> ExtractSpec:
    if isinstance(spec, ExtractSpec):
        spec.fields = [_coerce_field(f) for f in spec.fields]
        return spec
    return ExtractSpec(
        item_selector=spec["item_selector"],
        fields=[_coerce_field(f) for f in spec.get("fields", [])],
        pagination=str(spec.get("pagination", "none")),
        next_selector=spec.get("next_selector", ""),
        scroll_container=str(spec.get("scroll_container", "")),
        max_pages=int(spec.get("max_pages", 10)),
        max_items=int(spec.get("max_items", 200)),
        dedupe_key=spec.get("dedupe_key"),
        pierce_shadow=bool(spec.get("pierce_shadow", True)),
        pause_s=float(spec.get("pause_s", 0.4)),
    )


def _resolve_path(obj: Any, path: str) -> Any:
    if not path or path == ".":
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


class ExtractPattern:
    """Mixin expecting ``self.conn`` (and optionally ``self.locator``, ``self.throttle``, ``self.check_gate``)."""

    def extract_dom(self, spec: ExtractSpec | dict[str, Any]) -> list[dict[str, Any]]:
        s = _coerce_spec(spec)
        item_cands = (
            s.item_selector.candidates
            if isinstance(s.item_selector, SelectorSpec)
            else [str(s.item_selector)]
        )
        next_cands = (
            s.next_selector.candidates
            if isinstance(s.next_selector, SelectorSpec)
            else ([str(s.next_selector)] if s.next_selector else [])
        )
        field_defs = [
            {
                "name": f.name,
                "selector": f.selector,
                "attr": f.attr,
                "required": f.required,
                "default": f.default,
            }
            for f in s.fields
        ]

        seen: set[Any] = set()
        collected: list[dict[str, Any]] = []
        stale_steps = 0

        for step in range(max(1, s.max_pages)):
            throttle = getattr(self, "throttle", None)
            if throttle is not None and hasattr(throttle, "before_request"):
                throttle.before_request()
            check_gate = getattr(self, "check_gate", None)
            if callable(check_gate):
                check_gate()

            js = f"""(() => {{
              {_SHADOW_HELPERS_JS}
              const itemCands = {json.dumps(item_cands)};
              const pierce = {json.dumps(s.pierce_shadow)};
              const fields = {json.dumps(field_defs)};
              let rows = [];
              for (const sel of itemCands) {{
                rows = __boxAll(sel, pierce);
                if (rows.length) break;
              }}
              const findInRow = (row, sel) => {{
                if (!sel || sel === '.' || sel === ':self') return row;
                let el = row.querySelector(sel);
                if (!el && pierce && row.shadowRoot) el = row.shadowRoot.querySelector(sel);
                return el;
              }};
              const readAttr = (el, attr) => {{
                if (attr === 'text') return (el.innerText ?? el.textContent ?? '').trim();
                if (attr === 'html') return el.innerHTML ?? '';
                if (attr === 'value') return el.value ?? '';
                const v = el.getAttribute ? el.getAttribute(attr) : null;
                return v !== null ? v : (el[attr] !== undefined ? el[attr] : null);
              }};
              return rows.map((row) => {{
                const out = {{}};
                for (const f of fields) {{
                  const target = findInRow(row, f.selector);
                  if (!target) {{
                    out[f.name] = {{__missing: true}};
                    continue;
                  }}
                  const val = readAttr(target, f.attr);
                  if (val === null || val === undefined || val === '') {{
                    out[f.name] = {{__missing: true}};
                  }} else {{
                    out[f.name] = {{value: val}};
                  }}
                }}
                return out;
              }});
            }})()"""

            raw_rows = self.conn.evaluate(js) or []
            added = 0
            for raw in raw_rows:
                item: dict[str, Any] = {}
                for f in s.fields:
                    cell = raw.get(f.name)
                    if not isinstance(cell, dict) or cell.get("__missing"):
                        if f.required:
                            raise SchemaDrift(
                                f"missing required DOM field {f.name!r}",
                                field=f.name,
                                selector=f.selector,
                            )
                        item[f.name] = f.default
                    else:
                        item[f.name] = cell.get("value")

                if s.dedupe_key is not None:
                    key = item.get(s.dedupe_key)
                    if key is not None:
                        if key in seen:
                            continue
                        seen.add(key)

                collected.append(item)
                added += 1
                if len(collected) >= s.max_items:
                    return collected[: s.max_items]

            if s.pagination == "none" or step + 1 >= s.max_pages:
                break

            if s.pagination == "next_button":
                if not next_cands:
                    break
                clicked = self.conn.evaluate(
                    f"""(() => {{
                      {_SHADOW_HELPERS_JS}
                      for (const sel of {json.dumps(next_cands)}) {{
                        const btn = __boxOne(sel, {json.dumps(s.pierce_shadow)});
                        if (btn && !btn.disabled && btn.getAttribute('aria-disabled') !== 'true') {{
                          btn.scrollIntoView({{block: 'center'}});
                          btn.click();
                          return true;
                        }}
                      }}
                      return false;
                    }})()""",
                    user_gesture=True,
                )
                if not clicked:
                    break
                time.sleep(s.pause_s)
            elif s.pagination == "infinite_scroll":
                stale_steps = 0 if added else stale_steps + 1
                if stale_steps >= 2:
                    break
                moved = self.conn.evaluate(
                    f"""(() => {{
                      const sel = {json.dumps(s.scroll_container)};
                      const el = sel ? document.querySelector(sel) : null;
                      if (!el) {{
                        const prev = window.scrollY;
                        window.scrollBy(0, Math.max(200, window.innerHeight * 0.8));
                        return window.scrollY > prev;
                      }}
                      const prev = el.scrollTop;
                      el.scrollTop += Math.max(200, el.clientHeight * 0.8);
                      return el.scrollTop > prev;
                    }})()"""
                )
                if not moved and stale_steps >= 1:
                    break
                time.sleep(s.pause_s)
            else:
                break

        return collected

    def extract_json(
        self,
        payload: Any,
        items_path: str,
        fields: Sequence[ExtractField | dict[str, Any]],
        dedupe_key: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError as e:
                raise SchemaDrift(f"invalid JSON payload: {e}")
        items = _resolve_path(payload, items_path)
        if not isinstance(items, list):
            raise SchemaDrift(
                f"items_path {items_path!r} did not resolve to a list",
                items_path=items_path,
            )

        coerced_fields = [_coerce_field(f) for f in fields]
        seen: set[Any] = set()
        out: list[dict[str, Any]] = []
        for raw in items:
            row: dict[str, Any] = {}
            for f in coerced_fields:
                path = f.path or f.name
                val = _resolve_path(raw, path)
                if val is _MISSING or val is None:
                    if f.required:
                        raise SchemaDrift(
                            f"missing required JSON field {f.name!r}",
                            field=f.name,
                            path=path,
                        )
                    row[f.name] = f.default
                else:
                    row[f.name] = val
            if dedupe_key is not None:
                key = row.get(dedupe_key)
                if key is not None:
                    if key in seen:
                        continue
                    seen.add(key)
            out.append(row)
        return out
