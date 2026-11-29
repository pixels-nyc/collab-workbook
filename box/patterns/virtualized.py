"""VirtualizedListPattern: incremental scroll + deduplicated item collector."""
from __future__ import annotations

import json
import time
from typing import Any, Callable

from ..capabilities.locator import SelectorSpec


def _as_spec(name: str, spec_or_sel: Any) -> SelectorSpec:
    if isinstance(spec_or_sel, SelectorSpec):
        return spec_or_sel
    return SelectorSpec(name, [str(spec_or_sel)])


class VirtualizedListPattern:
    """Mixin expecting ``self.conn`` and ``self.locator``."""

    def scroll_collect(
        self,
        container_spec: Any,
        item_spec: Any,
        key_fn: Callable[[Any], Any],
        limit: int = 100,
        max_scrolls: int = 15,
        js_map: str = "el => ({text: (el.innerText || '').trim()})",
        pause_s: float = 0.35,
    ) -> list[Any]:
        item_target = _as_spec("item", item_spec)
        container_cands = (
            _as_spec("container", container_spec).candidates
            if container_spec is not None
            else []
        )
        seen: set[Any] = set()
        collected: list[Any] = []
        stale_scrolls = 0

        for step in range(max_scrolls + 1):
            batch = self.locator.query_all(item_target, js_map, limit=limit) or []
            added = 0
            for item in batch:
                key = key_fn(item)
                if key not in seen:
                    seen.add(key)
                    collected.append(item)
                    added += 1
                    if len(collected) >= limit:
                        return collected

            if step >= max_scrolls:
                break

            stale_scrolls = 0 if added else stale_scrolls + 1
            if stale_scrolls >= 2:
                break

            moved = self.conn.evaluate(
                f"""(() => {{
                  const cands = {json.dumps(container_cands)};
                  let el = null;
                  for (const s of cands) {{ el = document.querySelector(s); if (el) break; }}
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
            if not moved and stale_scrolls >= 1:
                break
            time.sleep(pause_s)

        return collected
