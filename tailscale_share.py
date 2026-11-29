"""Tailscale fleet sharing for Colab runtimes (--expose-tailscale).

Exposes a Colab session's local port on the tailnet via `tailscale serve`
and guards the exposed endpoint with a cryptographically random bearer
token. Standard Colab security headers are unchanged; this flow only adds
an Authorization check on the Tailscale interface.

Token bytes are never logged; only a short prefix is shown for operator
correlation.
"""

from __future__ import annotations

import secrets
import shutil
import subprocess

# In-memory session state: endpoint key -> token.
_SESSION_TOKENS: dict[str, str] = {}


def is_expose_requested(args) -> bool:
    """Return True when the --expose-tailscale flag is active."""
    return bool(getattr(args, "expose_tailscale", False))


def tailscale_available() -> bool:
    return shutil.which("tailscale") is not None


def expose_port(port: int, session: str | None = None) -> dict:
    """Map a local Colab port onto the tailnet via `tailscale serve`.

    Returns a dict with the endpoint URL. Raises RuntimeError when the
    tailscale binary is missing or the serve command fails.
    """
    if not tailscale_available():
        raise RuntimeError("tailscale binary not found on PATH")
    cmd = ["tailscale", "serve", "--bg", f"127.0.0.1:{port}"]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"tailscale serve failed: {proc.stderr.strip()}")
    host = (session or "colab").replace("_", "-")
    return {"endpoint": f"http://{host}.ts.net:{port}", "port": port}


def generate_bearer_token(nbytes: int = 32) -> str:
    """Generate a cryptographically random URL-safe bearer token."""
    return secrets.token_urlsafe(nbytes)


def register_session_token(endpoint: str, token: str | None = None) -> str:
    """Store a bearer token for an exposed endpoint; returns the token."""
    tok = token or generate_bearer_token()
    _SESSION_TOKENS[endpoint] = tok
    return tok


def validate_bearer(headers: dict, endpoint: str) -> bool:
    """Validate an Authorization: Bearer <token> header mapping.

    Accepts case-insensitive header names. Returns False for missing,
    malformed, or mismatched credentials (caller maps to 401).
    """
    expected = _SESSION_TOKENS.get(endpoint)
    if not expected:
        return False
    auth = None
    for key, value in headers.items():
        if key.lower() == "authorization":
            auth = value
            break
    if not auth or not auth.startswith("Bearer "):
        return False
    presented = auth[len("Bearer "):].strip()
    return secrets.compare_digest(presented, expected)


def check_request(headers: dict, endpoint: str) -> tuple[int, str]:
    """Auth middleware entry point: (status_code, message)."""
    if validate_bearer(headers, endpoint):
        return (200, "authorized")
    return (401, "Unauthorized")


def token_preview(token: str, chars: int = 6) -> str:
    """Redacted token preview safe for logs (never the full secret)."""
    return token[:chars] + "..." if token else "<none>"
