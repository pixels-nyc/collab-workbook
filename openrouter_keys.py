"""$1-increment OpenRouter API key issuer & 0600 keys.json store (stdlib only).

Enforces a hard per-key spend ceiling (default $1.00, max $5.00) so runaway agent
loops can never blow a budget. Supports OpenRouter's Provisioning API when
OPENROUTER_PROVISIONING_KEY is configured, or saves a key issued interactively via
`box/sites/openrouter` (`https://openrouter.ai/settings/keys`).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Optional

from colab.service_runner import no_proxy_opener

_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"
OPENROUTER_KEYS_API = "https://openrouter.ai/api/v1/keys"
MAX_KEY_LIMIT_USD = 5.0


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_openrouter_key(
    api_key: str,
    *,
    limit_usd: float = 1.0,
    label: str = "",
    pix_dir: Path = _DEFAULT_PIX_DIR,
) -> Path:
    """Atomically store an OpenRouter key under ~/.config/pix/keys.json (0600)."""
    if not api_key or not api_key.strip():
        raise ValueError("api_key cannot be empty")
    pix_dir.mkdir(parents=True, exist_ok=True)
    keys_path = pix_dir / "keys.json"
    data = _load_json(keys_path)
    provs = data.setdefault("providers", {})
    provs["openrouter"] = {
        "key": api_key.strip(),
        "limit_usd": round(float(limit_usd), 2),
        "label": label or f"pixos-{int(time.time())}",
        "updated_at": round(time.time(), 3),
    }
    tmp = keys_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, keys_path)
    return keys_path


def issue_capped_key(
    *,
    name: str = "pixos-1usd",
    limit_usd: float = 1.0,
    provisioning_key: Optional[str] = None,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    opener: Optional[Any] = None,
) -> dict[str, Any]:
    """Issue a new $1-capped OpenRouter key via the Provisioning API and store at 0600."""
    if limit_usd <= 0 or limit_usd > MAX_KEY_LIMIT_USD:
        raise ValueError(f"limit_usd must be in (0, {MAX_KEY_LIMIT_USD}], got {limit_usd}")
    pkey = provisioning_key or os.environ.get("OPENROUTER_PROVISIONING_KEY", "")
    if not pkey:
        data = _load_json(pix_dir / "keys.json")
        pkey = str(((data.get("providers") or {}).get("openrouter_provisioning") or {}).get("key") or "")
    if not pkey:
        raise RuntimeError(
            "No OPENROUTER_PROVISIONING_KEY configured. Either set it in ~/.config/pix/keys.json "
            "or issue a $1 key interactively via box site 'openrouter' (https://openrouter.ai/settings/keys) "
            "and store it with: python3 -m compute.openrouter_keys save --limit 1.0"
        )
    req = urllib.request.Request(
        OPENROUTER_KEYS_API,
        data=json.dumps({"name": name, "limit": round(float(limit_usd), 2)}).encode("utf-8"),
        headers={"Authorization": f"Bearer {pkey}", "Content-Type": "application/json"},
        method="POST",
    )
    op = opener or no_proxy_opener()
    with op.open(req, timeout=15.0) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    new_key = res.get("key") or (res.get("data") or {}).get("key") or ""
    if not new_key:
        raise RuntimeError("OpenRouter API response did not include a key")
    path = save_openrouter_key(new_key, limit_usd=limit_usd, label=name, pix_dir=pix_dir)
    return {"ok": True, "label": name, "limit_usd": round(float(limit_usd), 2), "saved_to": str(path)}


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="$1-capped OpenRouter key issuer (key never in shell history).")
    sub = p.add_subparsers(dest="cmd", required=True)
    iss = sub.add_parser("issue", help="Issue via Provisioning API.")
    iss.add_argument("--name", default="pixos-1usd")
    iss.add_argument("--limit", type=float, default=1.0)
    sav = sub.add_parser("save", help="Save an interactively-issued key (reads from stdin, hidden).")
    sav.add_argument("--limit", type=float, default=1.0)
    sav.add_argument("--label", default="")
    sav.add_argument("--from-file", default="", help="Read key from a 0600 file instead of stdin")
    sav.add_argument("--delete-source", action="store_true", help="Shred the source file after ingestion")
    sav.add_argument("--from-clipboard", action="store_true", help="Read key via wl-paste, save 0600, then wl-copy --clear")
    args = p.parse_args(argv)
    if args.cmd == "issue":
        res = issue_capped_key(name=args.name, limit_usd=args.limit)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "save":
        import subprocess as _sp
        src_path = getattr(args, "from_file", "") or ""
        if getattr(args, "from_clipboard", False):
            r = _sp.run(["wl-paste", "--no-newline"], capture_output=True, text=True, timeout=5)
            key = (r.stdout or "").strip()
            if not key.startswith("sk-or-"):
                print(json.dumps({"ok": False, "error": "clipboard does not contain an sk-or- key"}), file=sys.stderr)
                return 2
            path = save_openrouter_key(key, limit_usd=args.limit, label=args.label)
            _sp.run(["wl-copy", "--clear"], capture_output=True, timeout=5, check=False)
            print(json.dumps({"ok": True, "saved_to": str(path), "limit_usd": round(float(args.limit), 2),
                              "clipboard_cleared": True}))
            return 0
        if src_path:
            key = Path(src_path).read_text(encoding="utf-8").strip()
            if getattr(args, "delete_source", False):
                try:
                    # Overwrite + unlink so the plaintext never lingers on disk
                    Path(src_path).write_bytes(b"\x00" * 64)
                    Path(src_path).unlink()
                except Exception:
                    pass
        else:
            print("Paste OpenRouter key (hidden, never stored in history): ", end="", flush=True, file=sys.stderr)
            try:
                key = getpass.getpass("")
            except Exception:
                key = sys.stdin.readline().strip()
        path = save_openrouter_key(key, limit_usd=args.limit, label=args.label)
        print(json.dumps({"ok": True, "saved_to": str(path), "limit_usd": round(float(args.limit), 2)}, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
