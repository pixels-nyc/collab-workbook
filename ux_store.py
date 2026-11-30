"""CLI-first manifest-driven UX Store & harness MCP sync for PixOS (stdlib only).

Zero hardcoded catalogs: reads all surfaces from `oversight_hub.discover_surfaces()`,
probes local availability/status, syncs `pixos-box` MCP across harnesses, and
exposes safe key-readiness checks without ever printing secret values.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Optional

from compute.oversight_hub import discover_surfaces

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _atomic_write_json(path: Path, data: dict[str, Any], mode: Optional[int] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    if mode is not None:
        os.chmod(tmp, mode)
    os.replace(tmp, path)


def canonical_pixos_mcp_servers(repo_root: Path = _REPO_ROOT) -> dict[str, dict[str, Any]]:
    """Canonical MCP server entries for PixOS harnesses (box + oversight)."""
    py_path = f"{repo_root}:{repo_root / 'cli' / 'src'}"
    return {
        "pixos-box": {
            "command": "python3",
            "args": ["-m", "box", "mcp"],
            "env": {"PYTHONPATH": py_path},
        },
    }


def sync_mcp_registry(
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_root: Path = _REPO_ROOT,
    apply: bool = False,
) -> dict[str, Any]:
    """Idempotently register PixOS MCP servers in ~/.config/pix/mcp_servers.json."""
    reg_path = pix_dir / "mcp_servers.json"
    cur = _read_json(reg_path)
    servers = dict(cur.get("mcpServers") or {})
    desired = canonical_pixos_mcp_servers(repo_root)
    changed: list[str] = []
    for name, cfg in desired.items():
        if servers.get(name) != cfg:
            servers[name] = cfg
            changed.append(name)
    if apply and changed:
        cur["mcpServers"] = servers
        _atomic_write_json(reg_path, cur, mode=0o600)
    return {
        "ok": True,
        "registry": str(reg_path),
        "applied": bool(apply and changed),
        "changed": changed,
        "servers": sorted(servers.keys()),
    }


def key_readiness(pix_dir: Path = _DEFAULT_PIX_DIR) -> dict[str, Any]:
    """Report key presence & spend caps without ever returning secret values."""
    keys = _read_json(pix_dir / "keys.json")
    provs = keys.get("providers") or {}
    or_cfg = provs.get("openrouter") if isinstance(provs.get("openrouter"), dict) else {}
    accts = keys.get("accounts") or {}
    colab_count = sum(1 for v in accts.values() if isinstance(v, dict) and v.get("colab"))
    return {
        "colab_accounts_configured": colab_count,
        "openrouter_present": bool(or_cfg.get("key") or os.environ.get("OPENROUTER_API_KEY")),
        "openrouter_limit_usd": or_cfg.get("limit_usd"),
        "nod_vault_keys": sorted(p.name for p in pix_dir.glob("nod*vault.key")) if pix_dir.is_dir() else [],
    }


def build_store_catalog(
    *,
    repo_root: Path = _REPO_ROOT,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> dict[str, Any]:
    """Build live manifest-driven UX Store cards for CLI and `:8400/ui`."""
    surfaces = discover_surfaces(repo_root=repo_root)
    mcp_reg = _read_json(pix_dir / "mcp_servers.json").get("mcpServers") or {}
    cards: list[dict[str, Any]] = []
    for s in surfaces:
        site = s["site"]
        installed = bool(which(site)) or s["source"] == "box_site" or site in ("box", "pixos-agent-bundle", "exe-vm")
        mcp_synced = (site == "box" and "pixos-box" in mcp_reg)
        cards.append({
            **s,
            "installed": installed,
            "mcp_synced": mcp_synced,
            "actions": ["doctor", "sync_mcp"] if site == "box" else ["doctor"],
        })
    return {
        "schema_version": 1,
        "count": len(cards),
        "keys": key_readiness(pix_dir),
        "mcp_servers": sorted(mcp_reg.keys()),
        "cards": cards,
    }


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="pixos-store", description="CLI-first PixOS UX Store & MCP sync.")
    sub = p.add_subparsers(dest="cmd", required=True)

    l = sub.add_parser("list", help="List live UX Store surface cards.")
    l.add_argument("--json", action="store_true")

    s = sub.add_parser("sync-mcp", help="Sync PixOS MCP servers (pixos-box) to ~/.config/pix/mcp_servers.json.")
    s.add_argument("--apply", action="store_true", help="Write changes (default: dry-run)")
    s.add_argument("--json", action="store_true")

    k = sub.add_parser("key-status", help="Show key readiness & caps (zero secrets printed).")
    k.add_argument("--json", action="store_true", default=True)

    args = p.parse_args(argv)
    if args.cmd == "list":
        cat = build_store_catalog()
        if args.json:
            print(json.dumps(cat, indent=2))
        else:
            for c in cat["cards"]:
                st = "ready" if c["installed"] else "manifest"
                mcp = " mcp:ok" if c["mcp_synced"] else ""
                print(f"{c['id']:26s} [{st:8s}]{mcp:7s} {c['transport']:16s} {c['home_url']}")
        return 0
    if args.cmd == "sync-mcp":
        res = sync_mcp_registry(apply=args.apply)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "key-status":
        print(json.dumps(key_readiness(), indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
