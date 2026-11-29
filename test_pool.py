"""Unit tests for colab multi-account pooling & failover — no live calls."""
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.colab as C
from colab import pool as P


def _fake_mod(balances, sessions=None):
    sessions = sessions or {}
    mod = SimpleNamespace()
    mod._all_known_accounts = lambda: list(balances)
    mod.get_account_cu_balance = lambda a: balances.get(
        a if a != "default" else a, balances.get(a))
    mod._load_sessions = lambda a: sessions.get(a or "default", [])
    mod.CU_PER_HR = C.CU_PER_HR
    return mod


def test_rank_sorts_by_cu_and_marks_floor():
    mod = _fake_mod({"rich": 120.0, "poor": 5.0, "unknown": None})
    rows = P.rank_accounts(mod, min_cu=20.0)
    assert [r["account"] for r in rows] == ["rich", "poor", "unknown"]
    assert rows[0]["eligible"] is True
    assert rows[1]["eligible"] is False  # below floor
    assert rows[2]["eligible"] is True  # unknown balance stays eligible


def test_pick_skips_excluded_and_dry_pool():
    mod = _fake_mod({"a": 100.0, "b": 50.0})
    assert P.pick_account(mod, exclude={"a"}) == "b"
    assert P.pick_account(mod, min_cu=200.0) is None


def test_route_parallel_splits_coder_creative():
    mod = _fake_mod({"coder-acct": 150.0, "media-acct": 80.0})
    route = P.route_parallel(mod)
    assert route == {"coder": "coder-acct", "creative": "media-acct",
                     "shared": False}


def test_route_parallel_single_account_shares():
    mod = _fake_mod({"only": 90.0})
    route = P.route_parallel(mod)
    assert route["coder"] == "only" and route["creative"] == "only"
    assert route["shared"] is True


def test_failover_runs_next_on_503():
    mod = _fake_mod({"a": 100.0, "b": 60.0})
    calls = []

    def build(acct):
        calls.append(acct)
        if acct == "a":
            raise SystemExit("error: 503 Service Unavailable, try later")
        return 0

    acct, _ = P.run_with_failover(mod, build, ["a", "b"])
    assert acct == "b" and calls == ["a", "b"]


def test_failover_reraises_non_retryable():
    mod = _fake_mod({"a": 100.0})
    with pytest.raises(SystemExit, match="auth"):
        P.run_with_failover(mod, lambda a: (_ for _ in ()).throw(
            SystemExit("error: auth failed")), ["a"])


def test_failover_pool_exhausted():
    mod = _fake_mod({})
    with pytest.raises(SystemExit, match="pool exhausted"):
        P.run_with_failover(mod, lambda a: 0, [])


def test_is_failover_error_shapes():
    assert P.is_failover_error("503 Service Unavailable")
    assert P.is_failover_error("quota exceeded for this account")
    assert P.is_failover_error("Precondition check failed")
    assert not P.is_failover_error("authentication failed")
    assert not P.is_failover_error("")


def test_pool_cmd_json(monkeypatch):
    mod = _fake_mod({"a": 100.0, "b": 60.0})
    monkeypatch.setattr(C.sys, "modules", {**sys.modules, "__main__": mod})
    import json
    with mock.patch.object(C.sys, "modules", {**dict(sys.modules), "colab.colab": C}):
        pass
    # call cmd_pool with colab module patched via sys.modules[__name__] trick:
    # instead patch rank/route by monkeypatching C's namespace lookups
    with mock.patch("colab.pool.rank_accounts",
                    return_value=[{"account": "a", "cu_balance": 100.0,
                                   "active_sessions": 0, "burn_cu_hr": 0.0,
                                   "eligible": True}]):
        with mock.patch("colab.pool.route_parallel",
                        return_value={"coder": "a", "creative": "a",
                                      "shared": True}):
            buf = io.StringIO()
            with redirect_stdout(buf):
                C.cmd_pool(SimpleNamespace(min_cu=20.0, json=True))
            data = json.loads(buf.getvalue())
            assert data["route"]["coder"] == "a"


def test_parser_has_pool_flags():
    p = C.build_parser()
    for cmd in ("coder", "creative"):
        ns = p.parse_args([cmd])
        assert hasattr(ns, "pool") and hasattr(ns, "min_cu")
    ns = p.parse_args(["pool", "--min-cu", "5"])
    assert ns.min_cu == 5.0
    assert ns.colab_cmd == "pool"
