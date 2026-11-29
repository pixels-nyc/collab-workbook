"""FormWorkflowPattern: declarative multi-field fill, upload, and submit."""
from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, Optional

from ..capabilities.locator import SelectorSpec


class FormWorkflowPattern:
    """Mixin expecting ``self.locator``, ``self.input``, ``self.upload``, ``self.wait``."""

    def _resolve_field_spec(self, key_or_spec: Any, default_name: str = "field") -> SelectorSpec:
        if isinstance(key_or_spec, SelectorSpec):
            return key_or_spec
        selectors = getattr(self, "selectors", {})
        if isinstance(key_or_spec, str) and key_or_spec in selectors:
            return selectors[key_or_spec]
        return SelectorSpec(default_name, [str(key_or_spec)])

    def fill_fields(
        self,
        fields: Mapping[Any, str] | Iterable[tuple[Any, str]],
        flavor: str = "auto",
    ) -> dict[str, Any]:
        pairs = fields.items() if isinstance(fields, Mapping) else fields
        count = 0
        for key_or_spec, value in pairs:
            spec = self._resolve_field_spec(key_or_spec, "field")
            self.input.fill(spec, str(value), flavor=flavor)
            count += 1
        return {"filled": count}

    def upload_fields(
        self,
        uploads: Mapping[Any, list[str]] | Iterable[tuple[Any, list[str]]],
    ) -> dict[str, Any]:
        pairs = uploads.items() if isinstance(uploads, Mapping) else uploads
        count = 0
        for key_or_spec, paths in pairs:
            spec = self._resolve_field_spec(key_or_spec, "upload")
            self.upload.set_files(spec, list(paths))
            count += 1
        return {"uploaded": count}

    def submit(
        self,
        submit_spec: Any,
        wait_fn: Optional[Callable[[], bool]] = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        spec = self._resolve_field_spec(submit_spec, "submit")
        self.locator.click(spec)
        if wait_fn is not None and hasattr(self, "wait"):
            self.wait.until(
                wait_fn,
                timeout=timeout,
                what="form submit",
                check_gate=getattr(self, "check_gate", None),
            )
        elif hasattr(self, "check_gate"):
            self.check_gate()
        return {"submitted": True}
