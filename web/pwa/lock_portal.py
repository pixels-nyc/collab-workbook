"""Mobile QR Lock Portal HTTP handlers for PiX OS PWA (port 7681).

Provides stateless/injectable HTTP dispatch functions (`handle_get`, `handle_post`)
ready to mount into `web/pwa/app.py` (`BaseHTTPRequestHandler`) for:
- `GET /lock-qr`: mobile-first dark PWA UI
- `GET /api/lock-qr/state`: nonce validation, BT keyring, passkey count, media, tmux
- `GET /api/lock-qr/tmux-sessions`: tmux session listing
- `POST /api/lock-qr/confirm-unlock`: BT keyring + single-use nonce unlock
- `POST /api/lock-qr/passkey/begin` & `/verify`: WebAuthn passkey unlock
- `POST /api/lock-qr/passkey/register/begin` & `/register/finish`: phone passkey enrollment
- `POST /api/lock-qr/media`: lockscreen-safe media & volume controls
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable
import urllib.error
import urllib.request
from urllib.parse import quote, unquote

PWA_DIR = Path(__file__).resolve().parent
HTML_PATH = PWA_DIR / "lock_portal.html"
CLI_SRC_DIR = PWA_DIR.parent.parent / "cli" / "src"

if CLI_SRC_DIR.is_dir() and str(CLI_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_SRC_DIR))

try:
    from lock import mobile_auth as _default_mobile_auth
except ImportError:
    _default_mobile_auth = None

try:
    from lock import power_state as _default_power_state
except ImportError:
    _default_power_state = None

try:
    from lock import qr_surface as _default_qr_surface
except ImportError:
    _default_qr_surface = None

try:
    from lock import state_monitor as _default_state_monitor
except ImportError:
    _default_state_monitor = None

try:
    from local import hub as _default_local_hub
except ImportError:
    _default_local_hub = None

try:
    from lock import tailnet_auth as _default_tailnet_auth
except ImportError:
    _default_tailnet_auth = None


_STATE_CACHE_TTL_SECS = 3.0
_STATE_CACHE_LOCK = threading.Lock()
_STATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_HEAD_THUMB_CACHE_TTL_SECS = 10.0
_HEAD_THUMB_CACHE_LOCK = threading.Lock()
_HEAD_THUMB_CACHE: dict[str, dict[str, Any]] = {}
_HEAD_SLOT_RE = re.compile(r"^(?:headless-|slot-|head-|wayland-nori-)(\d+)$", re.IGNORECASE)
_TMUX_SOCKETS = ("default", "aaa", "agy", "lte")


MEDIA_COMMANDS: dict[str, list[str]] = {
    "play-pause": ["playerctl", "play-pause"],
    "next": ["playerctl", "next"],
    "previous": ["playerctl", "previous"],
    "vol-up": ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%+"],
    "vol-down": ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%-"],
    "mute": ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"],
}


def _json_response(status: int, payload: dict[str, Any]) -> tuple[int, str, bytes]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return status, "application/json; charset=utf-8", body


def _get_auth(auth_mod: Any = None) -> Any:
    return auth_mod if auth_mod is not None else _default_mobile_auth


def _get_power(power_mod: Any = None) -> Any:
    return power_mod if power_mod is not None else _default_power_state


def _get_state_monitor(state_mod: Any = None) -> Any:
    return state_mod if state_mod is not None else _default_state_monitor


def _get_tailnet_auth(tailnet_mod: Any = None) -> Any:
    return tailnet_mod if tailnet_mod is not None else _default_tailnet_auth


def _resolve_peer_trust(client_ip: str = "", tailnet_mod: Any = None) -> dict[str, Any]:
    """Resolve Tailnet/loopback peer trust for `client_ip`, defaulting to untrusted."""
    ip = str(client_ip or "").strip()
    default: dict[str, Any] = {
        "trusted": False,
        "source": "untrusted",
        "peer_name": "",
        "ip": ip,
        "unlock_policy": "step_up",
        "reason": "no_client_ip" if not ip else "tailnet_auth_unavailable",
    }
    if not ip:
        return default
    tmod = _get_tailnet_auth(tailnet_mod)
    if tmod is None:
        return default
    resolve_fn = getattr(tmod, "resolve_tailnet_peer", None)
    if not callable(resolve_fn):
        return default
    try:
        res = resolve_fn(ip)
        if isinstance(res, dict):
            return {
                "trusted": bool(res.get("trusted", False)),
                "source": str(res.get("source") or "untrusted"),
                "peer_name": str(res.get("peer_name") or ""),
                "ip": str(res.get("ip") or ip),
                "unlock_policy": str(res.get("unlock_policy") or "step_up"),
                "reason": str(res.get("reason") or ""),
            }
    except Exception:
        pass
    return {**default, "reason": "resolve_error"}


def _header_get(headers: dict | None, name: str, default: str = "") -> str:
    if not headers:
        return default
    target = name.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v)
    return default


def _extract_rp_id(headers: dict | None, body: dict | None = None) -> str:
    if body and body.get("rp_id"):
        return str(body["rp_id"]).strip()
    host = _header_get(headers, "Host").strip()
    if host:
        # Strip port if present (handle IPv6 [::1]:7681 or host:7681)
        if host.startswith("[") and "]" in host:
            return host[1:host.index("]")]
        return host.split(":", 1)[0]
    return "localhost"


def _extract_query_nonce(query: dict[str, list[str]] | None) -> str:
    if not query:
        return ""
    vals = query.get("t") or query.get("nonce") or []
    return str(vals[0]).strip() if vals else ""


def _extract_hub_cookie(headers: dict | None) -> str:
    """Extract Hub session token from `Cookie: pixos_hub_token=...` or `Authorization: Bearer ...`."""
    cookie_hdr = _header_get(headers, "Cookie")
    if cookie_hdr:
        for part in cookie_hdr.split(";"):
            name, sep, val = part.strip().partition("=")
            if sep and name.strip() == "pixos_hub_token":
                decoded = unquote(val.strip().strip('"'))
                if decoded:
                    return decoded
    auth_hdr = _header_get(headers, "Authorization").strip()
    if auth_hdr.lower().startswith("bearer "):
        tok = auth_hdr[7:].strip()
        if tok:
            return tok
    return ""


def _is_trusted_hub_session(headers: dict | None, hub_token: str | None = None) -> bool:
    """Return True if `hub_token` or extracted Hub cookie resolves to a valid Hub tenant."""
    tok = (hub_token or "").strip() if hub_token is not None else ""
    if not tok:
        tok = _extract_hub_cookie(headers)
    if not tok or _default_local_hub is None:
        return False
    try:
        return bool(_default_local_hub.resolve_tenant_by_token(tok))
    except Exception:
        return False


def _is_control_authorized(
    auth: Any,
    nonce: str,
    headers: dict | None,
    *,
    client_ip: str = "",
    tailnet_mod: Any = None,
) -> bool:
    """Return True if the request carries a valid QR nonce, a trusted Hub session, or a trusted Tailnet/loopback peer."""
    if nonce and auth.validate_qr_challenge(nonce) is not None:
        return True
    if _is_trusted_hub_session(headers):
        return True
    return bool(_resolve_peer_trust(client_ip, tailnet_mod).get("trusted"))


def _issue_post_unlock_nonce(auth: Any, mode: str = "portals") -> dict[str, Any]:
    """Issue a fresh post-unlock nonce so subsequent control calls stay authorized."""
    issue_fn = getattr(auth, "issue_qr_challenge", None)
    if not callable(issue_fn):
        return {}
    try:
        ch = issue_fn(mode)
        if not isinstance(ch, dict) or not ch.get("nonce"):
            return {}
        raw_exp = ch.get("expires_at")
        exp_at: float | None = None
        ttl_rem: float | None = None
        if raw_exp is not None:
            try:
                exp_at = float(raw_exp)
                ttl_rem = max(0.0, round(exp_at - time.time(), 1))
            except (TypeError, ValueError):
                exp_at = None
                ttl_rem = None
        return {
            "next_nonce": ch["nonce"],
            "next_expires_at": exp_at if exp_at is not None else raw_exp,
            "next_ttl_remaining": ttl_rem,
        }
    except Exception:
        return {}


def _safe_run(run_fn: Callable[..., Any] | None, cmd: list[str], timeout: int | float = 3) -> subprocess.CompletedProcess | Any | None:
    runner = run_fn or subprocess.run
    try:
        return runner(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def _parse_json_stdout(res: Any) -> Any:
    if res is None or getattr(res, "returncode", 1) != 0:
        return None
    raw = (getattr(res, "stdout", "") or "").strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return None


def _parse_head_slot(head_id: str) -> int | None:
    if _default_state_monitor is not None and hasattr(_default_state_monitor, "parse_head_slot"):
        return _default_state_monitor.parse_head_slot(head_id)
    raw = str(head_id or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    m = _HEAD_SLOT_RE.match(raw)
    if m:
        return int(m.group(1))
    if raw.lower() in ("wayland-1", "host", "primary", "edp-1"):
        return 0
    return None


def _encode_thumb_jpeg(raw_bytes: bytes, max_dim: int = 480) -> tuple[str, bytes] | None:
    if not raw_bytes:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            elif img.mode == "L":
                img = img.convert("RGB")
            img.thumbnail((max_dim, max_dim))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=75, optimize=True)
            return "image/jpeg", buf.getvalue()
    except Exception:
        if raw_bytes[:4] == b"\x89PNG":
            return "image/png", raw_bytes
        if raw_bytes[:3] == b"\xff\xd8\xff":
            return "image/jpeg", raw_bytes
        if raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
            return "image/webp", raw_bytes
        return None


def get_head_thumbnail(
    head_id: str,
    *,
    run_fn: Callable[..., Any] | None = None,
    thumb_dir: Path | None = None,
    refresh: bool = False,
) -> tuple[int, str, bytes]:
    """Capture or return a cached <=480px JPEG/WebP thumbnail for `head_id`."""
    hid = str(head_id or "").strip()
    if not hid:
        return _json_response(400, {"ok": False, "error": "missing head"})

    use_cache = run_fn is None and thumb_dir is None and not refresh
    if use_cache:
        with _HEAD_THUMB_CACHE_LOCK:
            cached = _HEAD_THUMB_CACHE.get(hid)
            if cached and (time.monotonic() - float(cached["ts"])) < _HEAD_THUMB_CACHE_TTL_SECS:
                return int(cached["status"]), str(cached["ctype"]), bytes(cached["data"])

    slot = _parse_head_slot(hid)
    if slot is None:
        resp = _json_response(404, {"ok": False, "error": "thumbnail unavailable", "head": hid})
        if use_cache:
            with _HEAD_THUMB_CACHE_LOCK:
                _HEAD_THUMB_CACHE[hid] = {
                    "ts": time.monotonic(),
                    "status": resp[0],
                    "ctype": resp[1],
                    "data": resp[2],
                }
        return resp

    res = _safe_run(run_fn, ["atop", "thumbs", "--slots", str(slot)], timeout=1.4)
    parsed = _parse_json_stdout(res)
    captured_ok = False
    if isinstance(parsed, dict) and isinstance(parsed.get("captured"), list):
        captured_ok = slot in parsed["captured"] or str(slot) in [str(x) for x in parsed["captured"]]
    elif res is not None and getattr(res, "returncode", 1) == 0 and run_fn is not None:
        captured_ok = True

    base_dir = Path(thumb_dir) if thumb_dir is not None else (Path.home() / ".cache" / "nori-thumbs")
    thumb_path = base_dir / f"slot_local_{slot}.png"

    encoded: tuple[str, bytes] | None = None
    if captured_ok and thumb_path.is_file():
        try:
            encoded = _encode_thumb_jpeg(thumb_path.read_bytes())
        except OSError:
            encoded = None

    if encoded is not None:
        resp = (200, encoded[0], encoded[1])
    else:
        resp = _json_response(404, {"ok": False, "error": "thumbnail unavailable", "head": hid})

    if use_cache:
        with _HEAD_THUMB_CACHE_LOCK:
            _HEAD_THUMB_CACHE[hid] = {
                "ts": time.monotonic(),
                "status": resp[0],
                "ctype": resp[1],
                "data": resp[2],
            }
    return resp


def steer_head(
    head_id: str,
    action: str,
    *,
    note: str = "",
    run_fn: Callable[..., Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Invoke `atop steer` / `atop force-input` / `atop prewarm` for a head."""
    hid = str(head_id or "").strip()
    act = str(action or "").strip().lower()
    if not hid:
        return 400, {"ok": False, "error": "missing head"}
    if act not in ("pause", "yield", "force-input", "prewarm", "freeze"):
        return 400, {"ok": False, "error": f"invalid action: {act}" if act else "missing action"}

    slot = _parse_head_slot(hid)
    target_slot = str(slot) if slot is not None else hid

    if act in ("pause", "yield"):
        cmd = ["atop", "steer", act, target_slot, "--json"]
        if note:
            cmd.extend(["--note", str(note)])
    elif act == "force-input":
        cmd = ["atop", "force-input", "--slot", target_slot] if target_slot.isdigit() else ["atop", "force-input"]
    elif act == "prewarm":
        cmd = ["atop", "prewarm", "--slot", target_slot]
    else:  # freeze
        cmd = ["atop", "prewarm", "--slot", target_slot, "--rollback"]

    res = _safe_run(run_fn, cmd, timeout=4)
    if res is None:
        return 503, {"ok": False, "head": hid, "slot": target_slot, "action": act, "error": "atop unavailable"}

    stdout = (getattr(res, "stdout", "") or "").strip()
    stderr = (getattr(res, "stderr", "") or "").strip()
    rc = getattr(res, "returncode", 1)
    parsed = _parse_json_stdout(res)
    result_val: Any = parsed if parsed is not None else stdout
    if rc != 0:
        return 400, {
            "ok": False,
            "head": hid,
            "slot": target_slot,
            "action": act,
            "error": stderr or stdout or f"atop exited with code {rc}",
            "result": result_val,
        }
    return 200, {
        "ok": True,
        "head": hid,
        "slot": target_slot,
        "action": act,
        "result": result_val,
    }


def get_superwhisper_status(*, run_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Query `superwhisper` CLI status, models, general config, and last dictation."""
    cmds = {
        "status": ["superwhisper", "status"],
        "models": ["superwhisper", "models", "show"],
        "general": ["superwhisper", "general", "show"],
        "read": ["superwhisper", "read"],
    }
    raw_results: dict[str, Any] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = {k: pool.submit(_safe_run, run_fn, cmd, 2) for k, cmd in cmds.items()}
        for k, fut in futs.items():
            try:
                raw_results[k] = _parse_json_stdout(fut.result())
            except Exception:
                raw_results[k] = None

    status_j = raw_results.get("status") if isinstance(raw_results.get("status"), dict) else {}
    models_j = raw_results.get("models") if isinstance(raw_results.get("models"), dict) else {}
    general_j = raw_results.get("general") if isinstance(raw_results.get("general"), dict) else {}
    read_j = raw_results.get("read") if isinstance(raw_results.get("read"), dict) else {}

    available = bool(status_j or models_j or general_j)
    if not available:
        return {
            "ok": True,
            "available": False,
            "phase": "unavailable",
            "mode": None,
            "tone": None,
            "language": None,
            "last_dictation": "",
            "tones": [],
        }

    phase = status_j.get("phase")
    if not phase:
        phase = "sleeping" if status_j.get("idle_sleeping") else "idle"

    active_model = models_j.get("active")
    mode = None
    if isinstance(active_model, dict):
        mode = active_model.get("mode") or active_model.get("voiceModelID") or active_model.get("id")
    elif isinstance(active_model, str):
        mode = active_model
    if not mode:
        mode = models_j.get("mode") or models_j.get("activeMode")

    cfg = general_j.get("config") if isinstance(general_j.get("config"), dict) else {}
    tone = cfg.get("tone") or general_j.get("tone")
    language = cfg.get("language") or general_j.get("language")
    opts = general_j.get("options") if isinstance(general_j.get("options"), dict) else {}
    tones = opts.get("tones") if isinstance(opts.get("tones"), list) else []

    last_dictation = ""
    if read_j:
        last_dictation = str(read_j.get("text") or read_j.get("inserted_text") or "")
    elif isinstance(status_j.get("last"), dict):
        last_dictation = str(status_j["last"].get("text") or status_j["last"].get("inserted_text") or "")

    return {
        "ok": True,
        "available": True,
        "phase": str(phase),
        "mode": mode,
        "tone": tone,
        "language": language,
        "last_dictation": last_dictation,
        "tones": tones,
    }


def control_superwhisper(
    action: str,
    value: str = "",
    *,
    run_fn: Callable[..., Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Execute `superwhisper` control actions (`select_mode`, `set_tone`, `read`)."""
    act = str(action or "").strip().lower()
    val = str(value or "").strip()
    if act not in ("select_mode", "set_tone", "read"):
        return 400, {"ok": False, "error": f"invalid action: {act}" if act else "missing action"}

    if act == "select_mode":
        if not val:
            return 400, {"ok": False, "error": "missing value for select_mode"}
        cmd = ["superwhisper", "models", "select", val]
    elif act == "set_tone":
        if not val:
            return 400, {"ok": False, "error": "missing value for set_tone"}
        cmd = ["superwhisper", "general", "set", "tone", json.dumps(val)]
    else:
        cmd = ["superwhisper", "read"]

    res = _safe_run(run_fn, cmd, timeout=3)
    if res is None:
        return 503, {"ok": False, "available": False, "action": act, "error": "superwhisper unavailable"}

    rc = getattr(res, "returncode", 1)
    stdout = (getattr(res, "stdout", "") or "").strip()
    stderr = (getattr(res, "stderr", "") or "").strip()
    if rc != 0:
        return 400, {
            "ok": False,
            "available": True,
            "action": act,
            "error": stderr or stdout or f"superwhisper exited with code {rc}",
        }

    parsed = _parse_json_stdout(res)
    payload: dict[str, Any] = {
        "ok": True,
        "available": True,
        "action": act,
        "result": parsed if parsed is not None else stdout,
    }
    if val:
        payload["value"] = val
    if act == "read" and isinstance(parsed, dict):
        payload["last_dictation"] = str(parsed.get("text") or parsed.get("inserted_text") or "")
    return 200, payload


def get_media_status(run_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Query current MPRIS media metadata and PipeWire default sink volume."""
    status = "Stopped"
    artist = ""
    title = ""

    res = _safe_run(
        run_fn,
        ["playerctl", "metadata", "--format", "{{status}}\t{{artist}}\t{{title}}"],
    )
    if res is not None and getattr(res, "returncode", 1) == 0:
        line = (getattr(res, "stdout", "") or "").strip().splitlines()
        if line:
            parts = line[0].split("\t", 2)
            if len(parts) >= 1 and parts[0].strip():
                status = parts[0].strip()
            if len(parts) >= 2:
                artist = parts[1].strip()
            if len(parts) >= 3:
                title = parts[2].strip()

    volume: float | None = None
    volume_pct: int | None = None
    muted = False

    vol_res = _safe_run(run_fn, ["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"])
    if vol_res is not None and getattr(vol_res, "returncode", 1) == 0:
        out = (getattr(vol_res, "stdout", "") or "").strip()
        muted = "[MUTED]" in out
        # Format: "Volume: 0.45" or "Volume: 0.45 [MUTED]"
        for token in out.split():
            try:
                val = float(token)
                volume = round(val, 4)
                volume_pct = round(val * 100)
                break
            except ValueError:
                continue

    return {
        "status": status,
        "artist": artist,
        "title": title,
        "playing": status.lower() == "playing",
        "volume": volume,
        "volume_pct": volume_pct,
        "muted": muted,
    }


def control_media(action: str, run_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Execute a lockscreen-safe media/volume control action and return updated status."""
    cmd = MEDIA_COMMANDS.get(action)
    if cmd is None:
        return {
            "ok": False,
            "action": action,
            "error": f"unsupported media action: {action}",
            "media": get_media_status(run_fn=run_fn),
        }

    res = _safe_run(run_fn, cmd)
    ok = res is not None and getattr(res, "returncode", 1) == 0
    payload: dict[str, Any] = {
        "ok": ok,
        "action": action,
        "media": get_media_status(run_fn=run_fn),
    }
    if not ok:
        stderr = (getattr(res, "stderr", "") or "").strip() if res is not None else "command failed"
        payload["error"] = stderr or "media command failed"
    return payload


def _short_hostname() -> str:
    try:
        raw = (socket.gethostname() or "local").strip()
    except OSError:
        raw = "local"
    return raw.split(".")[0].lower() or "local"


def _query_param(query: dict[str, list[str]] | None, key: str, default: str = "") -> str:
    if not query:
        return default
    vals = query.get(key) or []
    return str(vals[0]).strip() if vals else default


def _parse_tmux_sessions(stdout: str, socket_name: str | None = None) -> list[dict[str, Any]]:
    sessions: list[dict[str, Any]] = []
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("\t")
        name = parts[0].strip()
        if not name:
            continue
        try:
            windows = int(parts[1]) if len(parts) > 1 else 1
        except ValueError:
            windows = 1
        attached = (parts[2].strip() != "0") if len(parts) > 2 else False
        entry: dict[str, Any] = {
            "name": name,
            "windows": windows,
            "attached": attached,
        }
        if socket_name is not None:
            entry = {"socket": socket_name, **entry}
        sessions.append(entry)
    return sessions


def list_tmux_sessions(run_fn: Callable[..., Any] | None = None) -> list[dict[str, Any]]:
    """List active tmux sessions with name, window count, and attached state."""
    res = _safe_run(
        run_fn,
        ["tmux", "list-sessions", "-F", "#{session_name}\t#{session_windows}\t#{session_attached}"],
    )
    if res is None or getattr(res, "returncode", 1) != 0:
        return []
    return _parse_tmux_sessions(getattr(res, "stdout", "") or "")


def list_all_tmux_sessions(run_fn: Callable[..., Any] | None = None) -> list[dict[str, Any]]:
    """List active tmux sessions across standard PiX OS sockets (default, aaa, agy, lte)."""
    fmt = "#{session_name}\t#{session_windows}\t#{session_attached}"
    all_sessions: list[dict[str, Any]] = []
    for sock in _TMUX_SOCKETS:
        cmd = (
            ["tmux", "list-sessions", "-F", fmt]
            if sock == "default"
            else ["tmux", "-L", sock, "list-sessions", "-F", fmt]
        )
        res = _safe_run(run_fn, cmd)
        if res is None or getattr(res, "returncode", 1) != 0:
            continue
        all_sessions.extend(_parse_tmux_sessions(getattr(res, "stdout", "") or "", socket_name=sock))
    return all_sessions


def list_pixos_portals() -> dict[str, Any]:
    """Return core PiX OS portal shortcuts and registered tailnet node services."""
    host = _short_hostname()
    core = [
        {"name": "Tailnet Hub", "path": "/hub/", "type": "core", "description": "Multi-mesh fleet & service hub"},
        {"name": "SysControl PWA", "path": "/", "type": "core", "description": "Terminal, files & system control"},
        {"name": "Waypipe Mobile Hub", "path": f"/tailnet/{host}/decentralized/#waypipe", "type": "core", "description": "Stream GUI apps to phone (noVNC + WebRTC)"},
        {"name": "SysControl Web", "path": f"/tailnet/{host}/7683/", "type": "core", "description": "Desktop Waypipe dashboard & REST API"},
        {"name": "Agent Bus & Swarms", "path": "/?view=bus", "type": "core", "description": "Live agent message bus & swarms"},
        {"name": "Transcripts", "path": "/?view=transcripts", "type": "core", "description": "Agent session transcripts"},
    ]
    services: list[dict[str, Any]] = []
    if _default_local_hub is not None:
        try:
            hub_state = _default_local_hub.collect_hub_state(refresh_fleet=False)
            for node in hub_state.get("nodes") or []:
                if not isinstance(node, dict):
                    continue
                node_name = str(node.get("hostname") or "").strip()
                node_online = bool(node.get("online"))
                for svc in node.get("services") or []:
                    if not isinstance(svc, dict):
                        continue
                    svc_name = str(svc.get("name") or svc.get("app") or "").strip()
                    if not svc_name:
                        continue
                    tailnet_path = str(
                        svc.get("tailnet_path") or (f"/tailnet/{node_name}/{svc_name}/" if node_name else "/")
                    )
                    services.append({
                        "name": svc_name,
                        "node": node_name,
                        "tailnet_path": tailnet_path,
                        "online": bool(svc.get("online", node_online)),
                        "type": str(svc.get("type") or "proxy"),
                        "description": str(svc.get("description") or ""),
                    })
        except Exception:
            pass
    return {"core": core, "services": services}


_WAYPIPE_DEFAULT_APPS = ["firefox", "alacritty", "code", "thunar", "ghostty"]


def _waypipe_http(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    http_fn: Callable[..., Any] | None = None,
    timeout: float = 2.5,
) -> dict[str, Any]:
    """Perform a short-timeout JSON HTTP call for local Waypipe services."""
    if http_fn is not None:
        try:
            res = http_fn(method, url, payload)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if isinstance(res, dict):
            return res
        if isinstance(res, list):
            return {"ok": True, "items": res}
        return {"ok": True, "result": res}

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return {"ok": True}
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
            if isinstance(parsed, list):
                return {"ok": True, "items": parsed}
            return {"ok": True, "result": parsed}
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
            if err_body:
                parsed = json.loads(err_body)
                if isinstance(parsed, dict):
                    parsed.setdefault("ok", False)
                    return parsed
        except Exception:
            pass
        return {"ok": False, "error": f"HTTP {exc.code}: {exc.reason}"}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": str(exc)}


def _extract_list(res: dict[str, Any], key: str) -> list[Any]:
    val = res.get(key)
    if isinstance(val, list):
        return val
    items = res.get("items")
    if isinstance(items, list):
        return items
    return []


def _waypipe_res_ok(res: dict[str, Any]) -> bool:
    if "ok" in res:
        return bool(res["ok"])
    return "error" not in res


def _waypipe_stream_url(host: str, token: str = "", view_only: bool = False, kind: str = "waypipe") -> str:
    """Build the direct Waypipe/VNC stream viewer URL for a session token."""
    tok = str(token or "").strip()
    if tok:
        q_tok = urllib.parse.quote(tok, safe="")
        k = str(kind or "waypipe").strip() or "waypipe"
        q_kind = urllib.parse.quote(k, safe="")
        suffix = "&view_only=1" if view_only else ""
        return f"/tailnet/{host}/decentralized/vnc?token={q_tok}&kind={q_kind}{suffix}"
    return f"/tailnet/{host}/decentralized/#waypipe"


def get_waypipe_status(http_fn: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Return active phone/desktop Waypipe sessions and quick-launch app list."""
    host = _short_hostname()
    phone_res = _waypipe_http("GET", "http://127.0.0.1:7690/api/waypipe/sessions", http_fn=http_fn)
    desktop_res = _waypipe_http("GET", "http://127.0.0.1:7683/api/waypipe/sessions", http_fn=http_fn)
    apps_res = _waypipe_http("GET", "http://127.0.0.1:7683/api/waypipe/apps", http_fn=http_fn)

    phone_sessions = []
    for item in _extract_list(phone_res, "sessions"):
        if isinstance(item, dict):
            enriched = dict(item)
            enriched.setdefault("stream_url", _waypipe_stream_url(host, str(enriched.get("token") or "")))
            phone_sessions.append(enriched)
        else:
            phone_sessions.append(item)

    desktop_sessions = []
    desktop_url = f"/tailnet/{host}/7683/"
    for item in _extract_list(desktop_res, "sessions"):
        if isinstance(item, dict):
            enriched = dict(item)
            enriched.setdefault("stream_url", desktop_url)
            desktop_sessions.append(enriched)
        else:
            desktop_sessions.append(item)

    apps = _extract_list(apps_res, "apps") or list(_WAYPIPE_DEFAULT_APPS)

    return {
        "ok": True,
        "phone_sessions": phone_sessions,
        "desktop_sessions": desktop_sessions,
        "apps": apps,
        "stream_path": f"/tailnet/{host}/decentralized/#waypipe",
    }


def launch_waypipe_app(
    command: str,
    host: str = "local",
    target: str = "phone",
    width: int = 1024,
    height: int = 768,
    audio: bool = False,
    power_mod: Any = None,
    auth_mod: Any = None,
    run_fn: Callable[..., Any] | None = None,
    http_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Launch a Waypipe app on either the mobile hub (:7690) or desktop (:7683)."""
    cmd = str(command or "").strip()
    if not cmd:
        return {"ok": False, "error": "missing command"}

    tgt = str(target or "phone").strip().lower() or "phone"
    if tgt not in ("phone", "desktop"):
        return {"ok": False, "error": f"invalid target: {tgt}"}

    target_host = str(host or "local").strip() or "local"

    if tgt == "phone":
        res = _waypipe_http(
            "POST",
            "http://127.0.0.1:7690/api/waypipe/launch",
            payload={"host": target_host, "command": cmd, "width": int(width), "height": int(height)},
            http_fn=http_fn,
        )
        ok = _waypipe_res_ok(res)
        token = str(res.get("token") or "").strip()
        stream_path = _waypipe_stream_url(_short_hostname(), token)
        out: dict[str, Any] = {
            "ok": ok,
            "target": "phone",
            "host": target_host,
            "command": cmd,
            "token": token,
            "stream_path": stream_path,
            "thawed": False,
            "result": res,
        }
        if not ok and "error" in res:
            out["error"] = res["error"]
        return out

    pmod = _get_power(power_mod)
    thawed = False
    if pmod is not None:
        pmod.thaw_system(unlock=False, auth_mod=auth_mod, run_fn=run_fn)
        thawed = True

    res = _waypipe_http(
        "POST",
        "http://127.0.0.1:7683/api/waypipe/launch",
        payload={"host": target_host, "command": cmd, "video": True, "audio": bool(audio)},
        http_fn=http_fn,
    )
    ok = _waypipe_res_ok(res)
    out = {
        "ok": ok,
        "target": "desktop",
        "host": target_host,
        "command": cmd,
        "thawed": thawed,
        "result": res,
    }
    if not ok and "error" in res:
        out["error"] = res["error"]
    return out


def stop_waypipe_session(
    session_id: str,
    target: str = "phone",
    http_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Stop a Waypipe session on either the mobile hub (:7690) or desktop (:7683)."""
    sid = str(session_id or "").strip()
    if not sid:
        return {"ok": False, "error": "missing session_id"}

    tgt = str(target or "phone").strip().lower() or "phone"
    url = (
        "http://127.0.0.1:7683/api/waypipe/terminate"
        if tgt == "desktop"
        else "http://127.0.0.1:7690/api/waypipe/stop"
    )
    res = _waypipe_http("POST", url, payload={"session_id": sid}, http_fn=http_fn)
    ok = _waypipe_res_ok(res)
    out: dict[str, Any] = {
        "ok": ok,
        "target": tgt,
        "session_id": sid,
        "result": res,
    }
    if not ok and "error" in res:
        out["error"] = res["error"]
    return out


def _is_portal_path(path: str) -> bool:
    return path in ("/lock-qr", "/lock-qr/") or path.startswith("/api/lock-qr/")


def handle_get(
    path: str,
    query: dict[str, list[str]],
    headers: dict | None = None,
    *,
    auth_mod: Any = None,
    power_mod: Any = None,
    state_mod: Any = None,
    tailnet_mod: Any = None,
    client_ip: str = "",
    run_fn: Callable[..., Any] | None = None,
    http_fn: Callable[..., Any] | None = None,
) -> tuple[int, str, bytes] | None:
    """Handle GET requests for `/lock-qr` and `/api/lock-qr/*`.

    Returns `(status_code, content_type, body_bytes)` or `None` if route is unrelated.
    """
    if not _is_portal_path(path):
        return None

    if path in ("/lock-qr", "/lock-qr/"):
        if not HTML_PATH.is_file():
            return _json_response(404, {"ok": False, "error": "lock_portal.html not found"})
        return 200, "text/html; charset=utf-8", HTML_PATH.read_bytes()

    auth = _get_auth(auth_mod)
    if auth is None:
        return _json_response(503, {"ok": False, "error": "mobile_auth module unavailable"})

    nonce = _extract_query_nonce(query)

    if path == "/api/lock-qr/state":
        challenge = auth.validate_qr_challenge(nonce) if nonce else None
        nonce_valid = challenge is not None
        if nonce_valid:
            auth_reason = "qr"
        elif not nonce:
            auth_reason = "missing"
        else:
            auth_reason = "expired"
        peer_trust = _resolve_peer_trust(client_ip, tailnet_mod)
        hub_cookie_trusted = _is_trusted_hub_session(headers)
        session_trusted = bool(hub_cookie_trusted or peer_trust.get("trusted"))
        control_authorized = bool(nonce_valid or session_trusted)
        can_renew = bool(nonce_valid or session_trusted)
        if nonce_valid:
            auth_source = "qr"
        elif peer_trust.get("source") == "tailnet" and peer_trust.get("trusted"):
            auth_source = "tailnet"
        elif peer_trust.get("source") == "loopback" and peer_trust.get("trusted"):
            auth_source = "loopback"
        elif hub_cookie_trusted:
            auth_source = "hub_cookie"
        else:
            auth_source = "none"
        mode = (
            (challenge or {}).get("mode")
            or (query.get("mode", ["unlock"])[0] if query else "unlock")
            or "unlock"
        )
        raw_expires_at = (challenge or {}).get("expires_at")
        expires_at: float | None = None
        ttl_remaining: float | None = None
        if raw_expires_at is not None:
            try:
                expires_at = float(raw_expires_at)
                ttl_remaining = max(0.0, round(expires_at - time.time(), 1))
            except (TypeError, ValueError):
                expires_at = None
                ttl_remaining = None

        refresh = _query_param(query, "refresh") in ("1", "true", "yes")
        use_cache = (
            not refresh
            and run_fn is None
            and auth_mod is None
            and power_mod is None
            and state_mod is None
        )
        cached_state: dict[str, Any] | None = None
        if use_cache:
            with _STATE_CACHE_LOCK:
                if (
                    _STATE_CACHE["data"] is not None
                    and (time.monotonic() - float(_STATE_CACHE["ts"])) < _STATE_CACHE_TTL_SECS
                ):
                    cached_state = dict(_STATE_CACHE["data"])

        if cached_state is None:
            pmod = _get_power(power_mod)
            smod = _get_state_monitor(state_mod)
            default_bt = {
                "present": False,
                "connected": False,
                "device": None,
                "mac": None,
                "rssi": None,
                "trusted_count": 0,
            }

            def _safe_bt() -> dict[str, Any]:
                try:
                    return auth.check_bt_keyring_present()
                except Exception:
                    return dict(default_bt)

            def _safe_passkey_count() -> int:
                try:
                    passkeys = auth.load_passkeys()
                    return len(passkeys) if isinstance(passkeys, list) else 0
                except Exception:
                    return 0

            def _safe_power() -> dict[str, Any]:
                if pmod is None:
                    return {}
                try:
                    return pmod.get_power_state(run_fn=run_fn)
                except Exception:
                    return {}

            def _safe_fleet() -> list[dict[str, Any]]:
                if pmod is None:
                    return []
                try:
                    return pmod.list_fleet_power_nodes(run_fn=run_fn)
                except Exception:
                    return []

            def _safe_media() -> dict[str, Any]:
                try:
                    return get_media_status(run_fn=run_fn)
                except Exception:
                    return {}

            def _safe_tmux() -> list[dict[str, Any]]:
                try:
                    return list_tmux_sessions(run_fn=run_fn)
                except Exception:
                    return []

            def _safe_tmux_all() -> list[dict[str, Any]]:
                try:
                    return list_all_tmux_sessions(run_fn=run_fn)
                except Exception:
                    return []

            def _safe_portals() -> dict[str, Any]:
                try:
                    return list_pixos_portals()
                except Exception:
                    return {"core": [], "services": []}

            def _safe_telemetry() -> dict[str, Any]:
                if smod is None:
                    return {}
                try:
                    res = smod.collect_resource_telemetry()
                    return res if isinstance(res, dict) else {}
                except Exception:
                    return {}

            def _safe_heads() -> list[dict[str, Any]]:
                if smod is None:
                    return []
                try:
                    res = smod.collect_heads_and_claims()
                    return res if isinstance(res, list) else []
                except Exception:
                    return []

            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
                fut_bt = pool.submit(_safe_bt)
                fut_pk = pool.submit(_safe_passkey_count)
                fut_power = pool.submit(_safe_power)
                fut_fleet = pool.submit(_safe_fleet)
                fut_media = pool.submit(_safe_media)
                fut_tmux = pool.submit(_safe_tmux)
                fut_tmux_all = pool.submit(_safe_tmux_all)
                fut_portals = pool.submit(_safe_portals)
                fut_telemetry = pool.submit(_safe_telemetry)
                fut_heads = pool.submit(_safe_heads)

                cached_state = {
                    "bt_keyring": fut_bt.result(),
                    "passkey_count": fut_pk.result(),
                    "power": fut_power.result(),
                    "fleet": fut_fleet.result(),
                    "media": fut_media.result(),
                    "tmux_sessions": fut_tmux.result(),
                    "tmux_all_sockets": fut_tmux_all.result(),
                    "portals": fut_portals.result(),
                    "telemetry": fut_telemetry.result(),
                    "heads": fut_heads.result(),
                    "device": _short_hostname(),
                }

            if use_cache:
                with _STATE_CACHE_LOCK:
                    _STATE_CACHE["ts"] = time.monotonic()
                    _STATE_CACHE["data"] = dict(cached_state)

        return _json_response(200, {
            "ok": True,
            "mode": mode,
            "nonce_valid": nonce_valid,
            "auth_reason": auth_reason,
            "auth_source": auth_source,
            "control_authorized": control_authorized,
            "session_trusted": session_trusted,
            "can_renew": can_renew,
            "tailnet_peer": peer_trust,
            "expires_at": expires_at,
            "ttl_remaining": ttl_remaining,
            "device": cached_state["device"],
            "bt_keyring": cached_state["bt_keyring"],
            "passkey_count": cached_state["passkey_count"],
            "media": cached_state["media"],
            "tmux_sessions": cached_state["tmux_sessions"],
            "tmux_all_sockets": cached_state["tmux_all_sockets"],
            "power": cached_state["power"],
            "fleet": cached_state["fleet"],
            "portals": cached_state["portals"],
            "telemetry": cached_state["telemetry"],
            "heads": cached_state["heads"],
            "hub_url": "/hub/",
            "syscontrol_url": "/",
        })

    if path == "/api/lock-qr/tmux-sessions":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        return _json_response(200, {
            "ok": True,
            "sessions": list_tmux_sessions(run_fn=run_fn),
        })

    if path == "/api/lock-qr/fleet":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        pmod = _get_power(power_mod)
        if pmod is None:
            return _json_response(503, {"ok": False, "error": "power_state module unavailable"})
        return _json_response(200, {
            "ok": True,
            "power": pmod.get_power_state(run_fn=run_fn),
            "nodes": pmod.list_fleet_power_nodes(run_fn=run_fn),
        })

    if path == "/api/lock-qr/device-qr":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        if _default_qr_surface is None:
            return _json_response(503, {"ok": False, "error": "qr_surface module unavailable"})

        device = _query_param(query, "device") or _short_hostname()
        portal = _query_param(query, "portal", "lock-qr") or "lock-qr"
        mode = _query_param(query, "mode", "fleet") or "fleet"

        pmod = _get_power(power_mod)
        fleet_nodes: list[dict[str, Any]] = []
        if pmod is not None:
            try:
                fleet_nodes = pmod.list_fleet_power_nodes(run_fn=run_fn)
            except Exception:
                fleet_nodes = []

        try:
            info = _default_qr_surface.resolve_device_qr_urls(
                device,
                nodes=fleet_nodes,
                portal=portal,
                mode=mode,
                token=nonce,
            )
        except ValueError as exc:
            return _json_response(400, {"ok": False, "error": str(exc)})

        svg: str | None = None
        svg_error: str | None = None
        try:
            svg = _default_qr_surface.generate_qr_svg(info["preferred_url"], run_fn=run_fn)
        except Exception as exc:
            svg = None
            svg_error = str(exc)

        payload: dict[str, Any] = {"ok": True, **info, "svg": svg}
        if svg_error is not None:
            payload["svg_error"] = svg_error
        return _json_response(200, payload)

    if path == "/api/lock-qr/portals":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        return _json_response(200, {"ok": True, "portals": list_pixos_portals()})

    if path == "/api/lock-qr/waypipe":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        return _json_response(200, get_waypipe_status(http_fn=http_fn))

    if path == "/api/lock-qr/heads":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        smod = _get_state_monitor(state_mod)
        if smod is None:
            return _json_response(503, {"ok": False, "error": "state_monitor module unavailable"})
        try:
            telemetry = smod.collect_resource_telemetry()
            if not isinstance(telemetry, dict):
                telemetry = {}
        except Exception:
            telemetry = {}
        try:
            heads = smod.collect_heads_and_claims()
            if not isinstance(heads, list):
                heads = []
        except Exception:
            heads = []
        claimed_count = sum(1 for h in heads if isinstance(h, dict) and h.get("claimed_by"))
        return _json_response(200, {
            "ok": True,
            "telemetry": telemetry,
            "heads": heads,
            "claimed_count": claimed_count,
        })

    if path == "/api/lock-qr/head-thumb":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        head_id = _query_param(query, "head")
        refresh = _query_param(query, "refresh") in ("1", "true", "yes")
        return get_head_thumbnail(head_id, run_fn=run_fn, refresh=refresh)

    if path == "/api/lock-qr/voice/status":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        return _json_response(200, get_superwhisper_status(run_fn=run_fn))

    return _json_response(404, {"ok": False, "error": "not found"})


def handle_post(
    path: str,
    body: dict[str, Any],
    headers: dict | None = None,
    *,
    auth_mod: Any = None,
    power_mod: Any = None,
    state_mod: Any = None,
    tailnet_mod: Any = None,
    client_ip: str = "",
    run_fn: Callable[..., Any] | None = None,
    http_fn: Callable[..., Any] | None = None,
) -> tuple[int, str, bytes] | None:
    """Handle POST requests for `/api/lock-qr/*`.

    Returns `(status_code, content_type, body_bytes)` or `None` if route is unrelated.
    """
    if not _is_portal_path(path):
        return None

    auth = _get_auth(auth_mod)
    if auth is None:
        return _json_response(503, {"ok": False, "error": "mobile_auth module unavailable"})

    body = body or {}
    nonce = str(body.get("t") or body.get("nonce") or "").strip()

    if path == "/api/lock-qr/confirm-unlock":
        challenge = auth.validate_qr_challenge(nonce) if nonce else None
        if not challenge:
            return _json_response(403, {
                "ok": False,
                "unlocked": False,
                "error": "invalid or expired challenge",
            })

        bt = auth.check_bt_keyring_present()
        bt_connected = bool(bt.get("connected"))
        force_confirm = bool(body.get("force_confirm")) and bool(bt.get("present"))
        if not (bt_connected or force_confirm):
            return _json_response(403, {
                "ok": False,
                "unlocked": False,
                "error": "trusted bluetooth keyring not connected",
                "bt_keyring": bt,
            })

        consumed = auth.consume_qr_challenge(nonce)
        if not consumed:
            return _json_response(403, {
                "ok": False,
                "unlocked": False,
                "error": "challenge already used or expired",
            })

        res = auth.unlock_pixelscreenlock_via_token()
        unlocked = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
        payload: dict[str, Any] = {
            "ok": unlocked,
            "unlocked": unlocked,
            "bt_keyring": bt,
            "unlock_result": res,
        }
        if unlocked:
            payload.update(_issue_post_unlock_nonce(auth))
        return _json_response(200 if unlocked else 502, payload)

    if path == "/api/lock-qr/passkey/begin":
        challenge = auth.validate_qr_challenge(nonce) if nonce else None
        peer_trust = _resolve_peer_trust(client_ip, tailnet_mod)
        session_trusted = bool(_is_trusted_hub_session(headers) or peer_trust.get("trusted"))
        if not challenge and body.get("purpose") != "reauth" and not session_trusted:
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        rp_id = _extract_rp_id(headers, body)
        options = auth.begin_passkey_authentication(rp_id)
        return _json_response(200, {"ok": True, "options": options})

    if path == "/api/lock-qr/passkey/verify":
        challenge = auth.validate_qr_challenge(nonce) if nonce else None
        peer_trust = _resolve_peer_trust(client_ip, tailnet_mod)
        session_trusted = bool(_is_trusted_hub_session(headers) or peer_trust.get("trusted"))
        is_reauth = (challenge is None) and (body.get("purpose") == "reauth" or session_trusted)
        if not challenge and not is_reauth:
            return _json_response(403, {
                "ok": False,
                "unlocked": False,
                "error": "invalid or expired challenge",
            })

        cred_id = str(body.get("cred_id") or body.get("id") or "").strip()
        client_data_b64 = str(body.get("client_data_b64") or body.get("clientDataJSON") or "").strip()
        authenticator_data_b64 = str(
            body.get("authenticator_data_b64") or body.get("authenticatorData") or ""
        ).strip()
        signature_b64 = str(body.get("signature_b64") or body.get("signature") or "").strip()
        expected_challenge = str(
            body.get("expected_challenge") or body.get("challenge") or ""
        ).strip()
        rp_id = _extract_rp_id(headers, body)

        if not all([cred_id, client_data_b64, authenticator_data_b64, signature_b64, expected_challenge]):
            return _json_response(400, {
                "ok": False,
                "unlocked": False,
                "error": "missing passkey assertion fields",
            })

        verified, msg = auth.verify_passkey_assertion(
            cred_id,
            client_data_b64,
            authenticator_data_b64,
            signature_b64,
            expected_challenge,
            rp_id,
        )
        if not verified:
            return _json_response(403, {
                "ok": False,
                "unlocked": False,
                "error": msg or "passkey verification failed",
            })

        if is_reauth:
            unlocked = False
            unlock_res: Any = None
            if bool(body.get("unlock")):
                unlock_res = auth.unlock_pixelscreenlock_via_token()
                unlocked = bool(unlock_res.get("ok", True)) if isinstance(unlock_res, dict) else bool(unlock_res)
            reauth_payload: dict[str, Any] = {
                "ok": True,
                "reinstated": True,
                "unlocked": unlocked,
                "message": msg,
                **_issue_post_unlock_nonce(auth, mode="portals"),
            }
            if unlock_res is not None:
                reauth_payload["unlock_result"] = unlock_res
            return _json_response(200, reauth_payload)

        consumed = auth.consume_qr_challenge(nonce)
        if not consumed:
            return _json_response(403, {
                "ok": False,
                "unlocked": False,
                "error": "challenge already used or expired",
            })

        res = auth.unlock_pixelscreenlock_via_token()
        unlocked = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
        payload = {
            "ok": unlocked,
            "unlocked": unlocked,
            "message": msg,
            "unlock_result": res,
        }
        if unlocked:
            payload.update(_issue_post_unlock_nonce(auth))
        return _json_response(200 if unlocked else 502, payload)

    if path == "/api/lock-qr/passkey/register/begin":
        challenge = auth.validate_qr_challenge(nonce) if nonce else None
        if not challenge:
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        rp_id = _extract_rp_id(headers, body)
        user_name = str(body.get("user_name") or os.environ.get("USER") or "super")
        options = auth.begin_passkey_registration(rp_id, user_name=user_name)
        return _json_response(200, {"ok": True, "options": options})

    if path == "/api/lock-qr/passkey/register/finish":
        challenge = auth.validate_qr_challenge(nonce) if nonce else None
        if not challenge:
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        cred_id = str(body.get("cred_id") or body.get("id") or "").strip()
        public_key = str(
            body.get("public_key") or body.get("public_key_pem_or_b64") or ""
        ).strip()
        label = str(body.get("label") or "Phone Passkey").strip()
        try:
            sign_count = int(body.get("sign_count", 0))
        except (TypeError, ValueError):
            sign_count = 0

        if not cred_id or not public_key:
            return _json_response(400, {
                "ok": False,
                "error": "missing cred_id or public_key",
            })

        entry = auth.finish_passkey_registration(
            cred_id,
            public_key,
            label=label,
            sign_count=sign_count,
        )
        return _json_response(200, {"ok": True, "credential": entry})

    if path == "/api/lock-qr/media":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        action = str(body.get("action") or "").strip()
        if not action:
            return _json_response(400, {"ok": False, "error": "missing media action"})
        res = control_media(action, run_fn=run_fn)
        return _json_response(200 if res.get("ok") else 400, res)

    if path == "/api/lock-qr/thaw":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        pmod = _get_power(power_mod)
        if pmod is None:
            return _json_response(503, {"ok": False, "error": "power_state module unavailable"})
        res = pmod.thaw_system(unlock=False, auth_mod=auth, run_fn=run_fn)
        return _json_response(200, res)

    if path == "/api/lock-qr/soft-suspend":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        pmod = _get_power(power_mod)
        if pmod is None:
            return _json_response(503, {"ok": False, "error": "power_state module unavailable"})
        res = pmod.soft_suspend(
            lock_screen=bool(body.get("lock_screen", True)),
            dpms_off=bool(body.get("dpms_off", True)),
            freeze_cgroups=bool(body.get("freeze_cgroups", True)),
            run_fn=run_fn,
        )
        return _json_response(200, res)

    if path == "/api/lock-qr/fleet/discover":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        pmod = _get_power(power_mod)
        if pmod is None:
            return _json_response(503, {"ok": False, "error": "power_state module unavailable"})
        res = pmod.discover_fleet_macs(run_fn=run_fn)
        return _json_response(200 if res.get("ok", True) else 400, res)

    if path == "/api/lock-qr/fleet/wake":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        pmod = _get_power(power_mod)
        if pmod is None:
            return _json_response(503, {"ok": False, "error": "power_state module unavailable"})
        if body.get("all"):
            res = pmod.wake_all_fleet(include_self=True, unlock=False, run_fn=run_fn)
            return _json_response(200, res)
        node = str(body.get("node") or "").strip()
        if not node:
            return _json_response(400, {"ok": False, "error": "missing target node or all=true"})
        res = pmod.wake_fleet_node(
            node,
            mac=body.get("mac"),
            unlock=False,
            relay_hop=bool(body.get("relay_hop", False)),
            watch=bool(body.get("watch", True)),
            run_fn=run_fn,
        )
        return _json_response(200 if res.get("ok") else 400, res)

    if path == "/api/lock-qr/session/renew":
        mode = str(body.get("mode") or "unlock").strip() or "unlock"
        hub_token = str(body.get("hub_token") or "").strip()
        peer_trust = _resolve_peer_trust(client_ip, tailnet_mod)

        challenge = auth.validate_qr_challenge(nonce) if nonce else None
        if challenge is not None:
            renewed_via = "nonce"
        elif hub_token and _is_trusted_hub_session(headers, hub_token=hub_token):
            renewed_via = "hub_token"
        elif _is_trusted_hub_session(headers):
            renewed_via = "hub_cookie"
        elif peer_trust.get("trusted"):
            renewed_via = "tailnet_peer" if peer_trust.get("source") == "tailnet" else "loopback"
        else:
            return _json_response(403, {
                "ok": False,
                "error": "Re-scan lock screen QR or provide a valid Hub token to renew session",
            })

        issue_fn = getattr(auth, "issue_qr_challenge", None)
        if not callable(issue_fn):
            return _json_response(501, {"ok": False, "error": "issue_qr_challenge unavailable"})

        ch = issue_fn(mode)
        raw_exp = ch.get("expires_at")
        exp_at: float | None = None
        ttl_rem: float | None = None
        if raw_exp is not None:
            try:
                exp_at = float(raw_exp)
                ttl_rem = max(0.0, round(exp_at - time.time(), 1))
            except (TypeError, ValueError):
                exp_at = None
                ttl_rem = None

        return _json_response(200, {
            "ok": True,
            "nonce": ch["nonce"],
            "mode": ch.get("mode", mode),
            "expires_at": exp_at if exp_at is not None else raw_exp,
            "ttl_remaining": ttl_rem,
            "renewed_via": renewed_via,
            "tailnet_peer": peer_trust,
        })

    if path == "/api/lock-qr/session/logout":
        return _json_response(200, {"ok": True, "logged_out": True})

    if path == "/api/lock-qr/handoff":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        raw_next = body.get("next")
        next_path = "/hub/" if raw_next is None or str(raw_next).strip() == "" else str(raw_next).strip()
        if not next_path.startswith("/") or next_path.startswith("//"):
            return _json_response(400, {"ok": False, "error": "invalid next path"})
        nonce_valid = bool(nonce and auth.validate_qr_challenge(nonce) is not None)
        if nonce_valid:
            handoff_url = f"/lock-qr/open?t={quote(nonce, safe='')}&next={quote(next_path, safe='')}"
        else:
            handoff_url = next_path
        return _json_response(200, {"ok": True, "handoff_url": handoff_url})

    if path == "/api/lock-qr/waypipe/launch":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        command = str(body.get("command") or "").strip()
        if not command:
            return _json_response(400, {"ok": False, "error": "missing command"})
        try:
            width = int(body.get("width") or 1024)
            height = int(body.get("height") or 768)
        except (TypeError, ValueError):
            return _json_response(400, {"ok": False, "error": "invalid width or height"})
        res = launch_waypipe_app(
            command,
            host=str(body.get("host") or "local").strip() or "local",
            target=str(body.get("target") or "phone").strip() or "phone",
            width=width,
            height=height,
            audio=bool(body.get("audio", False)),
            power_mod=power_mod,
            auth_mod=auth,
            run_fn=run_fn,
            http_fn=http_fn,
        )
        return _json_response(200 if res.get("ok") else 400, res)

    if path == "/api/lock-qr/waypipe/stop":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        session_id = str(body.get("session_id") or "").strip()
        if not session_id:
            return _json_response(400, {"ok": False, "error": "missing session_id"})
        res = stop_waypipe_session(
            session_id,
            target=str(body.get("target") or "phone").strip() or "phone",
            http_fn=http_fn,
        )
        return _json_response(200 if res.get("ok") else 400, res)

    if path == "/api/lock-qr/head-action":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        action = str(body.get("action") or "").strip().lower()
        head_id = str(body.get("head_id") or "").strip()
        if action not in ("park", "unpark", "keep-alive", "freeze-idle"):
            return _json_response(400, {
                "ok": False,
                "error": f"invalid action: {action}" if action else "missing action",
            })

        if action == "freeze-idle":
            pmod = _get_power(power_mod)
            if pmod is None:
                return _json_response(503, {"ok": False, "error": "power_state module unavailable"})
            res = pmod.soft_suspend(
                lock_screen=False,
                dpms_off=False,
                freeze_cgroups=True,
                run_fn=run_fn,
            )
            ok = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
            return _json_response(200 if ok else 400, {
                "ok": ok,
                "action": action,
                "result": res,
            })

        if not head_id:
            return _json_response(400, {"ok": False, "error": "missing head_id"})
        smod = _get_state_monitor(state_mod)
        if smod is None:
            return _json_response(503, {"ok": False, "error": "state_monitor module unavailable"})
        parked = action in ("park", "keep-alive")
        res = smod.set_head_parked(head_id, parked=parked)
        ok = bool(res.get("ok", True)) if isinstance(res, dict) else bool(res)
        payload: dict[str, Any] = {
            "ok": ok,
            "head_id": head_id,
            "action": action,
            "parked": parked,
            "result": res,
        }
        if not ok and isinstance(res, dict) and "error" in res:
            payload["error"] = res["error"]
        return _json_response(200 if ok else 400, payload)

    if path == "/api/lock-qr/head-steer":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        head_id = str(body.get("head") or body.get("head_id") or "").strip()
        action = str(body.get("action") or "").strip().lower()
        note = str(body.get("note") or "").strip()
        status_code, payload = steer_head(head_id, action, note=note, run_fn=run_fn)
        return _json_response(status_code, payload)

    if path == "/api/lock-qr/voice/control":
        if not _is_control_authorized(auth, nonce, headers, client_ip=client_ip, tailnet_mod=tailnet_mod):
            return _json_response(403, {"ok": False, "error": "invalid or expired challenge"})
        action = str(body.get("action") or "").strip().lower()
        value = str(body.get("value") or "").strip()
        status_code, payload = control_superwhisper(action, value, run_fn=run_fn)
        return _json_response(status_code, payload)

    return _json_response(404, {"ok": False, "error": "not found"})
