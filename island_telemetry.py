"""Dynamic Island telemetry publisher for PixOS AI workloads (100% stdlib).

Publishes structured AI-type + phase + batch progress updates to the pixelbar
Wayland IPC socket and mirrors the latest state atomically to a JSON file for
the GTK4 capsule popover.
"""
from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

_REPO_CFG = Path(__file__).resolve().parents[3] / "config" / "schemas" / "island-telemetry.json"
_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"
_DEFAULT_STATE_FILE = Path("/tmp/pixos-island-state.json")


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_island_config(
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_cfg: Path = _REPO_CFG,
) -> dict[str, Any]:
    base = _read_json(repo_cfg)
    user = _read_json(pix_dir / "island-telemetry.json")
    ai_types = dict(base.get("ai_types", {}))
    ai_types.update(user.get("ai_types", {}))
    phases = dict(base.get("phases", {}))
    phases.update(user.get("phases", {}))
    return {
        "priority": int(user.get("priority", base.get("priority", 95))),
        "min_emit_interval_s": float(user.get("min_emit_interval_s", base.get("min_emit_interval_s", 5.0))),
        "ai_types": ai_types,
        "phases": phases,
    }


def _fmt_elapsed(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    return f"{s // 60}m {s % 60:02d}s"


def default_pixelbar_socket() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return Path(runtime) / "pixelbar-wayland-head0.sock"


@dataclass
class IslandEvent:
    job_id: str
    ai_type: str
    phase: str
    model: str = ""
    batch_index: Optional[int] = None
    batch_total: Optional[int] = None
    detail: str = ""
    elapsed_s: float = 0.0


class IslandPublisher:
    """Rate-limited, deduped publisher for pixelbar Dynamic Island."""

    def __init__(
        self,
        *,
        socket_path: Optional[Path] = None,
        state_file: Path = _DEFAULT_STATE_FILE,
        pix_dir: Path = _DEFAULT_PIX_DIR,
        repo_cfg: Path = _REPO_CFG,
    ):
        self.socket_path = socket_path or default_pixelbar_socket()
        self.state_file = state_file
        self.cfg = load_island_config(pix_dir=pix_dir, repo_cfg=repo_cfg)
        self._last_key: Optional[tuple] = None
        self._last_emit_t: float = 0.0

    def format_payload(self, ev: IslandEvent) -> dict[str, Any]:
        ai = self.cfg["ai_types"].get(ev.ai_type, {"label": ev.ai_type.upper(), "icon": "•", "accent": "#7aa2f7"})
        ph = self.cfg["phases"].get(ev.phase, {"label": ev.phase, "tone": "info"})

        stage = ph["label"]
        if ev.batch_index is not None and ev.batch_total:
            stage = f"batch {ev.batch_index}/{ev.batch_total}"

        short_model = ev.model.split("/")[-1] if ev.model else ""
        parts = [f"{ai['icon']} {ai['label']}", stage]
        if short_model:
            parts.append(short_model)
        if ev.elapsed_s > 0 and ev.phase not in ("ready", "passed", "failed"):
            parts.append(f"({_fmt_elapsed(ev.elapsed_s)})")
        text = " · ".join(parts)

        return {
            "id": f"pixos-ai-{ev.job_id}",
            "priority": self.cfg["priority"],
            "ai_type": ev.ai_type,
            "phase": ev.phase,
            "tone": ph["tone"],
            "accent": ai["accent"],
            "text": text,
            "detail": ev.detail or short_model,
            "batch": {"index": ev.batch_index, "total": ev.batch_total} if ev.batch_total else None,
            "elapsed_s": round(ev.elapsed_s, 1),
            "updated_at": round(time.time(), 3),
        }

    def publish(self, ev: IslandEvent, *, force: bool = False) -> Optional[dict[str, Any]]:
        key = (ev.job_id, ev.ai_type, ev.phase, ev.batch_index, ev.batch_total, ev.model, ev.detail)
        now = time.monotonic()
        if not force and key == self._last_key and (now - self._last_emit_t) < self.cfg["min_emit_interval_s"]:
            return None

        payload = self.format_payload(ev)
        self._last_key = key
        self._last_emit_t = now

        # Mirror atomically for capsule popover + diagnostics
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)

        # Best-effort Unix socket push to pixelbar
        if self.socket_path.exists():
            try:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                    sock.settimeout(1.0)
                    sock.connect(str(self.socket_path))
                    sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            except Exception:
                pass
        return payload
