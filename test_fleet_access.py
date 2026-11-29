"""Integration simulation: fleet node vs mocked Tailscale endpoint."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from colab import tailscale_share as TS


def _fleet_request(endpoint, token=None, headers_extra=None):
    headers = dict(headers_extra or {})
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    status, _ = TS.check_request(headers, endpoint)
    return status


def test_fleet_access_allow_deny():
    TS._SESSION_TOKENS.clear()
    endpoint = "http://coder.ts.net:8000"
    valid = TS.register_session_token(endpoint)

    assert _fleet_request(endpoint, valid) == 200
    assert _fleet_request(endpoint, "forged-token") == 401
    assert _fleet_request(endpoint, None) == 401
    assert _fleet_request(endpoint, None,
                           {"Authorization": "Bearer"}) == 401
    assert _fleet_request("http://other.ts.net:8000", valid) == 401
    TS._SESSION_TOKENS.clear()
