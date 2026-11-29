"""Fail-closed GateGuard (login/CAPTCHA/2FA) and secret redaction helpers."""
from __future__ import annotations

import re
from typing import Iterable, Optional

from .errors import AuthRequired

GATE_URL_HINTS = ("accounts.google.com", "/signin", "/sorry/", "recaptcha", "challenge")
GATE_TEXT_HINTS = (
    "verify it's you",
    "verify you are human",
    "unusual traffic",
    "i'm not a robot",
    "sign in to continue",
    "confirm you're not a robot",
)

_SECRET_KEY = re.compile(r"(token|secret|session|sid|auth|bearer|password|apikey|api_key|cookie)", re.I)


def detect_gate(
    url: str,
    text: str = "",
    url_hints: Iterable[str] = GATE_URL_HINTS,
    text_hints: Iterable[str] = GATE_TEXT_HINTS,
) -> Optional[str]:
    u, t = (url or "").lower(), (text or "").lower()
    for h in url_hints:
        if h.lower() in u:
            return f"url:{h}"
    for h in text_hints:
        if h.lower() in t:
            return f"text:{h}"
    return None


class GateGuard:
    """Halt automation immediately on login walls, CAPTCHAs, or 2FA gates."""

    def __init__(
        self,
        url_hints: Iterable[str] = GATE_URL_HINTS,
        text_hints: Iterable[str] = GATE_TEXT_HINTS,
    ):
        self.url_hints = tuple(url_hints)
        self.text_hints = tuple(text_hints)

    def check(self, url: str, text: str = "", profile: str = "", site: str = "") -> None:
        hit = detect_gate(url, text, self.url_hints, self.text_hints)
        if hit:
            raise AuthRequired(
                f"human authentication required ({hit}); complete sign-in in visible browser",
                reason=hit,
                url=url,
                profile=profile,
                site=site,
            )


def mask(value: str, keep: int = 4) -> str:
    if not value:
        return ""
    return value[:keep] + "…" + f"({len(value)} chars)" if len(value) > keep * 2 else "…"


def redact_cookie(c: dict) -> dict:
    out = dict(c)
    out["value"] = mask(c.get("value", ""))
    return out


def looks_secret(key: str) -> bool:
    return bool(_SECRET_KEY.search(key or ""))


def redact_headers(h: dict) -> dict:
    return {k: (mask(str(v)) if looks_secret(k) else v) for k, v in (h or {}).items()}
