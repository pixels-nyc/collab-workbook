"""0-CU hermetic tests for box.sites.openrouter (budget API, cap guard, masking)."""
from __future__ import annotations

import io
import json

import pytest

from box.sites.openrouter.driver import OpenRouterDriver, fetch_key_budget_via_api
from box.sites.registry import SiteRegistry


def test_registry_discovers_openrouter_driver():
    reg = SiteRegistry()
    assert "openrouter" in reg.available()
    m = reg.get_manifest("openrouter")
    assert m.home_url == "https://openrouter.ai/settings/keys"
    assert "OpenRouterDriver" in m.driver


def test_fetch_key_budget_reads_usage_and_never_echoes_secret(tmp_path):
    secret = "sk-or-v1-secret-must-not-echo"
    (tmp_path / "keys.json").write_text(json.dumps({"providers": {"openrouter": {"key": secret, "limit_usd": 1.0}}}))

    class _Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False

    class _Opener:
        def open(self, req, timeout=10.0):
            assert req.headers["Authorization"] == f"Bearer {secret}"
            return _Resp(json.dumps({"data": {"label": "pixos-1usd", "usage": 0.12, "limit": 1.0, "limit_remaining": 0.88}}).encode())

    res = fetch_key_budget_via_api(pix_dir=tmp_path, opener=_Opener())
    assert res["ok"] is True and res["limit_remaining_usd"] == 0.88
    assert secret not in json.dumps(res)


def test_prepare_capped_key_rejects_over_ceiling():
    drv = object.__new__(OpenRouterDriver)
    with pytest.raises(ValueError, match="limit_usd"):
        drv.prepare_capped_key("too-big", limit_usd=10.0)
