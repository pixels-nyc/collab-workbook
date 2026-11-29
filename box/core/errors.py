"""Typed errors. Each carries a stable ``code`` and ``exit_code``."""
from __future__ import annotations

from typing import Optional


class BoxError(Exception):
    code = "box_error"
    exit_code = 1

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.details = details

    def to_dict(self) -> dict:
        return {"ok": False, "error": {"code": self.code, "message": str(self), **self.details}}


class CdpError(BoxError):
    code = "cdp_error"
    exit_code = 2


class SessionNotFound(BoxError):
    code = "session_not_found"
    exit_code = 3


class AuthRequired(BoxError):
    """Login wall / human-verification gate. NEVER bypassed: surface to a human."""
    code = "auth_required"
    exit_code = 4


class SelectorNotFound(BoxError):
    code = "selector_not_found"
    exit_code = 5


class Timeout(BoxError):
    code = "timeout"
    exit_code = 6


class Unsupported(BoxError):
    code = "unsupported"
    exit_code = 7


class UploadError(BoxError):
    code = "upload_error"
    exit_code = 8


class LeaseBusy(BoxError):
    code = "lease_busy"
    exit_code = 9


class RateLimited(BoxError):
    code = "rate_limited"
    exit_code = 10

    def __init__(
        self,
        message: str = "rate limited",
        retry_after: Optional[float] = None,
        limit: Optional[int] = None,
        remaining: Optional[int] = None,
        reset_at: Optional[float] = None,
        source: Optional[str] = None,
        **details,
    ):
        for k, v in (
            ("retry_after", retry_after),
            ("limit", limit),
            ("remaining", remaining),
            ("reset_at", reset_at),
            ("source", source),
        ):
            if v is not None:
                details.setdefault(k, v)
        super().__init__(message, **details)
        self.retry_after = retry_after
        self.limit = limit
        self.remaining = remaining
        self.reset_at = reset_at
        self.source = source


class QuotaExceeded(BoxError):
    code = "quota_exceeded"
    exit_code = 11


class SoftBlock(BoxError):
    code = "soft_block"
    exit_code = 12


class SchemaDrift(BoxError):
    code = "schema_drift"
    exit_code = 13


class UpstreamError(BoxError):
    code = "upstream_error"
    exit_code = 14
