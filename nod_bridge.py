"""PixOS bridge for n8n-io/nod (Pi Durable runtime).

Handles 0-CU preflight (Node >= 24.21, pnpm, docker, tmux, :8400 gateway),
untracked 0600 32-byte Linux Vault key management, and declarative provider +
box-MCP wiring descriptors. 100% Python stdlib.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from colab.service_runner import no_proxy_opener

_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"
_REPO_ROOT = Path(__file__).resolve().parents[3]
MIN_NODE_VERSION = (24, 21, 0)


def parse_node_version(raw: str) -> Optional[tuple[int, int, int]]:
    m = re.search(r"v?(\d+)\.(\d+)\.(\d+)", raw or "")
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def ensure_vault_key(pix_dir: Path = _DEFAULT_PIX_DIR) -> Path:
    """Create a 32-byte hex Vault key (0600, idempotent).

    Honors PIXOS_NOD_VAULT_FILE for per-instance keys (e.g. nod_personal_vault.key);
    defaults to ~/.config/pix/nod_vault.key.
    """
    import os as _os
    pix_dir.mkdir(parents=True, exist_ok=True)
    key_path = pix_dir / (_os.environ.get("PIXOS_NOD_VAULT_FILE") or "nod_vault.key")
    if key_path.exists() and len(key_path.read_text(encoding="utf-8").strip()) == 64:
        os.chmod(key_path, 0o600)
        return key_path
    tmp = key_path.with_suffix(".key.tmp")
    tmp.write_text(secrets.token_hex(32) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, key_path)
    return key_path


def _cmd_out(cmd: list[str], timeout: int = 10) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, (r.stdout or r.stderr or "").strip()
    except Exception as exc:
        return 1, str(exc)


def doctor_nod(
    *,
    nod_dir: Path = Path.home() / "nod",
    gateway_url: str = "http://127.0.0.1:8400",
    pix_dir: Path = _DEFAULT_PIX_DIR,
    which: Callable[[str], Optional[str]] = shutil.which,
    runner: Callable[[list[str], int], tuple[int, str]] = _cmd_out,
) -> dict[str, Any]:
    issues: list[str] = []
    node_ver = None
    if which("node"):
        rc, out = runner(["node", "-v"], 5)
        node_ver = parse_node_version(out) if rc == 0 else None
        if node_ver is None or node_ver < MIN_NODE_VERSION:
            issues.append(f"node_too_old ({out or 'unknown'} < v24.21.0)")
    else:
        issues.append("node_missing")

    has_pnpm = bool(which("pnpm") or which("corepack"))
    if not has_pnpm:
        issues.append("pnpm_and_corepack_missing")

    docker_ok = False
    if which("docker"):
        drc, _ = runner(["docker", "info", "--format", "{{.ServerVersion}}"], 10)
        docker_ok = drc == 0
    if not docker_ok:
        issues.append("docker_daemon_unavailable")

    if not which("tmux"):
        issues.append("tmux_missing")

    gw_ok = False
    try:
        with no_proxy_opener().open(f"{gateway_url.rstrip('/')}/healthz", timeout=2.0) as r:
            gw_ok = r.status == 200
    except Exception:
        gw_ok = False
    if not gw_ok:
        issues.append(f"gateway_unreachable ({gateway_url})")

    vault_path = pix_dir / "nod_vault.key"
    return {
        "ok": len(issues) == 0,
        "nod_dir": str(nod_dir),
        "nod_cloned": (nod_dir / "package.json").is_file(),
        "node_version": ".".join(map(str, node_ver)) if node_ver else None,
        "pnpm_or_corepack": has_pnpm,
        "docker_ok": docker_ok,
        "gateway_ok": gw_ok,
        "vault_key_present": vault_path.is_file(),
        "issues": issues,
    }


def build_nod_pixos_config(
    *,
    gateway_url: str = "http://127.0.0.1:8400/v1",
    repo_root: Path = _REPO_ROOT,
    auto_boot_schedules: bool = False,
) -> dict[str, Any]:
    """Generate ready-to-import Nod model provider + PixOS box MCP descriptor."""
    headers = {"X-PixOS-Caller": "nod-pi-durable"}
    if auto_boot_schedules:
        headers["X-PixOS-Auto-Boot"] = "1"
    return {
        "model_provider": {
            "id": "pixos-compute",
            "type": "openai-compatible",
            "baseURL": gateway_url.rstrip("/"),
            "apiKey": "pixos-local",
            "headers": headers,
        },
        "mcp_servers": {
            "pixos-box": {
                "command": "python3",
                "args": ["-m", "box", "mcp"],
                "env": {"PYTHONPATH": f"{repo_root}:{repo_root / 'cli' / 'src'}"},
            }
        },
    }


def main(argv: Optional[list[str]] = None) -> int:
    import sys as _sys
    raw_argv = list(_sys.argv[1:] if argv is None else argv)
    from common.remote_exec import is_self_host, proxy_to_node, strip_flag
    target_node, raw_argv = strip_flag(raw_argv, "--node")
    if target_node and not is_self_host(target_node):
        return proxy_to_node("pixos-nod", target_node, raw_argv)
    argv = raw_argv
    p = argparse.ArgumentParser(description="PixOS bridge for n8n-io/nod (Pi Durable).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="Check Node >= 24.21, pnpm, Docker, tmux, and :8400 gateway.")
    c = sub.add_parser("config", help="Print Nod provider + box MCP JSON.")
    c.add_argument("--gateway", default="http://127.0.0.1:8400/v1")
    c.add_argument("--auto-boot", action="store_true", help="Include X-PixOS-Auto-Boot: 1 header")
    sub.add_parser("ensure-vault", help="Create/verify 0600 32-byte Vault key and print its path.")

    args = p.parse_args(argv)
    if args.cmd == "doctor":
        rep = doctor_nod()
        print(json.dumps(rep, indent=2))
        return 0 if rep["ok"] else 1
    if args.cmd == "config":
        print(json.dumps(build_nod_pixos_config(gateway_url=args.gateway, auto_boot_schedules=args.auto_boot), indent=2))
        return 0
    if args.cmd == "ensure-vault":
        print(ensure_vault_key())
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
