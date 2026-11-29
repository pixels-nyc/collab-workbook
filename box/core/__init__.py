"""Core kernel re-exports."""
from __future__ import annotations

from .cdp import CdpConnection, browser_version, create_target, list_targets, wait_for_cdp
from .errors import (
    AuthRequired,
    BoxError,
    CdpError,
    LeaseBusy,
    SelectorNotFound,
    SessionNotFound,
    Timeout,
    Unsupported,
    UploadError,
)
from .leases import TabLease, acquire_tab
from .safety import GATE_TEXT_HINTS, GATE_URL_HINTS, GateGuard, detect_gate, looks_secret, mask, redact_cookie, redact_headers
from .session import CHROMEBOX_BIN, SESSIONS_FILE, STATE_DIR, is_alive, port_for, resolve, start, status, stop

__all__ = [
    "AuthRequired",
    "BoxError",
    "CHROMEBOX_BIN",
    "CdpConnection",
    "CdpError",
    "GATE_TEXT_HINTS",
    "GATE_URL_HINTS",
    "GateGuard",
    "LeaseBusy",
    "SESSIONS_FILE",
    "STATE_DIR",
    "SelectorNotFound",
    "SessionNotFound",
    "TabLease",
    "Timeout",
    "Unsupported",
    "UploadError",
    "acquire_tab",
    "browser_version",
    "create_target",
    "detect_gate",
    "is_alive",
    "list_targets",
    "looks_secret",
    "mask",
    "port_for",
    "redact_cookie",
    "redact_headers",
    "resolve",
    "start",
    "status",
    "stop",
    "wait_for_cdp",
]
