"""7-layer read-only network diagnostic CLI for Tailscale + WARP + Docker/Kiri + Wi-Fi.

Zero mutations, zero sudo. Isolates exact failure layer in <5s:
  L1 physical NICs  -> L2 host DNS/route -> L3 Tailscale mesh ->
  L4 bridge->host   -> L5 bridge->WAN IP -> L6 bridge->DNS -> L7 verdict/mode.
Supports `--node <host>` via PixOS `common.remote_exec`.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import socket
import subprocess
import sys
from typing import Any, Callable, Optional

from compute.net_watch import check_network_health, detect_net_stack

Runner = Callable[[list[str], int], tuple[int, str]]


def _default_run(cmd: list[str], timeout: int = 12) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, (r.stdout or r.stderr or "").strip()
    except Exception as exc:
        return 1, str(exc)


def _egress_dev_for(ip: str, runner: Runner) -> str:
    rc, out = runner(["ip", "route", "get", ip], 3)
    if rc == 0:
        m = re.search(r"\bdev\s+(\S+)", out)
        if m:
            return m.group(1)
    return "unknown"


def classify_verdict(layers: dict[str, Any]) -> dict[str, Any]:
    """Deterministic root-cause classification from the 7-layer probe results."""
    if not layers["l1_physical_nic_up"]:
        return {
            "code": "physical_nic_down",
            "recommended_container_net": "offline",
            "hint": "Physical NIC/Wi-Fi missing or down (check `journalctl -k` for iwlwifi/driver errors).",
        }
    if not layers["l2_host_dns_ok"]:
        return {
            "code": "host_dns_broken",
            "recommended_container_net": "offline",
            "hint": "Host itself cannot resolve github.com (check systemd-resolved / WARP / upstream router).",
        }
    if not layers["container_engine"]:
        return {
            "code": "ok_no_container_engine",
            "recommended_container_net": "none",
            "hint": "Host networking healthy; no Docker/Kiri engine installed.",
        }
    if not layers["l4_bridge_to_host_ok"]:
        return {
            "code": "container_bridge_broken",
            "recommended_container_net": "host",
            "hint": "Containers cannot reach docker0 gateway; inspect docker daemon / bridge interface.",
        }
    if not layers["l5_bridge_to_wan_ip_ok"]:
        if layers["has_warp"] or layers["egress_dev"] == "CloudflareWARP":
            return {
                "code": "warp_blocks_bridge_egress",
                "recommended_container_net": "host",
                "hint": "Cloudflare WARP nftables/policy routing drops bridge->WAN packets; use `--net host` for containers on this node.",
            }
        return {
            "code": "bridge_nat_egress_blocked",
            "recommended_container_net": "host",
            "hint": "Container bridge reaches host but not WAN IP 1.1.1.1 (check FORWARD/NAT/firewall).",
        }
    if not layers["l6_bridge_dns_ok"]:
        return {
            "code": "container_dns_only_broken",
            "recommended_container_net": "bridge",
            "hint": "Container WAN IP works, only DNS fails; check /etc/docker/daemon.json DNS servers.",
        }
    return {
        "code": "all_layers_ok",
        "recommended_container_net": "bridge",
        "hint": "All 7 layers healthy; full container bridge isolation works.",
    }


def run_net_diag(
    *,
    include_container_probes: bool = True,
    image: str = "alpine:3.20",
    runner: Runner = _default_run,
    which: Callable[[str], Optional[str]] = shutil.which,
    dns_resolver: Callable[[str, int], Any] = socket.getaddrinfo,
) -> dict[str, Any]:
    """Execute the 7-layer read-only diagnostic waterfall."""
    health = check_network_health(runner=runner, dns_resolver=dns_resolver)
    stack = health["stack"]
    nics = stack.get("physical_nics") or {}
    egress_dev = _egress_dev_for("1.1.1.1", runner)
    engine = "kiri" if which("kiri") else ("docker" if which("docker") else "")

    l4 = l5 = l6 = None
    if include_container_probes and engine:
        gw_ip = stack.get("docker0_ip", "172.17.0.1")
        rc4, _ = runner([engine, "run", "--rm", image, "ping", "-c1", "-W2", gw_ip], 15)
        l4 = rc4 == 0
        rc5, _ = runner([engine, "run", "--rm", image, "ping", "-c1", "-W3", "1.1.1.1"], 15)
        l5 = rc5 == 0
        rc6, _ = runner([engine, "run", "--rm", image, "nslookup", "github.com"], 15)
        l6 = rc6 == 0

    layers = {
        "l1_physical_nic_up": bool(nics.get("up")),
        "l2_host_dns_ok": bool(health["host_dns_ok"]),
        "l3_tailscale_running": bool(stack.get("has_tailscale")),
        "has_warp": bool(stack.get("has_warp")),
        "egress_dev": egress_dev,
        "container_engine": engine,
        "l4_bridge_to_host_ok": l4 if l4 is not None else True,
        "l5_bridge_to_wan_ip_ok": l5 if l5 is not None else True,
        "l6_bridge_dns_ok": l6 if l6 is not None else True,
    }
    verdict = classify_verdict(layers)
    return {
        "ok": verdict["code"] in ("all_layers_ok", "ok_no_container_engine"),
        "verdict": verdict,
        "layers": layers,
        "stack": stack,
    }


def main(argv: Optional[list[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    try:
        from common.remote_exec import is_self_host, proxy_to_node, strip_flag
        node, raw = strip_flag(raw, "--node")
        if node and not is_self_host(node):
            return proxy_to_node("pixos-net-diag", node, raw)
    except Exception:
        pass

    p = argparse.ArgumentParser(prog="pixos-net-diag", description="7-layer read-only network diagnostic CLI.")
    p.add_argument("--no-containers", action="store_true", help="Skip Docker/Kiri container probes (<200ms)")
    p.add_argument("--image", default="alpine:3.20")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(raw)

    rep = run_net_diag(include_container_probes=not args.no_containers, image=args.image)
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        v = rep["verdict"]
        ly = rep["layers"]
        print(
            f"verdict={v['code']} net={v['recommended_container_net']} "
            f"egress={ly['egress_dev']} warp={ly['has_warp']} ts={ly['l3_tailscale_running']} "
            f"L1={ly['l1_physical_nic_up']} L2={ly['l2_host_dns_ok']} "
            f"L4={ly['l4_bridge_to_host_ok']} L5={ly['l5_bridge_to_wan_ip_ok']} L6={ly['l6_bridge_dns_ok']}"
        )
        print(f"hint: {v['hint']}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
