"""Unit tests for pix colab — zero live network/VM calls."""
import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.colab as C


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "CONF_FILE", str(tmp_path / "pix-colab.conf"))
    monkeypatch.setattr(C, "SSH_CONFIG", str(tmp_path / "ssh_config"))
    monkeypatch.setattr(C, "DEFAULT_SESSIONS_FILE", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(tmp_path / "pix-colab"))
    monkeypatch.setattr(C, "LEGACY_TOKEN_FILE", str(tmp_path / "token.json"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("PIX_COLAB_SCOPED", "1")
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    return tmp_path


def test_host_blocks_idempotent_per_account(isolated):
    C.write_host_block("coder")
    C.write_host_block("coder", "work")
    C.write_host_block("coder")  # idempotent
    text = C._read_conf()
    assert text.count("Host colab-coder") == 1
    assert text.count("Host colab-work-coder") == 1
    assert "--config" in text  # account proxy carries config flag
    assert text.count("User root") == 2  # ssh must auth as root, not local user
    env = C._account_env("work")
    assert f"XDG_DATA_HOME={env['XDG_DATA_HOME']} " in text, \
        "host block keyring path must match _account_env byte-for-byte"
    for line in ("ControlMaster auto", "ControlPath ~/.ssh/cm-%C",
                 "ControlPersist 10m"):
        assert line in text, f"multiplexing line missing: {line}"
    C.remove_host_block("coder")
    text = C._read_conf()
    assert "colab-coder\n" not in text
    assert "colab-work-coder" in text
    # unrelated hosts survive
    Path(C.CONF_FILE).write_text("Host myserver\n    HostName x\n" + text)
    C.write_host_block("coder", "work")
    assert "Host myserver" in C._read_conf()


def test_ssh_host_and_config_round_trip_email_and_slug(isolated, tmp_path):
    """Host alias + ProxyCommand --config must be byte-identical across
    raw email, equivalent slug, and None (the UNKNOWN-port-65535 fix)."""
    email = "primary@example.invalid"
    slug = "primary_example_invalid"
    for acct in (email, slug):
        assert C._ssh_host("coder-test", acct) == f"colab-{slug}-coder-test"
        assert C._sessions_path(acct) == C._sessions_file(acct)
        assert C._sessions_path(acct).endswith(os.path.join(slug, "sessions.json"))
    assert C._ssh_host("coder-test") == "colab-coder-test"

    # write with raw email, remove with slug: exact same block must vanish
    C.write_host_block("coder-test", email)
    text = C._read_conf()
    alias = C._ssh_host("coder-test", email)
    assert f"Host {alias}\n" in text
    assert f"--config {C._sessions_path(email)}" in text
    C.remove_host_block("coder-test", slug)
    assert alias not in C._read_conf()

    # sibling sessions on two accounts survive each other's removal
    C.write_host_block("coder-test", "primary@example.invalid")
    C.write_host_block("coder-test", "overflow@example.invalid")
    text = C._read_conf()
    assert "colab-primary_example_invalid-coder-test" in text
    assert "colab-overflow_example_invalid-coder-test" in text
    C.remove_host_block("coder-test", "overflow@example.invalid")
    text = C._read_conf()
    assert "colab-overflow_example_invalid-coder-test" not in text
    assert "colab-primary_example_invalid-coder-test" in text
    C.remove_host_block("coder-test", "primary@example.invalid")
    assert C._read_conf() == ""


def test_ensure_include_once_and_prepends(isolated):
    Path(C.SSH_CONFIG).write_text("Host foo\n    HostName x\n")
    C.ensure_include()
    C.ensure_include()
    cfg = Path(C.SSH_CONFIG).read_text()
    assert cfg.count("Include ~/.ssh/config.d/*.conf") == 1
    assert cfg.startswith("Include ~/.ssh/config.d/*.conf")
    assert "Host foo" in cfg


def test_forwarded_ports_isolated():
    out = ("123 ssh -N -L 8000:localhost:8000 colab-coder\n"
           "456 ssh -N -L bind:8188:localhost:8188 colab-creative\n")
    assert C._forwarded_ports_for("colab-coder", out) == ["8000"]
    assert C._forwarded_ports_for("colab-creative", out) == ["8188"]
    assert C._forwarded_ports_for("colab-other", out) == []


def test_load_sessions_json_and_cli_fallback(isolated, monkeypatch):
    Path(C.DEFAULT_SESSIONS_FILE).write_text(
        json.dumps({"sessions": {"coder": {"gpu": "a100"},
                                 "creative": {"accelerator": "L4"}}}))
    assert C._load_sessions() == [("coder", "A100"), ("creative", "L4")]

    Path(C.DEFAULT_SESSIONS_FILE).unlink()
    fake = mock.Mock(returncode=0, stdout="NAME\n----\ncoder A100\ncreative\n")
    monkeypatch.setattr(C, "_run", lambda *a, **k: fake)
    assert C._load_sessions() == [("coder", "A100"), ("creative", "")]


def test_status_json_empty(isolated, monkeypatch):
    monkeypatch.setattr(C, "_load_sessions", lambda account=None: [])
    buf = io.StringIO()
    with redirect_stdout(buf):
        C.cmd_status(type("A", (), {"json": True, "account": None})())
    assert json.loads(buf.getvalue()) == {"sessions": []}


def _parsed(argv):
    args = C.build_parser().parse_args(argv)
    if not hasattr(args, "account"):
        args.account = None
    return args


def test_account_flag_routing():
    args = _parsed(["-a", "work", "status", "--json"])
    assert args.colab_cmd == "status" and args.json is True
    assert args.account == "work"
    args = _parsed(["status", "--json", "-a", "work"])
    assert args.account == "work"
    args = _parsed(["up", "x", "-a", "work"])
    assert args.account == "work" and args.name == "x"
    args = _parsed(["status", "--json"])
    assert args.account is None


# --- writer-provider integration (keyring mocked in-memory) ---

def _pix_src():
    return open("cli/src/pix/pix").read()


@pytest.fixture
def pixmod(tmp_path):
    import importlib.machinery
    import importlib.util
    name = "pix_store_test"
    path = str(Path("cli/src/pix/pix").resolve())
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    # redirect the real store into tmp: REAL_HOME is read at import, so
    # patch the module-level constants directly
    mod.REAL_HOME = str(tmp_path)
    mod.PIX_DIR = str(tmp_path / ".config" / "pix")
    mod.KEYS_FILE = str(tmp_path / ".config" / "pix" / "keys.json")
    return mod


@pytest.fixture
def mem_keyring(monkeypatch):
    import sys as _sys
    fake_kr = {}
    _sys.modules["keyring"] = type("K", (), {
        "get_password": staticmethod(lambda s, u: fake_kr.get((s, u))),
        "set_password": staticmethod(lambda s, u, p: fake_kr.__setitem__((s, u), p)),
    })()
    yield fake_kr
    del _sys.modules["keyring"]


@pytest.fixture
def colab_home(isolated, tmp_path):
    # point colab dirs at tmp so active_profile/sessions stay hermetic
    C.PIX_COLAB_DIR = str(tmp_path / "pix-colab")
    C.COLAB_ACTIVE_FILE = str(tmp_path / "pix-colab" / "active_profile")
    C.DEFAULT_SESSIONS_FILE = str(tmp_path / "sessions.json")
    return tmp_path


def test_colab_in_writer_targets_and_bins():
    src = _pix_src()
    assert '"colab": "colab"' in src
    assert '"colab": {"provider": "colab"' in src
    assert "def colab_check():" in src
    assert "def activate_colab(provider, account, key):" in src
    assert "def store_colab_token(name, token):" in src


def test_resolve_account_precedence(colab_home, monkeypatch):
    C.write_active_profile("profile-acct")
    monkeypatch.setenv("COLAB_ACCOUNT", "env-acct")
    assert C._resolve_account(type("A", (), {"account": "flag-acct"})()) == "flag-acct"
    assert C._resolve_account(type("A", (), {})()) == "env-acct"
    monkeypatch.delenv("COLAB_ACCOUNT")
    assert C._resolve_account(type("A", (), {})()) == "profile-acct"


def test_activate_writes_keyring_profile_and_warns(
        pixmod, colab_home, mem_keyring, monkeypatch, capsys):
    import json as _json
    # outgoing account 'old' has a live session -> warning expected
    (colab_home / "sessions.json").write_text(
        _json.dumps({"sessions": {"old": {"gpu": "L4"}}}))
    C.write_active_profile("old")
    monkeypatch.setattr(C, "_load_sessions",
                        lambda account=None: [("gpu-job", "L4")]
                        if account == "old" else [])
    prev = pixmod.activate_colab("colab", "me", "sekret-token-abc")
    assert prev is None
    err = capsys.readouterr().err
    assert "still has active session(s): gpu-job" in err
    assert "sekret-token-abc" not in err
    assert mem_keyring[("google-colab-cli", "oauth_token")] == "sekret-token-abc"
    store = pixmod.load_store()
    assert store["active"]["colab"] == "me"
    assert C.read_active_profile() == "me"
    out = capsys.readouterr()
    assert "sekret-token-abc" not in out.out


def test_check_ok_vs_mismatch_no_token_bytes(
        pixmod, colab_home, mem_keyring, capsys):
    store = pixmod.load_store()
    store.setdefault("accounts", {})["me"] = {
        "colab": {"type": "oauth", "key": "sekret-token-abc"}}
    store.setdefault("active", {})["colab"] = "me"
    pixmod.save_store(store)
    C.write_active_profile("me")
    mem_keyring[("google-colab-cli", "oauth_token")] = "sekret-token-abc"
    status, msg = pixmod.colab_check()
    assert status == "ok"
    assert "sekret-token-abc" not in msg
    mem_keyring[("google-colab-cli", "oauth_token")] = "other-token"
    status, msg = pixmod.colab_check()
    assert status == "invalid"
    assert "sekret-token-abc" not in msg and "other-token" not in msg
    out = capsys.readouterr()
    assert "sekret-token-abc" not in out.out + out.err


def test_cmd_auth_store_import_resolves(colab_home, mem_keyring, monkeypatch):
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setattr(C, "_run", lambda *a, **k: type("R", (), {"returncode": 0})())
    mem_keyring[("google-colab-cli", "oauth_token")] = "fresh-token"
    import cli.src.colab.colab as _  # noqa - module already imported as C
    assert callable(C._pix_store)
    pix = C._pix_store()
    assert pix is not None and hasattr(pix, "store_colab_token")


def test_token_helpers_no_hang_without_keyring(colab_home, monkeypatch):
    import sys as _sys
    _sys.modules["keyring"] = None  # import raises -> helpers return cleanly
    try:
        assert C.read_keyring_token() is None
    finally:
        del _sys.modules["keyring"]

class _UI:
    def __init__(self, texts=(), picks=()):
        self._texts = list(texts)
        self._picks = list(picks)
        self.notes = []
    def text(self, prompt, hidden=False):
        return self._texts.pop(0) if self._texts else None
    def pick(self, prompt, opts, tail=""):
        return self._picks.pop(0) if self._picks else None
    def note(self, msg):
        self.notes.append(msg)


def _pix_full(tmp_path, monkeypatch):
    import importlib.machinery
    import importlib.util
    name = "pix_full_test"
    import sys as _sys
    _sys.modules.pop(name, None)
    loader = importlib.machinery.SourceFileLoader(
        name, str(Path("cli/src/pix/pix").resolve()))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    _sys.modules[name] = mod
    loader.exec_module(mod)
    mod.REAL_HOME = str(tmp_path)
    mod.PIX_DIR = str(tmp_path / ".config" / "pix")
    mod.KEYS_FILE = str(tmp_path / ".config" / "pix" / "keys.json")
    mod.MUSE_ACCOUNTS_DIR = str(tmp_path / "muse-accounts")
    mod.MUSE_ACTIVE_AUTH = str(tmp_path / "muse-auth.json")
    return mod


def test_blank_enter_auto_antigravity(tmp_path, monkeypatch):
    pix = _pix_full(tmp_path, monkeypatch)
    blob = ('{"id_token_email": "user@example.invalid", "access_token": "x"}')
    monkeypatch.setattr(pix, "find_agy_binary", lambda: "/usr/bin/agy")
    monkeypatch.setattr(pix, "tui_headful_agy_key", lambda: blob)
    monkeypatch.setattr(pix, "activate_agy", lambda p, a, k: None)
    ui = _UI(texts=[""], picks=[0])  # blank name, browser method
    assert pix.tui_add_account(ui, "antigravity") == "user@example.invalid"


def test_esc_cancels_still(tmp_path, monkeypatch):
    pix = _pix_full(tmp_path, monkeypatch)
    ui = _UI(texts=[None])  # Esc at name prompt
    assert pix.tui_add_account(ui, "antigravity") is None


def test_raw_key_still_needs_name(tmp_path, monkeypatch):
    pix = _pix_full(tmp_path, monkeypatch)
    ui = _UI(texts=["", "myrawkey"])  # blank name for raw-key provider
    assert pix.tui_add_account(ui, "openrouter") is None


def test_colab_whoami_email_parsing(monkeypatch):
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setattr(
        C, "_run",
        lambda *a, **k: type("R", (), {
            "returncode": 0,
            "stdout": "user@example.invalid\n", "stderr": ""})())
    assert C._run_colab_whoami_email() == "user@example.invalid"


def test_colab_auth_add_auto_name(colab_home, mem_keyring, monkeypatch, capsys):
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(colab_home / "pix-colab"))
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setattr(C, "_chromebox", lambda *a: False)
    monkeypatch.setattr(C.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(C, "_run_colab_staged_email", lambda s: "auto@example.invalid")
    monkeypatch.setattr(C, "read_keyring_token", lambda s=None: "tok")
    monkeypatch.setattr(C, "_promote_staging", lambda s, n: None)
    monkeypatch.setattr(C, "write_active_profile", lambda n: None)
    saved = {}
    class _Pix:
        @staticmethod
        def store_lock():
            from contextlib import nullcontext
            return nullcontext()
        @staticmethod
        def load_store():
            return {"accounts": {}}
        @staticmethod
        def store_colab_token(name, token):
            saved["args"] = (name, token)
    monkeypatch.setattr(C, "_pix_store", lambda: _Pix())
    C.cmd_auth(type("A", (), {"auth_action": "add", "name": None})())
    assert saved["args"] == ("auto@example.invalid", "tok")


def test_vram_guard_warns_and_blocks(monkeypatch, capsys):
    assert C.model_vram_need("Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8") == 40
    assert C.model_vram_need("Qwen/Qwen3-8B") == 16
    monkeypatch.setattr("builtins.input", lambda *a, **k: "n")
    try:
        C.preflight_vram("L4", "Qwen/Qwen3-Coder-30B-FP8", False)
        assert False, "should have exited"
    except SystemExit as e:
        assert "declined" in str(e)
    monkeypatch.setattr("builtins.input", lambda *a, **k: "y")
    assert C.preflight_vram("L4", "Qwen/Qwen3-Coder-30B-FP8", False) is False
    assert C.preflight_vram("A100", "Qwen/Qwen3-Coder-30B-FP8", False) is True
    assert C.preflight_vram("L4", "Qwen/Qwen3-8B", True) is True


def test_burn_gate_prompts(capsys, monkeypatch):
    import builtins
    calls = []
    monkeypatch.setattr(builtins, "input", lambda *a, **k: calls.append(1) or "y")
    C.burn_gate("A100", False)
    assert calls, "A100 should prompt"
    out = capsys.readouterr().out
    assert "5.5 CU/hr" in out
    calls.clear()
    C.burn_gate("L4", False)
    assert not calls, "L4 should not prompt"


def test_orphan_flag_in_status(monkeypatch, colab_home):
    import json as _json
    (colab_home / "sessions.json").write_text(
        _json.dumps({"sessions": {"gpu-job": {"gpu": "L4"}}}))
    monkeypatch.setattr(C, "subprocess", __import__("subprocess"))
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run",
                        lambda *a, **k: type("R", (), {"stdout": ""})())
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        C.cmd_status(type("A", (), {"json": True, "account": None})())
    import json as _j
    data = _j.loads(buf.getvalue())
    assert data["sessions"][0]["orphaned"] is True
    assert data["sessions"][0]["attached"] is False


def test_hf_env_prefix(monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert C._ssh_env_prefix() == ""
    monkeypatch.setenv("HF_TOKEN", "hf_test")
    p = C._ssh_env_prefix()
    assert p.startswith("HF_TOKEN=")


def _mock_hub(monkeypatch, payload=None, http_code=None):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    import io as _io
    import json as _j
    import urllib.error as _ue
    import urllib.request as _ur
    if http_code:
        def _boom(req, timeout=None):
            raise _ue.HTTPError("https://huggingface.co/api/models/x", http_code,
                                "err", {}, _io.BytesIO(b"{}"))
        monkeypatch.setattr(_ur, "urlopen", _boom)
    else:
        class _Ctx(_io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def _ok2(req, timeout=None):
            return _Ctx(_j.dumps(payload).encode())
        monkeypatch.setattr(_ur, "urlopen", _ok2)


def _hub_payload(**kw):
    d = {"siblings": [{"rfilename": "a.safetensors", "size": 10_000_000_000},
                      {"rfilename": "b.safetensors", "size": 3_200_000_000}],
         "tags": ["license:apache-2.0"], "pipeline_tag": "text-generation",
         "gated": False, "cardData": {}}
    d.update(kw)
    return d


def test_model_preflight_mocked(monkeypatch, capsys):
    _mock_hub(monkeypatch, _hub_payload())
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        C.cmd_model(type("A", (), {"repo": "org/model", "json": False})())
    out = buf.getvalue()
    assert "apache-2.0" in out and "commercial-safe" in out
    assert "L4" in out  # ~13.2GB * 1.25 fits L4 24GB


def test_model_gated_error(monkeypatch, capsys):
    _mock_hub(monkeypatch, http_code=403)
    monkeypatch.setattr(C, "_chromebox", lambda *a: True)
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            C.cmd_model(type("A", (), {"repo": "gated/x", "json": False})())
        assert False
    except SystemExit as e:
        assert e.code == 1
    assert "hf_main" in buf.getvalue()


def test_model_accepts_url(monkeypatch):
    _mock_hub(monkeypatch, _hub_payload(**{
        "siblings": [{"rfilename": "m.safetensors", "size": 1_000_000_000}],
        "tags": ["license:mit"]}))
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        C.cmd_model(type("A", (), {
            "repo": "https://huggingface.co/org/model/tree/main", "json": False})())
    assert "org/model" in buf.getvalue()


def test_hf_env_prefix(monkeypatch):

    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert C._ssh_env_prefix() == ""
    monkeypatch.setenv("HF_TOKEN", "hf_test")
    p = C._ssh_env_prefix()
    assert p.startswith("HF_TOKEN=")


def test_hf_bin_registered():
    src = open("cli/src/pix/pix").read()
    assert '"hf": {"provider": "huggingface"' in src
    assert "huggingface" in src


def test_normalize_hf_repo():
    assert C._normalize_hf_repo("Qwen/Qwen3-Coder-30B") == "Qwen/Qwen3-Coder-30B"
    assert C._normalize_hf_repo(
        "https://huggingface.co/Qwen/Qwen3-Coder-30B/tree/main"
    ) == "Qwen/Qwen3-Coder-30B"
    assert C._normalize_hf_repo(
        "https://huggingface.co/spaces/org/demo/") == "org/demo"
    assert C._normalize_hf_repo(
        "https://huggingface.co/datasets/org/data/") == "org/data"


def test_pull_forwards_token_without_printing(monkeypatch, capsys):
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setenv("HF_TOKEN", "hf_secret_xyz")
    seen = {}
    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    monkeypatch.setattr(C, "_run", fake_run)
    C.cmd_pull(type("A", (), {"session": "coder", "repo": "https://huggingface.co/Qwen/Q7",
                              "include": "*fp8*", "account": None})())
    body = " ".join(seen["cmd"])
    assert "Qwen/Q7" in body and "/tree/" not in body
    assert "--include" in body and "hf download" in body
    out = capsys.readouterr().out
    assert "hf_secret_xyz" not in out
    assert "/tmp/hf_cache" in out


def test_clear_colab_auth_removes_legacy_without_keyring_hang(
        colab_home, monkeypatch):
    monkeypatch.setattr(C, "LEGACY_TOKEN_FILE", str(colab_home / "token.json"))
    Path(C.LEGACY_TOKEN_FILE).write_text("old-token")
    import sys as _sys
    def _boom():
        raise AssertionError("keyring must not be touched when legacy exists")
    monkeypatch.setitem(_sys.modules, "keyring",
                        type("K", (), {"delete_password": staticmethod(
                            lambda *a: _boom())})())
    C.clear_colab_auth()
    assert not Path(C.LEGACY_TOKEN_FILE).exists()


def test_keyring_call_has_timeout(colab_home, monkeypatch):
    import sys as _sys
    import threading as _th
    import time as _t
    monkeypatch.setattr(C, "LEGACY_TOKEN_FILE",
                        str(colab_home / "missing-token.json"))
    entered = _th.Event()
    release = _th.Event()
    def _slow(s, u):
        entered.set()
        release.wait(timeout=60)
        return "too-late"
    monkeypatch.setitem(_sys.modules, "keyring",
                        type("K", (), {
                            "get_password": staticmethod(_slow),
                            "delete_password": staticmethod(lambda *a: _slow(*a)),
                        })())
    t0 = _t.monotonic()
    assert C.read_colab_token() is None
    assert entered.is_set(), "keyring should have been consulted"
    assert _t.monotonic() - t0 < 20, "keyring call must time out, not hang"
    release.set()
    t0 = _t.monotonic()
    C.clear_colab_auth()  # must return, not hang
    assert _t.monotonic() - t0 < 20
    release.set()


def test_whoami_interactive_inherits_tty(monkeypatch):
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setattr(C, "_account_env", lambda a=None: None)
    calls = []
    monkeypatch.setattr(C.subprocess, "run",
                        lambda *a, **k: calls.append((a, k)) or
                        type("R", (), {"returncode": 0, "stdout": "u@x.com",
                                       "stderr": ""})())
    monkeypatch.setattr(C.sys.stdin, "isatty", lambda: True)
    assert C._run_colab_whoami_email() == "u@x.com"
    first_kwargs = calls[0][1]
    assert "capture" not in first_kwargs,         "interactive OAuth must inherit TTY, not capture"


def test_clear_colab_auth_keyring_and_legacy(colab_home, mem_keyring, monkeypatch):
    import sys as _sys
    legacy = C.LEGACY_TOKEN_FILE
    monkeypatch.setattr(C, "LEGACY_TOKEN_FILE", str(colab_home / "token.json"))
    Path(C.LEGACY_TOKEN_FILE).write_text("old-token")
    mem_keyring[("google-colab-cli", "oauth_token")] = "kr-token"
    deleted = []
    kr = _sys.modules["keyring"]
    orig_del = kr.delete_password if hasattr(kr, "delete_password") else None
    kr.delete_password = staticmethod(
        lambda s, u: (deleted.append((s, u)),
                      mem_keyring.pop((s, u), None)))
    try:
        C.clear_colab_auth()
    finally:
        if orig_del:
            kr.delete_password = orig_del
    assert ("google-colab-cli", "oauth_token") in deleted
    assert not Path(C.LEGACY_TOKEN_FILE).exists()
    assert C.read_colab_token() is None


def test_read_colab_token_legacy_fallback(colab_home, monkeypatch):
    import sys as _sys
    monkeypatch.setattr(C, "LEGACY_TOKEN_FILE", str(colab_home / "token.json"))
    Path(C.LEGACY_TOKEN_FILE).write_text("legacy-token-123")
    _sys.modules["keyring"] = None  # no keyring backend
    try:
        assert C.read_colab_token() == "legacy-token-123"
    finally:
        del _sys.modules["keyring"]


def test_write_colab_token_legacy_0600(colab_home, monkeypatch):
    import sys as _sys
    import os as _os
    monkeypatch.setattr(C, "LEGACY_TOKEN_FILE", str(colab_home / "token.json"))
    _sys.modules["keyring"] = None  # force legacy path
    try:
        C.write_colab_token("tok-abc")
    finally:
        del _sys.modules["keyring"]
    p = Path(C.LEGACY_TOKEN_FILE)
    assert p.read_text() == "tok-abc"
    assert _os.stat(p).st_mode & 0o777 == 0o600
    assert C.read_colab_token.__doc__ and "Never printed" in C.read_colab_token.__doc__


def test_scoped_keyring_env_no_global_rc(monkeypatch, tmp_path):
    env = C._account_env("work")
    assert env["PYTHON_KEYRING_BACKEND"] == "keyrings.alt.file.PlaintextKeyring"
    assert env["XDG_DATA_HOME"].endswith("pix/colab/work/data")
    import os as _os
    assert _os.stat(env["XDG_DATA_HOME"]).st_mode & 0o777 == 0o700
    env2 = C._account_env(None)
    assert env2["XDG_DATA_HOME"].endswith("pix/colab/default/data")
    assert not _os.path.exists(
        _os.path.expanduser("~/.config/python_keyring/keyringrc.cfg")), \
        "global keyringrc must not exist"


def test_ini_escape_roundtrip(colab_home, monkeypatch):
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(colab_home / "pix-colab"))
    C.write_keyring_token("tok-abc-123", "me")
    tok = C.read_keyring_token("me")
    assert tok == "tok-abc-123"
    import configparser
    cp = configparser.RawConfigParser()
    cp.read(C._keyring_file("me"))
    assert cp.has_option("google_2Dcolab_2Dcli", "oauth_5ftoken")


def test_reads_real_escaped_file_format(colab_home, monkeypatch):
    p = colab_home / "real.cfg"
    p.write_text("[google_2Dcolab_2Dcli]\noauth_5ftoken = \"eyJhbGciOiJSUzI1NiJ9\"\n")
    monkeypatch.setattr(C, "_keyring_file", lambda account=None: str(p))
    assert C.read_keyring_token() == "eyJhbGciOiJSUzI1NiJ9"


def test_staging_isolation_and_promote(colab_home, monkeypatch):
    monkeypatch.setenv("PIX_COLAB_SCOPED", "1")
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(colab_home / "pix-colab"))
    staging = "__staging_999"
    env = C._account_env(staging)
    assert env["XDG_DATA_HOME"].endswith(f"pix-colab/{staging}/data")
    # seed staging token, promote to final name
    C.write_keyring_token("tok-staged", staging)
    assert C.read_keyring_token(staging) == "tok-staged"
    # final account must NOT see the staged token before promote
    assert C.read_keyring_token("final") in (None, "")
    C._promote_staging(staging, "final")
    assert C.read_keyring_token("final") == "tok-staged"
    assert not (colab_home / "pix-colab" / staging).exists()


def test_duplicate_google_login_rejected(colab_home, monkeypatch):
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(colab_home / "pix-colab"))
    saved = {}
    class _Pix:
        @staticmethod
        def store_lock():
            from contextlib import nullcontext
            return nullcontext()
        @staticmethod
        def load_store():
            return {"accounts": {"old": {"colab": {"key": "same-tok"}}}}
        @staticmethod
        def store_colab_token(name, token):
            saved["args"] = (name, token)
    monkeypatch.setattr(C, "_pix_store", lambda: _Pix())
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setattr(C, "_chromebox", lambda *a: False)
    monkeypatch.setattr(C.sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(C, "_run_colab_staged_email", lambda s: "new@example.invalid")
    monkeypatch.setattr(C, "read_keyring_token", lambda s=None: "same-tok")
    monkeypatch.setattr(C, "_promote_staging", lambda s, n: None)
    monkeypatch.setattr(C, "write_active_profile", lambda n: None)
    try:
        C.cmd_auth(type("A", (), {"auth_action": "add", "name": "new"})())
        assert False, "should have exited on duplicate"
    except SystemExit as e:
        assert "already onboarded" in str(e)
    assert "args" not in saved


def test_workflows_merge_custom(colab_home, monkeypatch):
    import json as _j
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(colab_home / "pix-colab"))
    monkeypatch.setattr(C, "WORKFLOWS_FILE", str(colab_home / "workflows.json"))
    Path(colab_home / "workflows.json").write_text(_j.dumps({
        "z-image": {"repo": "custom/img", "runtime": "diffusers", "gpu": "A100", "port": 7860},
        "mine": {"repo": "o/m", "runtime": "vllm", "gpu": "L4", "port": 8000},
    }))
    wfs = C.load_workflows()
    assert wfs["z-image"]["repo"] == "custom/img"  # override wins
    assert wfs["mine"]["port"] == 8000  # custom added
    assert wfs["qwen-coder"]["gpu"] == "A100"  # default survives


def test_hf_meta_stdlib_mapping(monkeypatch):
    _mock_hub(monkeypatch, {
        "siblings": [{"rfilename": "a.safetensors", "size": 15_000_000_000}],
        "tags": ["license:apache-2.0"], "pipeline_tag": "text-to-image",
        "gated": False, "cardData": {}})
    meta = C._hf_model_meta_stdlib("o/m")
    assert meta["size_gb"] == 15.0
    assert meta["commercial_safe"] is True
    assert meta["gpu"] == "L4"  # 15*1.25=18.75 <= 24
    assert meta["pipeline"] == "text-to-image"


def test_model_gated_opens_chromebox(monkeypatch):
    _mock_hub(monkeypatch, http_code=403)
    opened = []
    monkeypatch.setattr(C, "_chromebox", lambda args: opened.append(args) or True)
    import io
    from contextlib import redirect_stdout
    try:
        with redirect_stdout(io.StringIO()):
            C.cmd_model(type("A", (), {"repo": "gated/x", "json": False})())
        assert False
    except SystemExit as e:
        assert e.code == 1
    assert opened and opened[0][1] == "hf_main"


def test_probe_http_health(monkeypatch):
    import io as _io
    import urllib.request as _ur
    def _ok(url, timeout=None):
        class _R(_io.BytesIO):
            status = 200
            def __enter__(self): return self
            def __exit__(self, *a): return False
        return _R(b"{}")
    def _boom(url, timeout=None):
        raise ConnectionRefusedError("nope")
    monkeypatch.setattr(_ur, "urlopen", _ok)
    assert C.probe_http_health(8000) == "READY"
    monkeypatch.setattr(_ur, "urlopen", _boom)
    assert C.probe_http_health(8000) == "BOOTING"
    assert C.probe_http_health(7860) == "BOOTING"


def test_tui_collect_all_accounts(monkeypatch):
    import sys as _sys
    _sys.modules.pop("colab.colab_tui", None)
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "colab_tui_test", "cli/src/colab/colab_tui.py")
    T = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(T)
    monkeypatch.setattr(C, "_load_sessions",
                        lambda acct: [("s1", "L4")] if acct in (None, "b") else [])
    monkeypatch.setattr(C, "_mux_panes", lambda: "")
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run",
                        lambda *a, **k: type("R", (), {"stdout": ""})())
    rows = T._collect_sessions(C, "ALL", ["a", "b"])
    assert len(rows) == 1 and rows[0]["account"] == "b"
    assert rows[0]["health"] == "ORPHANED"
    assert "ports_list" in rows[0]


def test_hf_token_falls_back_to_keys_json(tmp_path, monkeypatch):
    import json as _j
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setattr(C, "REAL_HOME", str(tmp_path))
    d = tmp_path / ".config" / "pix"
    d.mkdir(parents=True)
    (d / "keys.json").write_text(_j.dumps({
        "active": {"huggingface": "me"},
        "accounts": {"me": {"huggingface": {"key": "hf_keys_json_tok"}}}}))
    assert C._hf_token() == "hf_keys_json_tok"
    monkeypatch.setenv("HF_TOKEN", "hf_env_tok")
    assert C._hf_token() == "hf_env_tok"


def test_tui_tab_labels_start_at_zero():
    src = open("cli/src/colab/colab_tui.py").read()
    assert 'tag = f"[{i}] {a}"' in src


def test_tui_all_tab_uses_row_account():
    src = open("cli/src/colab/colab_tui.py").read()
    assert "account=sel_acct_arg" in src
    assert "colab_{sel_acct}" in src


def test_tui_stale_thread_guard():
    src = open("cli/src/colab/colab_tui.py").read()
    assert 'state["accounts"][state["acct_idx"]] == acct' in src


def test_env_apply_merges_and_backs_up(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "REAL_HOME", str(tmp_path))
    oc = tmp_path / ".config" / "opencode" / "opencode.json"
    oc.parent.mkdir(parents=True)
    oc.write_text('{"provider": {"other": {}}}')
    pi = tmp_path / ".pi" / "agent" / "models.json"
    pi.parent.mkdir(parents=True)
    pi.write_text('{"providers": {"groq": {}}}')
    monkeypatch.setattr(C, "_live_vllm_model", lambda port, fb: "live/model-X")
    C.cmd_env(type("A", (), {"port": 8000, "model": "fb/model",
                             "apply": True})())
    import json as _j
    d = _j.loads(oc.read_text())
    assert d["provider"]["other"] == {}
    assert d["provider"]["colab"]["models"]["live/model-X"]["name"] == "model-X (Colab)"
    assert (oc.parent / "opencode.json.bak").exists()
    d2 = _j.loads(pi.read_text())
    assert "groq" in d2["providers"] and "colab" in d2["providers"]
    assert d2["providers"]["colab"]["api"] == "openai-completions"


def test_env_print_uses_live_model(monkeypatch, capsys):
    monkeypatch.setattr(C, "_live_vllm_model", lambda port, fb: "live/model-Y")
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        C.cmd_env(type("A", (), {"port": 8000, "model": "fb/model",
                                 "apply": False})())
    assert "live/model-Y" in buf.getvalue()
    assert "fb/model" not in buf.getvalue()


def test_env_aborts_on_invalid_json(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "REAL_HOME", str(tmp_path))
    bad = tmp_path / ".config" / "opencode" / "opencode.json"
    bad.parent.mkdir(parents=True)
    bad.write_text('{"provider": {"x": },}')  # trailing comma: invalid JSON
    monkeypatch.setattr(C, "_live_vllm_model", lambda port, fb: "m")
    try:
        C.cmd_env(type("A", (), {"port": 8000, "model": "fb/m",
                                 "apply": True})())
        assert False, "should abort on invalid JSON"
    except SystemExit as e:
        assert "not valid JSON" in str(e)
    assert (bad.parent / "opencode.json.bak").exists()
    assert bad.read_text() == '{"provider": {"x": },}'


def test_telemetry_record_and_summarize(tmp_path):
    from colab.telemetry import record_boot, summarize_boots, format_duration
    p = str(tmp_path / "boots.jsonl")
    record_boot("qwen-coder", "m", "vllm", "A100", None,
                {"vm_s": 60.0, "total_s": 120.0}, ok=True, path=p)
    record_boot("qwen-coder", "m", "vllm", "A100", None,
                {"vm_s": 30.0, "total_s": 60.0}, ok=False, path=p)
    s = summarize_boots(path=p)
    assert s[("qwen-coder", "vllm", "A100")]["runs"] == 2
    assert s[("qwen-coder", "vllm", "A100")]["ok_pct"] == 50
    assert s[("qwen-coder", "vllm", "A100")]["avg_s"] == 90.0
    assert format_duration(75) == "1m15s"
    assert format_duration(30) == "30s"
    assert summarize_boots(workflow="nope", path=p) == {}


def test_workflows_merge_and_catalog():
    wfs = C.load_workflows()
    assert wfs["qwen-fast"]["runtime"] == "llama-server"
    assert wfs["qwen-fast"]["gpu"] == "L4"
    assert wfs["chroma"]["repo"] == "lodestones/Chroma"
    assert wfs["2d-concept"]["runtime"] == "comfyui"


def test_serve_comfyui_reuse_skips_up(monkeypatch, capsys, tmp_path):
    calls = []
    import colab.telemetry as _T
    monkeypatch.setattr(_T, "LEDGER_FILE", str(tmp_path / "boots.jsonl"))
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setattr(C, "_load_sessions", lambda acct=None: [("comfyui", "L4")])
    monkeypatch.setattr(C, "cmd_up", lambda ns: calls.append(("up", ns.name)))
    monkeypatch.setattr(C, "cmd_pull", lambda ns: calls.append(("pull", ns.repo)))
    monkeypatch.setattr(C, "_run", lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})())
    monkeypatch.setattr(C, "start_detached_tunnel", lambda *a, **k: calls.append(("tunnel",)))
    monkeypatch.setattr(C, "burn_gate", lambda *a, **k: calls.append(("burn",)))
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        C.cmd_serve(type("A", (), {"target": "2d-concept", "session": None,
                                   "gpu": None, "port": None, "yes": True,
                                   "account": None})())
    kinds = [k for k, *_ in calls]
    assert "up" not in kinds, "reuse must skip cmd_up"
    assert "burn" not in kinds, "reuse must skip burn gate"
    assert ("pull", "Tongyi-MAI/Z-Image-Turbo") in calls
    assert "Reused" in buf.getvalue()


def test_session_lifecycle_and_burn(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(tmp_path / "pix-colab"))
    monkeypatch.setattr(C, "CU_PER_HR", {"L4": 2.0})
    C.mark_session_started("gpu-job")
    up = C.session_uptime("gpu-job")
    assert up is not None and up >= 0
    # fake 1h uptime -> burn math
    import time as _t
    p = tmp_path / "pix-colab" / "default" / "started.json"
    import json as _j
    _j.loads(p.read_text())
    data = _j.loads(p.read_text())
    data["gpu-job"] = _t.time() - 3600
    p.write_text(_j.dumps(data))
    assert C.session_uptime("gpu-job") >= 3599
    C.clear_session_started("gpu-job")
    assert C.session_uptime("gpu-job") is None


def test_status_json_has_uptime_and_burn(monkeypatch, colab_home):
    import json as _j
    import io
    from contextlib import redirect_stdout
    monkeypatch.setattr(C, "_load_sessions", lambda account=None: [("gpu-job", "L4")])
    monkeypatch.setattr(C, "CU_PER_HR", {"L4": 2.0})
    monkeypatch.setattr(C, "session_uptime", lambda n, a=None: 3600)
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run",
                        lambda *a, **k: type("R", (), {"stdout": ""})())
    monkeypatch.setattr(C, "_mux_panes", lambda: "")
    buf = io.StringIO()
    with redirect_stdout(buf):
        C.cmd_status(type("A", (), {"json": True, "account": None})())
    data = _j.loads(buf.getvalue())
    s = data["sessions"][0]
    assert s["uptime_s"] == 3600 and s["est_cu_burned"] == 2.0


def test_cmd_open_forwarded_port(monkeypatch, capsys):
    monkeypatch.setattr(C, "_colab", lambda: "/usr/bin/colab")
    monkeypatch.setattr(C, "_resolve_account", lambda a: None)
    import subprocess as _sp
    monkeypatch.setattr(_sp, "run",
                        lambda *a, **k: type("R", (), {"stdout": "1 ssh -L 8188:localhost:8188 colab-x\n"})())
    opened = []
    monkeypatch.setattr(C, "_chromebox", lambda args: opened.append(args) or True)
    monkeypatch.setattr(C, "_load_sessions", lambda acct=None: [("x", "L4")])
    C.cmd_open(type("A", (), {"session": "x", "account": None})())
    assert opened and "8188" in opened[0][-1]
    out = capsys.readouterr().out
    assert "8188" in out


def test_matrix_oom_and_measured(tmp_path, monkeypatch):
    from colab.telemetry import build_matrix, record_boot
    monkeypatch.setattr("colab.telemetry.LEDGER_FILE", str(tmp_path / "b.jsonl"))
    import colab.telemetry as _T
    monkeypatch.setattr(_T, "LEDGER_FILE", str(tmp_path / "b.jsonl"))
    wfs = {"qwen-coder": {"repo": "r", "runtime": "vllm", "gpu": "A100",
                          "port": 8000, "min_vram_gb": 36, "license": "Apache-2.0"}}
    rows = build_matrix(wfs, C.GPU_VRAM_GB, C.CU_PER_HR, path=str(tmp_path / "b.jsonl"))
    assert rows[0]["cells"]["T4"]["label"] == "✗ OOM"
    assert rows[0]["cells"]["A100"]["label"].startswith("~")
    record_boot("qwen-coder", "r", "vllm", "A100", None,
                {"total_s": 200.0}, ok=True, reused=False, path=str(tmp_path / "b.jsonl"))
    record_boot("qwen-coder", "r", "vllm", "A100", None,
                {"total_s": 40.0}, ok=True, reused=True, path=str(tmp_path / "b.jsonl"))
    rows = build_matrix(wfs, C.GPU_VRAM_GB, C.CU_PER_HR, path=str(tmp_path / "b.jsonl"))
    a100 = rows[0]["cells"]["A100"]
    assert a100["measured"] is True and a100["cold_s"] == 200.0 and a100["warm_s"] == 40.0
    assert a100["label"].startswith("✓")


def test_quota_aggregates_accounts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(C, "PIX_COLAB_DIR", str(tmp_path / "pix-colab"))
    monkeypatch.setattr(C, "_load_sessions",
                        lambda acct=None: [("s1", "L4")] if acct == "work" else [])
    monkeypatch.setattr(C, "get_account_cu_balance",
                        lambda acct=None, max_age=60: 100.0 if acct == "work" else 50.0)
    monkeypatch.setattr("colab.colab._all_known_accounts",
                        lambda: ["default", "work"])
    import io
    from contextlib import redirect_stdout
    buf = io.StringIO()
    with redirect_stdout(buf):
        C.cmd_quota(type("A", (), {"account": None, "fresh": True, "json": True})())
    import json as _j
    accts = {a["account"]: a for a in _j.loads(buf.getvalue())["accounts"]}
    assert accts["work"]["burn_cu_hr"] == 2.0
    assert accts["work"]["l4_hrs_left"] == 50.0
    assert accts["work"]["a100_hrs_left"] == round(100.0 / 5.5, 1)
    assert accts["default"]["burn_cu_hr"] == 0


def test_detect_markers_cases():
    from colab.registry import detect_markers
    assert detect_markers("mlabonne/Qwen3-abliterated") == ["abliterated"]
    assert detect_markers("lodestones/Chroma") == ["red{nsfw}"]
    assert detect_markers("Tongyi-MAI/Z-Image-Turbo") == ["distilled", "standard"]
    assert detect_markers("org/plain", explicit_markers=["custom"]) == ["custom", "standard"]


def test_import_and_query_registry(tmp_path, monkeypatch):
    import colab.registry as R
    p = str(tmp_path / "reg.json")
    monkeypatch.setattr(R, "REGISTRY_FILE", p)
    class _CM:
        @staticmethod
        def _normalize_hf_repo(r):
            return r.split("/")[-2] + "/" + r.split("/")[-1] if "/" in r else r
        @staticmethod
        def _hf_model_meta_stdlib(repo):
            return {"repo": repo, "pipeline": "text-to-image", "license": "apache-2.0",
                    "commercial_safe": True, "gated": False, "size_gb": 32.8, "gpu": "L4"}
        @staticmethod
        def _hf_token():
            return ""
    import urllib.request as _ur
    def _fake_meta(req, timeout=None):
        import io as _io
        class _C(_io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        import json as _j
        return _C(_j.dumps({"tags": ["license:apache-2.0"],
                            "cardData": {"base_model": "base/x"}}).encode())
    monkeypatch.setattr(_ur, "urlopen", _fake_meta)
    e = R.import_hf_model(_CM, "https://huggingface.co/lodestones/Chroma --mark red{nsfw}".split()[0] if False else "lodestones/Chroma",
                          explicit_markers=["red{nsfw}"], path=p)
    assert e["fictional_only"] is True and e["base_model"] == "base/x"
    e2 = R.import_hf_model(_CM, "Tongyi-MAI/Z-Image-Turbo", path=p)
    assert e2["fictional_only"] is False and "standard" in e2["markers"]
    assert len(R.query_registry(path=p)) == 2
    assert len(R.query_registry(marker="red{nsfw}", path=p)) == 1
    assert len(R.query_registry(commercial_only=True, path=p)) == 2
    assert R.query_registry(marker="abliterated", path=p) == []


def test_delegate_to_hub_single_ssh_with_loop_guard(monkeypatch):
    import subprocess as _sp
    seen = {}
    def _fake(cmd, **k):
        seen["cmd"] = cmd
        return type("R", (), {"returncode": 0})()
    monkeypatch.setattr(_sp, "run", _fake)
    try:
        C.delegate_to_hub("bl", ["status", "--json", "--hub", "bl"], force_tty=False)
        assert False
    except SystemExit as e:
        assert e.code == 0
    cmd = seen["cmd"]
    assert cmd[:2] == ["ssh", "bl"]
    assert "PIX_COLAB_HUB=local" in cmd[2] and "--hub" not in cmd[2]
    assert "serve" not in C.LOCAL_ONLY_CMDS and "tui" in C.LOCAL_ONLY_CMDS


def test_tui_hub_sessions_from_hub_json(monkeypatch):
    import sys as _sys
    _sys.modules.pop("colab.colab_tui", None)
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "colab_tui_hub", "cli/src/colab/colab_tui.py")
    T = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(T)
    import json as _j
    import subprocess as _sp
    payload = {"sessions": [{"name": "coder", "gpu": "A100",
                             "ssh_host": "colab-coder",
                             "forwarded_ports": ["8000"],
                             "uptime_s": 3600, "est_cu_burned": 5.5}]}
    monkeypatch.setattr(_sp, "run",
                        lambda *a, **k: type("R", (), {"stdout": _j.dumps(payload)})())
    monkeypatch.setenv("PIX_COLAB_HUB", "bl")
    rows = T._collect_sessions(C, "ALL", ["default"])
    assert len(rows) == 1 and rows[0]["ports"] == ":8000"
    assert rows[0]["burn"] == "~5.5 CU"
    monkeypatch.delenv("PIX_COLAB_HUB")


def test_resolve_hub_self_and_local(monkeypatch):
    import socket as _s
    monkeypatch.setattr(_s, "gethostname", lambda: "tp.local")
    assert C.resolve_hub("local") is None
    assert C.resolve_hub("127.0.0.1") is None
    assert C.resolve_hub("tp") is None
    assert C.resolve_hub("TP") is None
    assert C.resolve_hub("bl") == "bl"
    monkeypatch.delenv("PIX_COLAB_HUB", raising=False)
    assert C.resolve_hub(None) is None
    monkeypatch.setenv("PIX_COLAB_HUB", "dell")
    assert C.resolve_hub(None) == "dell"


def test_strip_hub_flag():
    assert C._strip_hub_flag(["--hub", "bl", "serve", "comfyui"]) == ["serve", "comfyui"]
    assert C._strip_hub_flag(["serve", "--hub=bl", "comfyui"]) == ["serve", "comfyui"]
    assert C._strip_hub_flag(["status", "--json"]) == ["status", "--json"]


def test_ensure_hub_port_hop_skips_listening(monkeypatch):
    import subprocess as _sp
    import socket as _s
    seen = []
    monkeypatch.setattr(_sp, "run", lambda *a, **k: seen.append(a[0]) or type("R", (), {"returncode": 0})())
    class FakeSock:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def settimeout(self, t): pass
        def connect_ex(self, addr): return 0  # listening
    monkeypatch.setattr(_s, "socket", lambda *a, **k: FakeSock())
    C.ensure_hub_port_hop("bl", 8188)
    assert seen == [], "must not spawn ssh when port already listening"
    class ClosedSock(FakeSock):
        def connect_ex(self, addr): return 111
    monkeypatch.setattr(_s, "socket", lambda *a, **k: ClosedSock())
    C.ensure_hub_port_hop("bl", 8188)
    assert len(seen) == 1 and "-L" in seen[0] and "8188:127.0.0.1:8188" in seen[0]


def test_exec_detach_flags_and_cmd(monkeypatch):
    a = C.build_parser().parse_args(
        ["exec", "--detach", "--log", "/tmp/llm_server.out",
         "--pid-file", "/tmp/llm_server.pid",
         "coder-test", "--", "python3", "/tmp/run_llm_server.py"])
    assert a.detach is True and a.log == "/tmp/llm_server.out"
    assert a.pid_file == "/tmp/llm_server.pid"
    seen = {}
    monkeypatch.setattr(C, "_colab", lambda: None)
    monkeypatch.setattr(C, "_resolve_account", lambda args: None)
    monkeypatch.setattr(C, "_account_env", lambda acct: {})
    monkeypatch.setattr(C, "_colab_cmd", lambda parts, acct: parts)

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["kw"] = kw
        return type("R", (), {"returncode": 0})()
    monkeypatch.setattr(C, "_run", fake_run)
    C.cmd_exec(a)
    joined = " ".join(seen["cmd"])
    remote = seen["cmd"][-1]
    assert "python3 -c" in remote
    assert "close_fds=True" in joined and "start_new_session=True" in joined
    assert "/tmp/llm_server.out" in joined and "/tmp/llm_server.pid" in joined
    assert "ALIVE:" in joined and seen["kw"].get("timeout") == 45
    # multiplexes over ControlMaster: ssh <host>, never a second colab ssh
    assert seen["cmd"][0] == "ssh" and "colab-coder-test" in seen["cmd"]
    assert not any("proxy-mode" in str(x) for x in seen["cmd"])
    assert "colab" not in seen["cmd"][0]


def test_exec_normal_routes_over_ssh_multiplex(monkeypatch):
    a = C.build_parser().parse_args(
        ["exec", "coder-test", "--", "nvidia-smi", "-L"])
    seen = {}
    monkeypatch.setattr(C, "_colab", lambda: None)
    monkeypatch.setattr(C, "_resolve_account", lambda args: None)
    monkeypatch.setattr(C, "_account_env", lambda acct: {})
    monkeypatch.setattr(C, "_read_conf", lambda: "Host colab-coder-test\n")
    monkeypatch.setattr(C, "write_host_block",
                        lambda n, acct: (_ for _ in ()).throw(
                            AssertionError("block already present")))

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["kw"] = kw
        return type("R", (), {"returncode": 0})()
    monkeypatch.setattr(C, "_run", fake_run)
    assert C.cmd_exec(a) == 0
    assert seen["cmd"][:2] == ["ssh", "-o"]
    assert "colab-coder-test" in seen["cmd"]
    assert "nvidia-smi" in seen["cmd"][-1]
    assert not any("proxy-mode" in str(x) for x in seen["cmd"])
