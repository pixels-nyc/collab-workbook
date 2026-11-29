"""ChatInterfacePattern: reusable lifecycle for LLM chat SPAs."""
from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Optional

from ..capabilities.locator import SelectorSpec
from ..core.errors import SelectorNotFound, Unsupported

_DEFAULT_CHAT_ID_RE = re.compile(r"/(?:app|c|chat)/([A-Za-z0-9_-]+)")


def _as_spec(name: str, spec_or_sel: Any) -> SelectorSpec:
    if isinstance(spec_or_sel, SelectorSpec):
        return spec_or_sel
    return SelectorSpec(name, [str(spec_or_sel)])


_READ_TURN_JS = """(el, userSel, modelTextSel) => {
  const isUser = !!(userSel && el.matches && el.matches(userSel));
  const role = isUser ? 'user' : 'model';
  const root = (!isUser && modelTextSel && el.querySelector(modelTextSel)) || el;
  const hasRich = root.querySelector && root.querySelector('pre, code, p, li, h1, h2, h3, h4, h5, h6, blockquote');
  if (!hasRich) {
    return {role, text: (root.innerText || root.textContent || '').trim()};
  }
  const out = [];
  const walk = (node) => {
    if (node.nodeType === 3) {
      out.push(node.nodeValue || '');
      return;
    }
    if (node.nodeType !== 1) return;
    const tag = node.tagName.toLowerCase();
    if (tag === 'pre') {
      const code = node.querySelector('code');
      const cls = (code && code.className) || node.className || '';
      const m = String(cls).match(/language-([A-Za-z0-9_+-]+)/);
      const lang = m ? m[1] : '';
      const body = (code ? code.innerText : node.innerText) || '';
      out.push('\\n```' + lang + '\\n' + body.replace(/\\n+$/, '') + '\\n```\\n');
      return;
    }
    if (tag === 'code') {
      out.push('`' + (node.innerText || node.textContent || '') + '`');
      return;
    }
    if (tag === 'br') { out.push('\\n'); return; }
    if (tag === 'li') {
      out.push('\\n- ');
      for (const c of node.childNodes) walk(c);
      return;
    }
    if (/^h[1-6]$/.test(tag)) {
      out.push('\\n' + '#'.repeat(Number(tag[1])) + ' ');
      for (const c of node.childNodes) walk(c);
      out.push('\\n');
      return;
    }
    const block = tag === 'p' || tag === 'div' || tag === 'blockquote';
    if (block && out.length && !out[out.length - 1].endsWith('\\n')) out.push('\\n');
    for (const c of node.childNodes) walk(c);
    if (block) out.push('\\n');
  };
  walk(root);
  const text = out.join('').replace(/\\n{3,}/g, '\\n\\n').trim();
  return {role, text: text || (root.innerText || '').trim()};
}"""


class ChatInterfacePattern:
    """Mixin for LLM chat SPAs.

    Subclasses define ``origin``, ``home_url``, and selectors either in
    ``self.selectors`` or as uppercase attributes (``PROMPT_BOX``, ``SEND_BUTTON``,
    ``STOP_BUTTON``, ``USER_TURN``, ``MODEL_TURN``, ``CHAT_LINKS``).
    """

    CHAT_ID_RE = _DEFAULT_CHAT_ID_RE

    def _chat_spec(self, attr_name: str, key: str) -> SelectorSpec:
        selectors = getattr(self, "selectors", {})
        if key in selectors:
            return _as_spec(key, selectors[key])
        if hasattr(self, attr_name):
            return _as_spec(key, getattr(self, attr_name))
        raise SelectorNotFound(f"missing chat selector {key!r}")

    def _opt_chat_spec(self, attr_name: str, key: str) -> Optional[SelectorSpec]:
        selectors = getattr(self, "selectors", {})
        if key in selectors:
            return _as_spec(key, selectors[key])
        if hasattr(self, attr_name):
            return _as_spec(key, getattr(self, attr_name))
        return None

    def chat_url(self, chat_id: str) -> str:
        return f"{self.origin.rstrip('/')}/app/{chat_id}"

    def current_chat_id(self) -> Optional[str]:
        path = self.conn.evaluate("location.pathname") or ""
        m = self.CHAT_ID_RE.search(path)
        return m.group(1) if m else None

    def list_chats(self, limit: int = 50) -> list[dict[str, str]]:
        self.ensure_on_site()
        spec = self._chat_spec("CHAT_LINKS", "chat_links")
        js_map = (
            "a => ({id: ((a.getAttribute('href')||'').match(/\\/(?:app|c|chat)\\/([^/?#]+)/)||[])[1]||'', "
            "title: (a.innerText||a.getAttribute('aria-label')||'').trim().slice(0, 120)})"
        )
        items = self.locator.query_all(spec, js_map, limit=limit) or []
        return [c for c in items if isinstance(c, dict) and c.get("id")]

    def new_chat(self) -> dict[str, Any]:
        url = getattr(self, "NEW_CHAT_URL", None) or self.home_url
        self.browser.goto(url)
        self.check_gate()
        prompt_spec = self._chat_spec("PROMPT_BOX", "prompt_box")
        self.wait.until(
            lambda: self.locator.exists(prompt_spec),
            timeout=20.0,
            what="prompt box",
            check_gate=self.check_gate,
        )
        return {"chat_id": self.current_chat_id(), "url": url}

    def open_chat(self, chat_id: str) -> dict[str, Any]:
        url = self.chat_url(chat_id)
        self.browser.goto(url)
        self.check_gate()
        prompt_spec = self._chat_spec("PROMPT_BOX", "prompt_box")
        self.wait.until(
            lambda: self.locator.exists(prompt_spec),
            timeout=20.0,
            what="chat to load",
            check_gate=self.check_gate,
        )
        return {"chat_id": chat_id, "url": url}

    def read_chat(self, last: Optional[int] = None) -> list[dict[str, str]]:
        user_spec = self._chat_spec("USER_TURN", "user_turn")
        model_spec = self._chat_spec("MODEL_TURN", "model_turn")
        model_text_spec = self._opt_chat_spec("MODEL_TEXT", "model_text")
        user_sel = ", ".join(user_spec.candidates)
        combined = SelectorSpec(
            "chat_turns",
            list(user_spec.candidates) + list(model_spec.candidates),
            pierce_shadow=user_spec.pierce_shadow or model_spec.pierce_shadow,
        )
        # Query combined turns in DOM order
        model_text_sel = ", ".join(model_text_spec.candidates) if model_text_spec else ""
        # query_all matches each candidate individually; combine into one CSS selector
        # so document.querySelectorAll preserves true interleaved DOM order.
        joined = SelectorSpec(
            "chat_turns",
            [", ".join(combined.candidates)],
            pierce_shadow=combined.pierce_shadow,
        )
        js_map = (
            f"el => ({_READ_TURN_JS})(el, {json.dumps(user_sel)}, {json.dumps(model_text_sel)})"
        )
        turns = self.locator.query_all(joined, js_map, limit=500) or []
        return turns[-last:] if last else turns

    def wait_response(
        self,
        turns_before: int,
        timeout: float = 120.0,
        stable_s: float = 1.5,
        on_delta: Optional[Callable[[str], None]] = None,
    ) -> str:
        stop_spec = self._chat_spec("STOP_BUTTON", "stop_button")
        latest = [""]

        def _get_text() -> str:
            turns = self.read_chat()
            if len(turns) > turns_before and turns[-1].get("role") == "model":
                latest[0] = turns[-1].get("text", "")
                return latest[0]
            return ""

        res = self.wait.dom_stable(
            _get_text,
            stable_s=stable_s,
            timeout=timeout,
            is_busy=lambda: self.locator.exists(stop_spec),
            on_delta=on_delta,
            check_gate=self.check_gate,
        )
        return res if isinstance(res, str) and res else latest[0]

    def send(
        self,
        prompt: str,
        files: Optional[list[str]] = None,
        wait: bool = True,
        timeout: float = 120.0,
        new_chat: bool = False,
        model: Optional[str] = None,
        on_delta: Optional[Callable[[str], None]] = None,
        thread_key: Optional[str] = None,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        site_name = getattr(self, "name", "gemini")
        profile = getattr(getattr(self, "browser", None), "profile", "default") or "default"
        store = None
        prev_turns = 0
        if thread_key and not new_chat:
            try:
                from box.core.thread_store import ThreadStore
                store = ThreadStore()
                rec = store.get(thread_key, site=site_name, profile=str(profile))
                if rec and rec.get("chat_id") and rec["chat_id"] != self.current_chat_id():
                    self.open_chat(rec["chat_id"])
                prev_turns = int(rec.get("turn_count", 0)) if rec else 0
            except Exception:
                store = None
        if new_chat:
            self.new_chat()
        else:
            self.ensure_on_site()
        if on_delta is None:
            try:
                from compute.island_telemetry import IslandEvent, IslandPublisher
                _pub = IslandPublisher()
                _seen = [0]

                def on_delta(val: object, _prev: object = None) -> None:  # noqa: F811
                    _seen[0] = len(str(val or ""))
                    try:
                        _pub.publish(IslandEvent(job_id="box", ai_type="tool",
                                                 phase="processing", model=site_name,
                                                 detail=f"streaming · {_seen[0]} chars"),
                                     force=True)
                    except Exception:
                        pass
            except Exception:
                pass

        selected_model: Optional[str] = None
        if model:
            sel_fn = getattr(self, "select_model", None)
            if not callable(sel_fn):
                raise Unsupported(f"{getattr(self, 'name', 'site')} does not support model selection")
            sel_res = sel_fn(model)
            selected_model = sel_res.get("selected") if isinstance(sel_res, dict) else str(model)

        prompt_spec = self._chat_spec("PROMPT_BOX", "prompt_box")
        send_spec = self._chat_spec("SEND_BUTTON", "send_button")
        self.wait.until(
            lambda: self.locator.exists(prompt_spec),
            timeout=20.0,
            what="prompt box",
            check_gate=self.check_gate,
        )
        before = len(self.read_chat())

        if files:
            attach_fn = getattr(self, "attach", None)
            if not callable(attach_fn):
                raise Unsupported(f"{getattr(self, 'name', 'site')} does not support file attachments")
            attach_fn(files)

        if hasattr(self, "insert_prompt"):
            self.insert_prompt(prompt, spec=prompt_spec, clear=True)
        else:
            self.input.fill(prompt_spec, prompt, flavor="auto")

        if hasattr(self, "click_send"):
            self.click_send(spec=send_spec)
        else:
            self.locator.click(send_spec)

        result: dict[str, Any] = {
            "chat_id": None,
            "prompt": prompt,
            "files": list(files or []),
        }
        if selected_model is not None:
            result["model"] = selected_model
        if wait:
            remaining = max(1.0, timeout - (time.monotonic() - t0))
            result["response"] = self.wait_response(
                before,
                timeout=remaining,
                on_delta=on_delta,
            )
        result["chat_id"] = self.current_chat_id()
        result["elapsed_s"] = round(time.monotonic() - t0, 2)
        if thread_key and result["chat_id"]:
            result["thread_key"] = thread_key
            if store is None:
                try:
                    from box.core.thread_store import ThreadStore
                    store = ThreadStore()
                except Exception:
                    store = None
            if store is not None:
                try:
                    store.bind(thread_key, site=site_name, profile=str(profile),
                               chat_id=result["chat_id"], turn_count=prev_turns + 2)
                except Exception:
                    pass
        return result
