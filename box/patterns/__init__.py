"""Reusable web architecture pattern mixins."""
from __future__ import annotations

from .api_tap import ApiTapPattern
from .chat import ChatInterfacePattern
from .extract import ExtractField, ExtractPattern, ExtractSpec
from .form import FormWorkflowPattern
from .rich_editor import RichEditorPattern
from .virtualized import VirtualizedListPattern

__all__ = [
    "ApiTapPattern",
    "ChatInterfacePattern",
    "ExtractField",
    "ExtractPattern",
    "ExtractSpec",
    "FormWorkflowPattern",
    "RichEditorPattern",
    "VirtualizedListPattern",
]
