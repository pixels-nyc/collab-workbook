"""Tests for fictional-only red tooling (zero live network)."""
import io
import sys
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.red as R


def test_parse_civitai_ref():
    assert R.parse_civitai_ref("https://civitai.com/models/12345?modelVersionId=678") == ("12345", "678")
    assert R.parse_civitai_ref("civitai:999") == ("999", None)
    assert R.parse_civitai_ref("12345") == ("12345", None)
    assert R.parse_civitai_ref("Qwen/Qwen3") == (None, None)


def test_poi_block_even_with_flag():
    try:
        R.enforce_fictional_policy({"poi": True}, fictional_only=True)
        assert False
    except SystemExit as e:
        assert "poi=true" in str(e).lower()


def test_non_tty_refusal_without_flag(monkeypatch, capsys):
    monkeypatch.setattr(R.sys.stdin, "isatty", lambda: False)
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            R.enforce_fictional_policy({"poi": False}, fictional_only=False)
        assert False
    except SystemExit as e:
        assert "fictional-only" in str(e).lower()
    assert "POLICY" in buf.getvalue()


def test_audit_write(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "AUDIT_FILE", str(tmp_path / "red_audit.jsonl"))
    R.record_red_audit({"name": "n", "type": "LORA", "sha256": "abc",
                        "license": "x", "nsfw": True}, "civitai", "s", "a")
    import json as _j
    row = _j.loads((tmp_path / "red_audit.jsonl").read_text())
    assert row["fictional_attested"] is True and row["session"] == "s"


def test_search_filters_poi(monkeypatch):
    import json as _j
    import urllib.request as _ur
    payload = {"items": [{"id": 1, "name": "ok", "type": "LORA",
                          "poi": False, "modelVersions": [{"baseModel": "SDXL"}]},
                         {"id": 2, "name": "bad", "type": "LORA",
                          "poi": True, "modelVersions": []}]}
    class _C(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(_ur, "urlopen", lambda *a, **k: _C(_j.dumps(payload).encode()))
    buf = io.StringIO()
    with redirect_stdout(buf):
        items = R.cmd_search(type("A", (), {"query": "x", "type": None,
                                            "base": None, "nsfw": False,
                                            "limit": 10, "json": False})())
    assert len(items) == 1 and items[0]["id"] == 1
    assert "bad" not in buf.getvalue()


def test_no_token_leak(monkeypatch, capsys):
    import urllib.request as _ur
    seen = {}
    def _fake(req, timeout=None):
        seen["auth"] = req.get_header("Authorization")
        seen["url"] = req.full_url
        raise RuntimeError("stop")
    monkeypatch.setattr(_ur, "urlopen", _fake)
    monkeypatch.setenv("CIVITAI_TOKEN", "sk-secret-xyz")
    try:
        R._api_get("models/1")
    except RuntimeError:
        pass
    assert seen["auth"] == "Bearer sk-secret-xyz"
    assert "sk-secret-xyz" not in seen["url"]
    out = capsys.readouterr()
    assert "sk-secret-xyz" not in out.out + out.err
