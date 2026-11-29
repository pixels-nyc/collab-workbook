"""Unit tests for ephemeral secret injection (WO-COLAB-19 item 19)."""
import sys
import types
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
from colab import secrets as S


@pytest.fixture
def clean_env(monkeypatch):
    for n in ("HF_TOKEN", "CIVITAI_API_KEY", "CIVITAI_TOKEN"):
        monkeypatch.delenv(n, raising=False)


def test_env_wins_over_keyring(monkeypatch, clean_env):
    monkeypatch.setenv("HF_TOKEN", "env-val")
    fake_kr = types.SimpleNamespace(get_password=lambda s, n: "kr-val")
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    assert S.resolve_secret("HF_TOKEN") == "env-val"


def test_keyring_before_bw(monkeypatch, clean_env):
    fake_kr = types.SimpleNamespace(get_password=lambda s, n: "kr-val")
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    run = mock.Mock(return_value=mock.Mock(returncode=0, stdout="bw-val\n"))
    monkeypatch.setattr(S.subprocess, "run", run)
    assert S.resolve_secret("HF_TOKEN") == "kr-val"
    run.assert_not_called()


def test_bw_fallback(monkeypatch, clean_env):
    fake_kr = types.SimpleNamespace(
        get_password=lambda s, n: (_ for _ in ()).throw(Exception("no keyring")))
    monkeypatch.setitem(sys.modules, "keyring", fake_kr)
    run = mock.Mock(return_value=mock.Mock(returncode=0, stdout="  bw-val \n"))
    monkeypatch.setattr(S.subprocess, "run", run)
    assert S.resolve_secret("CIVITAI_API_KEY") == "bw-val"


def test_fail_open_when_all_missing(monkeypatch, clean_env):
    monkeypatch.setitem(sys.modules, "keyring",
                        types.SimpleNamespace(
                            get_password=lambda s, n: (_ for _ in ()).throw(Exception("x"))))
    monkeypatch.setattr(S.subprocess, "run",
                        mock.Mock(side_effect=FileNotFoundError("no bw")))
    monkeypatch.setattr(S, "_from_keys_json", lambda names: {})
    assert S.resolve_secret("HF_TOKEN") == ""
    assert S.resolve_secret("CIVITAI_API_KEY") == ""


def test_inject_alias_sync(monkeypatch, clean_env):
    monkeypatch.setattr(S, "resolve_secret",
                        lambda c: {"HF_TOKEN": "hf1", "CIVITAI_API_KEY": "civ1"}[c])
    env = S.inject_ephemeral({})
    assert env["HF_TOKEN"] == "hf1"
    assert env["CIVITAI_API_KEY"] == "civ1"
    assert env["CIVITAI_TOKEN"] == "civ1"  # legacy alias


def test_inject_preserves_existing(monkeypatch, clean_env):
    resolve = mock.Mock(return_value="new")
    monkeypatch.setattr(S, "resolve_secret", resolve)
    env = S.inject_ephemeral({"HF_TOKEN": "keep"})
    assert env["HF_TOKEN"] == "keep"
    resolve.assert_called_once_with("CIVITAI_API_KEY")


def test_no_plaintext_in_module_source():
    src = Path(S.__file__).read_text()
    for line in src.splitlines():
        low = line.lower()
        if "print" in low or "log" in low:
            assert "token" not in low and "secret" not in low or "never" in low
    assert "print(" not in src
