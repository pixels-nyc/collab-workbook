"""Thin-client presence & workflow signal emitter + fleet consensus policy (stdlib only).

Laptop (`tp`) samples lightweight local cues (focused Wayland window, AC/battery,
idle/lock state) and posts them to `:8400/control/signal`. Always-on fleet nodes
read `/healthz` to concur on user presence, dynamic Colab idle teardown, battery
container offloading, and long-horizon `box` planning routes.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from colab.service_runner import no_proxy_opener

CODING_TOKENS = ("opencode", "pi", "tmux", "herdr", "orca", "nod", "nvim", "code", "alacritty", "kitty", "foot", "ghostty")
CREATIVE_TOKENS = ("blender", "photocraft", "artcraft", "inpaint", "comfy", "krita", "gimp", "inkscape", "godot", "kdenlive", "manga")


@dataclass
class UserSignal:
    host: str
    presence: str = "active"     # "active" | "idle" | "locked" | "away"
    workflow: str = "light"      # "light" | "coding" | "creative_heavy" | "planning"
    power: str = "ac"            # "ac" | "battery"
    focused_app: str = ""
    queue_depth: int = 0
    ttl_s: float = 300.0
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "presence": self.presence,
            "workflow": self.workflow,
            "power": self.power,
            "focused_app": self.focused_app,
            "queue_depth": self.queue_depth,
            "ttl_s": self.ttl_s,
            "updated_at": round(self.updated_at or time.time(), 3),
        }


def classify_workflow(focused_app: str, *, queue_depth: int = 0) -> str:
    low = (focused_app or "").lower()
    if queue_depth > 0 or any(tok in low for tok in CREATIVE_TOKENS):
        return "creative_heavy"
    if any(tok in low for tok in CODING_TOKENS):
        return "coding"
    return "light"


def evaluate_fleet_policy(signal: Optional[dict[str, Any]], *, now: Optional[float] = None) -> dict[str, Any]:
    """Compute fleet-wide consensus policy from the latest thin-client signal."""
    t = time.time() if now is None else now
    if not signal:
        return {
            "effective_presence": "away",
            "stale": True,
            "effective_idle_down_s": 180.0,
            "offload_containers": False,
            "preferred_llm_lane": "free_api",
            "long_horizon_planner": "box_mcp",
        }

    age = max(0.0, t - float(signal.get("updated_at", 0.0)))
    stale = age > float(signal.get("ttl_s", 300.0))
    presence = "away" if stale else str(signal.get("presence", "active"))
    workflow = str(signal.get("workflow", "light"))
    power = str(signal.get("power", "ac"))

    if presence in ("locked", "away"):
        idle_s = 180.0
    elif presence == "idle":
        idle_s = 420.0
    elif workflow in ("coding", "creative_heavy"):
        idle_s = 1800.0
    else:
        idle_s = 600.0

    return {
        "effective_presence": presence,
        "stale": stale,
        "signal_age_s": round(age, 1),
        "effective_idle_down_s": idle_s,
        "offload_containers": power == "battery",
        "preferred_llm_lane": "colab_interactive" if (presence == "active" and workflow == "coding") else "free_api",
        "long_horizon_planner": "box_mcp",
    }


def _detect_power() -> str:
    ps = Path("/sys/class/power_supply")
    if not ps.is_dir():
        return "ac"
    for online in ps.glob("*/online"):
        try:
            if online.read_text(encoding="utf-8").strip() == "1":
                return "ac"
        except Exception:
            pass
    return "battery" if any(ps.glob("BAT*")) else "ac"


def _detect_focused_app() -> str:
    try:
        r = subprocess.run(["niri", "msg", "-j", "focused-window"], capture_output=True, text=True, timeout=2, check=False)
        if r.returncode == 0 and r.stdout.strip():
            w = json.loads(r.stdout)
            return str(w.get("app_id") or w.get("title") or "")
    except Exception:
        pass
    return ""


def sample_local_signal(*, presence: str = "active", queue_depth: int = 0) -> UserSignal:
    app = _detect_focused_app()
    return UserSignal(
        host=socket.gethostname(),
        presence=presence,
        workflow=classify_workflow(app, queue_depth=queue_depth),
        power=_detect_power(),
        focused_app=app,
        queue_depth=queue_depth,
        updated_at=time.time(),
    )


def emit_signal(signal: UserSignal, *, gateway_url: str = "http://127.0.0.1:8400", auth_token: str = "") -> dict[str, Any]:
    headers = {"Content-Type": "application/json"}
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    req = urllib.request.Request(
        f"{gateway_url.rstrip('/')}/control/signal",
        data=json.dumps(signal.to_dict()).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with no_proxy_opener().open(req, timeout=3.0) as r:
        return json.loads(r.read().decode("utf-8"))


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Emit thin-client presence & workflow cue to PixOS gateway.")
    p.add_argument("--gateway", default=os.environ.get("PIXOS_GATEWAY_URL", "http://127.0.0.1:8400"))
    p.add_argument("--presence", default="active", choices=["active", "idle", "locked", "away"])
    p.add_argument("--queue-depth", type=int, default=0)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)

    sig = sample_local_signal(presence=args.presence, queue_depth=args.queue_depth)
    if args.dry_run:
        print(json.dumps({"signal": sig.to_dict(), "policy": evaluate_fleet_policy(sig.to_dict())}, indent=2))
        return 0
    resp = emit_signal(sig, gateway_url=args.gateway, auth_token=os.environ.get("PIXOS_GATEWAY_TOKEN", ""))
    print(json.dumps(resp, indent=2))
    # Best-effort black-box beacon on the same tick (zero extra timers)
    try:
        from compute.net_watch import collect_node_beacon
        beacon = collect_node_beacon()
        req = urllib.request.Request(
            f"{args.gateway.rstrip('/')}/control/beacon",
            data=json.dumps(beacon).encode("utf-8"),
            headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {os.environ['PIXOS_GATEWAY_TOKEN']}"} if os.environ.get("PIXOS_GATEWAY_TOKEN") else {})},
            method="POST",
        )
        with no_proxy_opener().open(req, timeout=3.0):
            pass
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
