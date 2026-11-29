"""Universal capabilities re-exports."""
from __future__ import annotations

from .browser import BrowserCaps
from .clipboard import ClipboardCaps
from .input import InputCaps
from .inspect import InspectCaps
from .locator import LocatorCaps, SelectorSpec
from .network import NetworkCaps
from .storage import StorageCaps
from .upload import UploadCaps
from .wait import WaitCaps

__all__ = [
    "BrowserCaps",
    "ClipboardCaps",
    "InputCaps",
    "InspectCaps",
    "LocatorCaps",
    "NetworkCaps",
    "SelectorSpec",
    "StorageCaps",
    "UploadCaps",
    "WaitCaps",
]
