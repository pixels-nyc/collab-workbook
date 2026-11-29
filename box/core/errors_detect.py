"""Error classification for HTTP responses, GraphQL/REST payloads, and DOM banners."""
from __future__ import annotations

import datetime
import email.utils
import json
import re
import time
from typing import Any, Optional

from .errors import (
    AuthRequired,
    BoxError,
    QuotaExceeded,
    RateLimited,
    SoftBlock,
    UpstreamError,
)

_HTML_SNIFF = re.compile(r"^\s*(?:<!doctype\s+html|<html\b|<!--)", re.I)
_CHALLENGE_TEXT = re.compile(
    r"(attention required|access denied|request blocked|cloudflare|cf-ray|"
    r"checking your browser|enable javascript and cookies)",
    re.I,
)

_DOM_RATE_LIMIT = (
    "too many requests",
    "rate limit exceeded",
    "rate-limit exceeded",
    "you are being rate limited",
    "429 too many requests",
    "please wait before making another request",
    "try again in a few minutes",
    "slow down",
)
_DOM_QUOTA = (
    "quota exceeded",
    "usage limit reached",
    "daily limit reached",
    "monthly limit reached",
    "you've reached your limit",
    "you have reached your limit",
    "out of credits",
    "credit limit reached",
    "plan limit reached",
)
_DOM_SOFT_BLOCK = (
    "access denied",
    "request blocked",
    "temporarily blocked",
    "your ip has been blocked",
)
_DOM_UPSTREAM = (
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "service temporarily unavailable",
    "temporarily overloaded",
)

_RATE_CODES = frozenset({"rate_limit_exceeded", "rate_limited", "too_many_requests", "throttled"})
_QUOTA_CODES = frozenset({"resource_exhausted", "quota_exceeded", "insufficient_quota", "usage_limit_reached"})
_AUTH_CODES = frozenset({"unauthenticated", "unauthorized", "invalid_token", "auth_required"})
_SOFT_BLOCK_CODES = frozenset({"soft_block", "blocked", "access_denied", "challenge_required"})
_UPSTREAM_CODES = frozenset(
    {"internal_error", "internal_server_error", "upstream_error", "bad_gateway", "service_unavailable", "unavailable"}
)


def _norm_headers(headers: Optional[dict]) -> dict[str, str]:
    if not headers:
        return {}
    return {str(k).lower(): str(v) for k, v in headers.items() if v is not None}


def _to_int(val: Optional[str]) -> Optional[int]:
    if val is None:
        return None
    try:
        return int(float(val.strip()))
    except (ValueError, TypeError):
        return None


def _to_float(val: Optional[str]) -> Optional[float]:
    if val is None:
        return None
    try:
        return float(val.strip())
    except (ValueError, TypeError):
        return None


def _parse_reset_timestamp(val: str) -> Optional[float]:
    num = _to_float(val)
    if num is None:
        return None
    if num > 1e12:  # epoch milliseconds
        num /= 1000.0
    if num > 1_000_000_000:  # epoch seconds
        return max(0.0, num - time.time())
    return max(0.0, num)


class ErrorClassifier:
    """Classify HTTP responses, JSON payloads, and DOM text into typed BoxError subclasses."""

    @staticmethod
    def parse_retry_after(headers: dict) -> Optional[float]:
        h = _norm_headers(headers)
        ra = h.get("retry-after")
        if ra is not None:
            num = _to_float(ra)
            if num is not None:
                return max(0.0, num)
            try:
                dt = email.utils.parsedate_to_datetime(ra.strip())
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=datetime.timezone.utc)
                    delta = (dt - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
                    return max(0.0, delta)
            except (ValueError, TypeError, OverflowError):
                pass

        for key in ("ratelimit-reset", "x-ratelimit-reset"):
            val = h.get(key)
            if val is not None:
                parsed = _parse_reset_timestamp(val)
                if parsed is not None:
                    return parsed
        return None

    @classmethod
    def classify_http(
        cls,
        status: int,
        headers: dict,
        body: Any = None,
        expect_json: bool = False,
    ) -> Optional[BoxError]:
        h = _norm_headers(headers)
        retry_after = cls.parse_retry_after(h)
        limit = _to_int(h.get("x-ratelimit-limit") or h.get("ratelimit-limit"))
        remaining = _to_int(h.get("x-ratelimit-remaining") or h.get("ratelimit-remaining"))
        reset_raw = h.get("x-ratelimit-reset") or h.get("ratelimit-reset")
        reset_at = _to_float(reset_raw) if reset_raw is not None else None

        if status == 429:
            return RateLimited(
                "HTTP 429 rate limited",
                retry_after=retry_after,
                limit=limit,
                remaining=remaining,
                reset_at=reset_at,
                source="http",
                status=status,
            )

        if 500 <= status <= 599:
            return UpstreamError(
                f"HTTP {status} upstream error",
                status=status,
                retry_after=retry_after,
            )

        if status in (401, 403):
            body_text = body if isinstance(body, str) else ""
            has_cf_challenge = h.get("cf-mitigated", "").lower() == "challenge"
            has_waf = any(k in h for k in ("x-amz-waf-action", "x-datadome", "x-sucuri-id"))
            if has_cf_challenge or has_waf or (status == 403 and _CHALLENGE_TEXT.search(body_text)):
                return SoftBlock(f"HTTP {status} challenge/soft block", status=status)
            if status == 401 or "www-authenticate" in h:
                return AuthRequired(f"HTTP {status} authentication required", status=status)
            return SoftBlock(f"HTTP {status} forbidden", status=status)

        if 200 <= status < 300 and expect_json:
            ct = h.get("content-type", "").lower()
            if "text/html" in ct:
                return SoftBlock("expected JSON but received HTML", status=status, content_type=ct)
            if isinstance(body, str) and _HTML_SNIFF.search(body):
                return SoftBlock("expected JSON but received HTML body", status=status)

        return None

    @classmethod
    def classify_payload(cls, body: Any) -> Optional[BoxError]:
        data = body
        if isinstance(data, (bytes, bytearray)):
            try:
                data = data.decode("utf-8", errors="replace")
            except Exception:
                return None
        if isinstance(data, str):
            stripped = data.lstrip()
            if not stripped.startswith(("{", "[")):
                return None
            try:
                data = json.loads(stripped)
            except ValueError:
                return None

        if not isinstance(data, dict):
            return None

        # GraphQL errors[]
        gql_errors = data.get("errors")
        if isinstance(gql_errors, list):
            for item in gql_errors:
                if not isinstance(item, dict):
                    continue
                ext = item.get("extensions") if isinstance(item.get("extensions"), dict) else {}
                raw_code = str(ext.get("code") or item.get("code") or "").strip().lower()
                msg = str(item.get("message") or raw_code or "GraphQL error")
                if raw_code in _RATE_CODES:
                    ra = ext.get("retryAfter") if ext.get("retryAfter") is not None else ext.get("retry_after")
                    return RateLimited(
                        msg,
                        retry_after=_to_float(str(ra)) if ra is not None else None,
                        source="graphql",
                        error_code=raw_code,
                    )
                if raw_code in _QUOTA_CODES:
                    return QuotaExceeded(msg, source="graphql", error_code=raw_code)
                if raw_code in _AUTH_CODES:
                    return AuthRequired(msg, source="graphql", error_code=raw_code)
                if raw_code in _SOFT_BLOCK_CODES:
                    return SoftBlock(msg, source="graphql", error_code=raw_code)
                if raw_code in _UPSTREAM_CODES:
                    return UpstreamError(msg, source="graphql", error_code=raw_code)

        # REST error envelopes
        err_obj = data.get("error")
        candidates: list[str] = []
        msg = ""
        retry_after: Optional[float] = None

        if isinstance(err_obj, dict):
            for k in ("code", "status", "type", "reason"):
                if err_obj.get(k) is not None:
                    candidates.append(str(err_obj[k]))
            msg = str(err_obj.get("message") or data.get("message") or "")
            ra = err_obj.get("retry_after") if err_obj.get("retry_after") is not None else err_obj.get("retryAfter")
            if ra is not None:
                retry_after = _to_float(str(ra))
        elif isinstance(err_obj, str):
            candidates.append(err_obj)

        for k in ("code", "status", "error_code", "type"):
            if data.get(k) is not None:
                candidates.append(str(data[k]))
        if not msg:
            msg = str(data.get("message") or "")
        if retry_after is None:
            ra = data.get("retry_after") if data.get("retry_after") is not None else data.get("retryAfter")
            if ra is not None:
                retry_after = _to_float(str(ra))

        for raw in candidates:
            norm = raw.strip().lower()
            if norm in _RATE_CODES:
                return RateLimited(msg or norm, retry_after=retry_after, source="payload", error_code=norm)
            if norm in _QUOTA_CODES:
                return QuotaExceeded(msg or norm, source="payload", error_code=norm)
            if norm in _AUTH_CODES:
                return AuthRequired(msg or norm, source="payload", error_code=norm)
            if norm in _SOFT_BLOCK_CODES:
                return SoftBlock(msg or norm, source="payload", error_code=norm)
            if norm in _UPSTREAM_CODES:
                return UpstreamError(msg or norm, source="payload", error_code=norm)

        return None

    @staticmethod
    def classify_dom(text: str, url: str = "") -> Optional[BoxError]:
        t = (text or "").lower()
        if not t:
            return None
        for hint in _DOM_RATE_LIMIT:
            if hint in t:
                return RateLimited(f"DOM rate limit banner ({hint})", source="dom", reason=hint, url=url)
        for hint in _DOM_QUOTA:
            if hint in t:
                return QuotaExceeded(f"DOM quota banner ({hint})", source="dom", reason=hint, url=url)
        for hint in _DOM_SOFT_BLOCK:
            if hint in t:
                return SoftBlock(f"DOM soft block banner ({hint})", source="dom", reason=hint, url=url)
        for hint in _DOM_UPSTREAM:
            if hint in t:
                return UpstreamError(f"DOM upstream error banner ({hint})", source="dom", reason=hint, url=url)
        return None
