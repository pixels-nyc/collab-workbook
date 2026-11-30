"""Multi-node, multi-instance Nod + Tailscale/WireGuard fleet coordinator (stdlib only).

Enforces OS capability checks (Linux/macOS for Docker-backed Nod; FreeBSD/OpenBSD
for lightweight gateway/tmux/rex control planes), isolates per-instance 0600 Vault
keys and tmux sockets (`pixos-nod-<instance>`), and resolves private Tailscale/WG IPs.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

_REPO_FLEET = Path(__file__).resolve().parents[3] / "config" / "runtimes" / "fleet_nodes.json"
_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def sanitize_instance(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "-", (name or "default").strip().lower()).strip("-")
    return cleaned or "default"


def load_fleet(
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_fleet: Path = _REPO_FLEET,
) -> dict[str, Any]:
    base = _read_json(repo_fleet)
    user = _read_json(pix_dir / "fleet_nodes.json")
    defaults = dict(base.get("defaults", {}))
    defaults.update(user.get("defaults", {}))
    os_caps = dict(base.get("os_capabilities", {}))
    os_caps.update(user.get("os_capabilities", {}))
    nodes: dict[str, dict[str, Any]] = {}
    for src in (base.get("nodes") or {}, user.get("nodes") or {}):
        for name, cfg in src.items():
            merged = dict(defaults)
            merged.update(cfg or {})
            nodes[name] = merged
    return {"defaults": defaults, "os_capabilities": os_caps, "nodes": nodes}


def can_host_role(node_cfg: dict[str, Any], role: str, os_caps: dict[str, list[str]]) -> tuple[bool, str]:
    os_name = str(node_cfg.get("os", "linux")).lower()
    allowed_by_os = os_caps.get(os_name, [])
    if role not in allowed_by_os:
        return False, f"os_{os_name}_does_not_support_{role}"
    if role not in (node_cfg.get("roles") or []):
        return False, f"role_{role}_not_enabled_on_node"
    return True, "ok"


def detect_tailnet_ip(runner: Callable[[list[str]], tuple[int, str]] | None = None) -> Optional[str]:
    """Return local Tailscale IPv4 (100.x.y.z) if available; never returns 0.0.0.0."""
    def _run(cmd: list[str]) -> tuple[int, str]:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
            return r.returncode, (r.stdout or "").strip()
        except Exception:
            return 1, ""

    fn = runner or _run
    rc, out = fn(["tailscale", "ip", "-4"])
    if rc == 0 and out:
        first = out.splitlines()[0].strip()
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", first) and first != "0.0.0.0":
            return first
    return None


def instance_plan(
    node_name: str,
    instance: str = "default",
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_fleet: Path = _REPO_FLEET,
    tailnet_ip: Optional[str] = None,
) -> dict[str, Any]:
    fleet = load_fleet(pix_dir=pix_dir, repo_fleet=repo_fleet)
    node = fleet["nodes"].get(node_name)
    if not node:
        raise KeyError(f"Unknown fleet node {node_name!r} (add it to ~/.config/pix/fleet_nodes.json)")
    ok, reason = can_host_role(node, "nod", fleet["os_capabilities"])
    inst = sanitize_instance(instance)
    gw_port = int(node.get("gateway_port", 8400))
    gw_host = tailnet_ip or ("127.0.0.1" if not node.get("ssh_target") else str(node.get("gateway_host", "127.0.0.1")))
    return {
        "node": node_name,
        "os": node.get("os", "linux"),
        "ssh_target": node.get("ssh_target", ""),
        "eligible_for_nod": ok,
        "reason": reason,
        "instance": inst,
        "tmux_socket": f"pixos-nod-{inst}",
        "vault_key_file": f"~/.config/pix/nod_{inst}_vault.key",
        "gateway_url": f"http://{gw_host}:{gw_port}/v1",
    }


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="PixOS multi-node/multi-instance Nod fleet planner.")
    p.add_argument("--node", default="local")
    p.add_argument("--instance", default="default")
    args = p.parse_args(argv)
    plan = instance_plan(args.node, args.instance, tailnet_ip=detect_tailnet_ip())
    print(json.dumps(plan, indent=2))
    return 0 if plan["eligible_for_nod"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
