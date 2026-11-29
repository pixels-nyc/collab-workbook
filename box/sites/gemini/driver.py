"""Flagship gemini.google.com chat & inference driver."""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from ...core.errors import BoxError, SelectorNotFound
from ...patterns import ChatInterfacePattern, RichEditorPattern
from ..base import SiteDriver
from .selectors import NEW_CHAT_URL, SELECTORS, UPLOAD_ITEM_TEXT

_MODEL_ALIASES: dict[str, str] = {
    "fast": "flash",
    "quick": "flash",
    "reasoning": "thinking",
}


class GeminiDriver(ChatInterfacePattern, RichEditorPattern, SiteDriver):
    """Drives gemini.google.com using ChatInterfacePattern + RichEditorPattern."""

    name = "gemini"
    origin = "https://gemini.google.com"
    home_url = NEW_CHAT_URL
    NEW_CHAT_URL = NEW_CHAT_URL
    selectors = SELECTORS

    def _active_model_label(self) -> str:
        spec = self.selectors["model_picker"]
        rows = self.locator.query_all(
            spec,
            "el => (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim()",
            limit=1,
        ) or []
        return " ".join(str(rows[0] if rows else "").split())

    def _open_model_menu(self) -> list[dict[str, Any]]:
        picker = self.selectors["model_picker"]
        opt_spec = self.selectors["model_option"]
        self.locator.click(picker)
        self.wait.until(
            lambda: self.locator.exists(opt_spec),
            timeout=5.0,
            what="model menu options",
            check_gate=self.check_gate,
        )
        items = self.locator.query_all(
            opt_spec,
            """el => ({
              label: (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim(),
              selected: el.getAttribute('aria-checked') === 'true' || el.getAttribute('aria-selected') === 'true' || /selected|active/i.test(el.className || ''),
              disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true'
            })""",
            limit=30,
        ) or []
        return [it for it in items if isinstance(it, dict) and it.get("label")]

    def _close_model_menu(self) -> None:
        try:
            self.conn.call(
                "Input.dispatchKeyEvent",
                {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
            )
            self.conn.call(
                "Input.dispatchKeyEvent",
                {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27},
            )
        except Exception:
            pass

    def models(self) -> dict[str, Any]:
        """List available Gemini models and the currently active model."""
        self.ensure_on_site()
        active = self._active_model_label()
        items = self._open_model_menu()
        self._close_model_menu()
        for it in items:
            if it.get("selected") and it.get("label"):
                active = it["label"]
                break
        return {"active": active, "models": items}

    def select_model(self, name: str) -> dict[str, Any]:
        """Select a Gemini model by case-insensitive name, substring, or alias."""
        query = (name or "").strip()
        if not query:
            raise BoxError("model name must be non-empty", reason="invalid_argument")
        self.ensure_on_site()
        previous = self._active_model_label()
        items = self._open_model_menu()
        labels = [it["label"] for it in items]

        q_lower = query.lower()
        alias = _MODEL_ALIASES.get(q_lower)
        exact = [it for it in items if it["label"].lower() == q_lower]
        if len(exact) == 1:
            chosen = exact[0]
        else:
            matches = [
                it for it in items
                if q_lower in it["label"].lower() or (alias and alias in it["label"].lower())
            ]
            if not matches:
                self._close_model_menu()
                raise SelectorNotFound(
                    f"model {name!r} not found; available: {', '.join(labels) or '(none)'}",
                    reason="model_not_found",
                    available=labels,
                )
            if len(matches) > 1:
                self._close_model_menu()
                raise SelectorNotFound(
                    f"ambiguous model {name!r}; matches: {', '.join(m['label'] for m in matches)}",
                    reason="ambiguous_model",
                    matches=[m["label"] for m in matches],
                )
            chosen = matches[0]

        if chosen.get("disabled"):
            self._close_model_menu()
            raise BoxError(f"model {chosen['label']!r} is disabled", reason="model_disabled")

        target_label = chosen["label"]
        opt_cands = json.dumps(self.selectors["model_option"].candidates)
        clicked = self.conn.evaluate(
            f"""(() => {{
              const want = {json.dumps(target_label)};
              for (const sel of {opt_cands}) {{
                for (const el of document.querySelectorAll(sel)) {{
                  const txt = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                  if (txt === want) {{ el.click(); return true; }}
                }}
              }}
              return false;
            }})()"""
        )
        if not clicked:
            self._close_model_menu()
            raise SelectorNotFound(f"failed to click model option {target_label!r}", reason="model_not_found")
        time.sleep(0.25)
        return {
            "selected": target_label,
            "previous": previous,
            "changed": target_label.lower() != previous.lower(),
            "models": labels,
        }

    def attach(self, files: list[str], timeout: float = 15.0) -> dict[str, Any]:
        """Attach local files via the Gemini upload menu and CDP file-chooser intercept."""
        btn_cands = json.dumps(self.selectors["upload_menu_btn"].candidates)
        item_text = json.dumps(UPLOAD_ITEM_TEXT)
        trigger_js = f"""(async () => {{
          let btn = null;
          for (const sel of {btn_cands}) {{
            btn = document.querySelector(sel);
            if (btn) break;
          }}
          if (!btn) throw new Error('upload button not found');
          btn.click();
          await new Promise(r => setTimeout(r, 400));
          const it = [...document.querySelectorAll('button, [role=menuitem]')].find(
            e => (e.innerText || e.textContent || '').includes({item_text})
          );
          if (!it) throw new Error('upload menu item not found');
          it.click();
        }})()"""
        res = self.upload.intercept_chooser(trigger_js, files, timeout=timeout)
        chip_spec = self.selectors.get("upload_chip")
        if chip_spec is not None:
            self.wait.until(
                lambda: self.locator.exists(chip_spec),
                timeout=min(timeout, 10.0),
                what="upload chip",
            )
        return res
