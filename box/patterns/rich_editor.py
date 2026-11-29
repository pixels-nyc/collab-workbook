"""RichEditorPattern: focus, clear, insert prompt, and submit for rich web editors
(Quill, ProseMirror, Slate, contenteditable, React-controlled textareas)."""
from __future__ import annotations

from typing import Any, Optional

from ..capabilities.locator import SelectorSpec
from ..core.errors import SelectorNotFound


def _as_spec(name: str, spec_or_sel: Any) -> SelectorSpec:
    if isinstance(spec_or_sel, SelectorSpec):
        return spec_or_sel
    return SelectorSpec(name, [str(spec_or_sel)])


class RichEditorPattern:
    """Mixin expecting ``self.locator``, ``self.input``, and optionally ``self.wait``."""

    def _editor_spec(self, spec: Any = None) -> SelectorSpec:
        if spec is not None:
            return _as_spec("prompt_box", spec)
        selectors = getattr(self, "selectors", {})
        if "prompt_box" in selectors:
            return selectors["prompt_box"]
        if hasattr(self, "PROMPT_BOX"):
            return _as_spec("prompt_box", self.PROMPT_BOX)
        raise SelectorNotFound("no prompt_box selector configured")

    def _send_spec(self, spec: Any = None) -> SelectorSpec:
        if spec is not None:
            return _as_spec("send_button", spec)
        selectors = getattr(self, "selectors", {})
        if "send_button" in selectors:
            return selectors["send_button"]
        if hasattr(self, "SEND_BUTTON"):
            return _as_spec("send_button", self.SEND_BUTTON)
        raise SelectorNotFound("no send_button selector configured")

    def focus_editor(self, spec: Any = None) -> None:
        target = self._editor_spec(spec)
        if not self.locator.exists(target):
            raise SelectorNotFound("prompt box not found", selector=target.candidates)
        self.locator.click(target)

    def clear_editor(self, spec: Any = None) -> None:
        target = self._editor_spec(spec)
        self.focus_editor(target)
        self.input.fill(target, "", flavor="auto")

    def insert_prompt(self, prompt: str, spec: Any = None, clear: bool = True) -> None:
        target = self._editor_spec(spec)
        if not self.locator.exists(target):
            raise SelectorNotFound("prompt box not found", selector=target.candidates)
        if clear:
            self.input.fill(target, prompt, flavor="auto")
        else:
            self.locator.click(target)
            self.input.insert_text(prompt)

    def click_send(self, spec: Any = None, timeout: float = 10.0) -> None:
        target = self._send_spec(spec)
        if hasattr(self, "wait"):
            self.wait.until(
                lambda: self.locator.exists(target),
                timeout=timeout,
                what="send button",
            )
        self.locator.click(target)

    def submit_editor(
        self,
        prompt: str,
        prompt_spec: Any = None,
        send_spec: Any = None,
        clear: bool = True,
    ) -> None:
        self.insert_prompt(prompt, spec=prompt_spec, clear=clear)
        self.click_send(spec=send_spec)
