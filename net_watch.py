"""Strictly read-only network stack detector & health watcher for PixOS (stdlib only).

NEVER mutates routes, iptables, WARP, Tailscale, or /etc/. Used by:
- `compute_bootstrap.py` to pick WARP-safe Docker DNS (resolved drop-in vs public DNS)
- `presence_signal.py` / `/healthz` / `pixelbar` to surface network health live
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

Runner = Callable[[list[str], int], tuple[int, str]]


def _default_run(cmd: list[str], timeout: int = 5) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return r.returncode, (r.stdout or r.stderr or "").strip()
    except Exception as exc:
        return 1, str(exc)

_VIRTUAL_IFACE_PREFIXES = (
    "lo", "docker", "br-", "veth", "tailscale", "cloudflarewarp", "wg", "virbr", "tun", "tap",
)


def detect_physical_nics(runner: Runner = _default_run) -> dict[str, Any]:
    """Read-only check of physical NICs (`en*`/`eth*`/`wl*`) to catch Wi-Fi driver drops."""
    rc, out = runner(["ip", "-o", "link", "show"], 3)
    present: list[str] = []
    up: list[str] = []
    if rc == 0 and out:
        for line in out.splitlines():
            m = re.match(r"^\d+:\s+([^:@]+)[@:].*?<([^>]*)>", line)
            if not m:
                continue
            iface = m.group(1).strip()
            flags = set(m.group(2).split(","))
            if iface.lower().startswith(_VIRTUAL_IFACE_PREFIXES):
                continue
            present.append(iface)
            if "LOWER_UP" in flags or ("UP" in flags and "NO-CARRIER" not in flags):
                up.append(iface)
    return {
        "present": present,
        "up": up,
        "wifi_present": [i for i in present if i.startswith("wl")],
    }


def _detect_docker0_ip(runner: Runner) -> str:
    rc, out = runner(["ip", "-4", "-o", "addr", "show", "docker0"], 3)
    if rc == 0:
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", out)
        if m:
            return m.group(1)
    return "172.17.0.1"


def detect_net_stack(
    *,
    runner: Runner = _default_run,
    stub_resolv: Path = Path("/run/systemd/resolve/stub-resolv.conf"),
) -> dict[str, Any]:
    """Inspect active VPN/mesh/resolver topology without modifying anything."""
    rc_warp, out_warp = runner(["ip", "link", "show", "CloudflareWARP"], 3)
    has_warp = rc_warp == 0 and "CloudflareWARP" in out_warp

    rc_ts, out_ts = runner(["tailscale", "status", "--json"], 4)
    has_tailscale = False
    ts_state = "absent"
    if rc_ts == 0 and out_ts:
        try:
            ts_data = json.loads(out_ts)
            ts_state = str(ts_data.get("BackendState", "unknown"))
            has_tailscale = ts_state == "Running"
        except Exception:
            ts_state = "parse_error"

    rc_res, out_res = runner(["systemctl", "is-active", "systemd-resolved"], 3)
    has_resolved = (rc_res == 0 and out_res.strip() == "active") or stub_resolv.is_file()
    docker0_ip = _detect_docker0_ip(runner)

    if has_warp or has_resolved:
        rec = {
            "mode": "resolved_dropin",
            "dns": [docker0_ip],
            "dropin_path": "/etc/systemd/resolved.conf.d/90-pixos-docker-dns.conf",
            "dropin_content": f"[Resolve]\nDNSStubListenerExtra={docker0_ip}\n",
            "reason": "warp_or_systemd_resolved_active",
        }
    else:
        rec = {
            "mode": "public_dns",
            "dns": ["1.1.1.1", "8.8.8.8"],
            "dropin_path": "",
            "dropin_content": "",
            "reason": "plain_linux_no_warp_no_resolved",
        }

    return {
        "has_warp": has_warp,
        "has_tailscale": has_tailscale,
        "tailscale_state": ts_state,
        "has_resolved": has_resolved,
        "docker0_ip": docker0_ip,
        "physical_nics": detect_physical_nics(runner),
        "recommended_docker_dns": rec,
    }


def check_network_health(
    *,
    runner: Runner = _default_run,
    dns_probe_host: str = "github.com",
    dns_resolver: Callable[[str, int], Any] = socket.getaddrinfo,
) -> dict[str, Any]:
    """Fast (<200ms) read-only health check for host DNS, Tailscale, and WARP."""
    stack = detect_net_stack(runner=runner)
    host_dns_ok = False
    dns_err = ""
    try:
        dns_resolver(dns_probe_host, 443)
        host_dns_ok = True
    except Exception as exc:
        dns_err = f"{type(exc).__name__}: {exc}"

    issues: list[str] = []
    if not host_dns_ok:
        issues.append(f"host_dns_failed ({dns_err})")
    nics = stack.get("physical_nics") or {}
    if not nics.get("present"):
        issues.append("no_physical_nic_present (possible wifi/kernel driver drop)")
    elif not nics.get("up"):
        issues.append("no_physical_nic_up")
    if stack["tailscale_state"] not in ("Running", "absent"):
        issues.append(f"tailscale_state={stack['tailscale_state']}")

    return {
        "ok": host_dns_ok and bool(nics.get("up")),
        "host_dns_ok": host_dns_ok,
        "stack": stack,
        "issues": issues,
    }


FLIGHT_RECORDER_PATH = Path("/tmp/pixos-net-flightrecorder.jsonl")
FLIGHT_RECORDER_KEEP = 200
_VIRTUAL_IFACE_SKIP = ("docker0", "br-", "tailscale0", "CloudflareWARP", "lo", "virbr", "tun", "tap", "wg")


def detect_tailnet_ip(runner: Runner = _default_run) -> Optional[str]:
    """Return local Tailscale IPv4 (100.x.y.z) if available; never 0.0.0.0."""
    rc, out = runner(["tailscale", "ip", "-4"], 5)
    if rc == 0 and out:
        first = out.splitlines()[0].strip()
        if re.match(r"^\d+\.\d+\.\d+\.\d+$", first) and first != "0.0.0.0":
            return first
    return None


def collect_node_beacon(*, runner: Runner = _default_run) -> dict[str, Any]:
    """Build a last-known-state beacon + append to the local flight recorder."""
    import time as _t
    health = check_network_health(runner=runner)
    stack = health.get("stack", {}) or {}
    nics = stack.get("physical_nics") or {}

    # RFC1918 LAN IPs, excluding virtual/overlay interfaces
    lan_ips: list[str] = []
    rc, out = runner(["ip", "-4", "-o", "addr", "show", "scope", "global"], 3)
    if rc == 0:
        for line in out.splitlines():
            m = re.search(r"^\d+:\s+([^:\s@]+).*?inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
            if not m:
                continue
            iface, addr = m.group(1), m.group(2)
            if iface.startswith(_VIRTUAL_IFACE_SKIP) or addr.startswith("100."):
                continue
            if addr.startswith(("192.168.", "10.", "172.16.", "172.17.", "172.18.", "172.19.",
                                "172.2", "172.30.", "172.31.")) or addr.startswith("172."):
                lan_ips.append(addr)

    default_gw = ""
    rc, out = runner(["ip", "route", "show", "default"], 3)
    if rc == 0:
        m = re.search(r"default via (\S+)", out)
        if m:
            default_gw = m.group(1)

    beacon = {
        "node": socket.gethostname(),
        "tailnet_ip": detect_tailnet_ip(runner=runner) or "",
        "lan_ips": sorted(set(lan_ips)),
        "default_gw": default_gw,
        "nics_up": list(nics.get("up") or []),
        "has_warp": bool(stack.get("has_warp")),
        "tailscale_state": str(stack.get("tailscale_state") or "unknown"),
        "host_dns_ok": bool(health.get("host_dns_ok")),
        "verdict": (health.get("issues") or ["ok"])[0] if health.get("issues") else "ok",
        "last_seen_at": round(_t.time(), 3),
    }
    try:
        with open(FLIGHT_RECORDER_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(beacon) + "\n")
        lines = FLIGHT_RECORDER_PATH.read_text(encoding="utf-8").splitlines()
        if len(lines) > FLIGHT_RECORDER_KEEP:
            FLIGHT_RECORDER_PATH.write_text("\n".join(lines[-FLIGHT_RECORDER_KEEP:]) + "\n", encoding="utf-8")
    except Exception:
        pass
    return beacon


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Read-only PixOS network topology & health watcher.")
    p.add_argument("--json", action="store_true", default=True)
    _ = p.parse_args(argv)
    rep = check_network_health()
    print(json.dumps(rep, indent=2))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
