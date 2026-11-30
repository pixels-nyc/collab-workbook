"""Unified Waypipe launch planning, SSH control/data separation, and single-RTT bootstrap.

Shared by waypipe_dbus_service.py, cli/src/bus/waypipe_launcher.py, and
runtime/waypipe/waypipe_remote_launch.py so every launcher builds consistent
waypipe/SSH argv without hardcoded user paths or static host lists.
"""

from __future__ import annotations

import glob
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Union

try:
    from waypipe_preflight import (
        build_lock_cleanup_script,
        parse_lock_cleanup_output,
        parse_preflight_output,
    )
except ImportError:
    from runtime.syscontrol.waypipe_preflight import (  # type: ignore
        build_lock_cleanup_script,
        parse_lock_cleanup_output,
        parse_preflight_output,
    )

try:
    import waypipe_transport_policy as _wtp
except ImportError:
    _wtp = None

REMOTE_WAYPIPE_PATH_EXPR = "command -v waypipe || $HOME/.local/bin/waypipe"


def resolve_home_dir() -> Path:
    """Return the active user's home directory dynamically (with passwd fallback)."""
    home = Path.home()
    if (home / ".config" / "pixos" / "audio-nodes.json").is_file() or (home / ".ssh" / "config").is_file():
        return home
    try:
        pw_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
        if pw_home.is_dir():
            return pw_home
    except Exception:
        pass
    return home


def discover_fleet_hosts(extra_hosts: Optional[Sequence[str]] = None) -> list[str]:
    """Discover fleet peer hostnames dynamically from env, pixos config, and SSH config.

    Order of precedence:
    1. ``PIXOS_FLEET_HOSTS`` environment variable (comma-separated)
    2. ``~/.config/pixos/fleet.json``, ``~/.config/syscontrol/fleet.json``,
       ``~/.config/pixos/audio-nodes.json``, or ``~/.config/pixos/local/fleet_routes.json``
    3. ``~/.ssh/config`` explicit ``Host`` aliases (excluding wildcards)
    4. Local short hostname + any ``extra_hosts``
    """
    hosts: list[str] = []
    seen: set[str] = set()

    def _add(h: str) -> None:
        clean = (h or "").strip()
        if not clean or any(ch in clean for ch in ("*", "?", "!")):
            return
        low = clean.lower()
        if low not in seen:
            seen.add(low)
            hosts.append(clean)

    env_val = os.environ.get("PIXOS_FLEET_HOSTS", "")
    if env_val.strip():
        for item in env_val.split(","):
            _add(item)

    home = resolve_home_dir()
    for cfg_path in (
        home / ".config" / "pixos" / "fleet.json",
        home / ".config" / "syscontrol" / "fleet.json",
        home / ".config" / "pixos" / "audio-nodes.json",
        home / ".config" / "pixos" / "local" / "fleet_routes.json",
    ):
        try:
            if cfg_path.is_file():
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("nodes"), dict):
                    for k in data["nodes"]:
                        _add(str(k))
                else:
                    raw = data.get("hosts", []) if isinstance(data, dict) else data
                    if isinstance(raw, list):
                        for item in raw:
                            if isinstance(item, str):
                                _add(item)
                            elif isinstance(item, dict) and item.get("host"):
                                _add(str(item["host"]))
        except Exception:
            pass
        if hosts:
            break

    if not hosts:
        ssh_cfg = home / ".ssh" / "config"
        try:
            if ssh_cfg.is_file():
                for line in ssh_cfg.read_text(encoding="utf-8", errors="ignore").splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    if stripped.lower().startswith("host "):
                        for tok in stripped.split()[1:]:
                            if not any(ch.isdigit() for ch in tok.split(".")[0]):
                                _add(tok)
        except Exception:
            pass

    try:
        local_short = socket.gethostname().split(".")[0]
        _add(local_short)
    except Exception:
        pass

    for item in extra_hosts or ():
        _add(item)

    return hosts


def build_control_ssh_opts(control_persist: Union[int, str] = 120) -> list[str]:
    """SSH options for fast multiplexed control/bootstrap/preflight RPCs.

    Uses ``ControlMaster=auto``, ``ControlPersist=120``, and
    ``ControlPath=~/.cache/pixos/ssh-ctl-%C`` so short control commands reuse
    a warm socket while bulk data/audio tunnels remain decoupled.
    """
    ctl_path = str(Path.home() / ".cache" / "pixos" / "ssh-ctl-%C")
    return [
        "-o", "ConnectTimeout=5",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ControlMaster=auto",
        "-o", f"ControlPersist={control_persist}",
        "-o", f"ControlPath={ctl_path}",
    ]


def build_data_ssh_opts() -> list[str]:
    """SSH options for bulk Waypipe data/video/Wayland sockets (ControlMaster=no)."""
    if _wtp is not None and hasattr(_wtp, "get_ssh_config_flags"):
        flags = list(_wtp.get_ssh_config_flags())
        if "ControlMaster=no" not in flags:
            flags.extend(["-o", "ControlMaster=no"])
        return flags
    return [
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=10",
        "-o", "ServerAliveCountMax=3",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "IPQoS=throughput",
        "-o", "TCPKeepAlive=yes",
        "-o", "ProxyCommand=none",
        "-o", "Compression=no",
        "-o", "ControlMaster=no",
        "-o", "StreamLocalBindUnlink=yes",
    ]


def resolve_remote_waypipe_cmd(explicit_bin: Optional[str] = None) -> str:
    """Return a PATH-aware remote waypipe resolution command or explicit binary."""
    if explicit_bin and explicit_bin.strip():
        return explicit_bin.strip()
    return REMOTE_WAYPIPE_PATH_EXPR


def build_single_rtt_bootstrap_script(
    app_bin: str,
    app_base: str = "",
    *,
    check_rtp_sink: bool = True,
    rtp_sink_name: str = "waypipe_rtp_sink",
    probe_version: bool = False,
) -> str:
    """Combine preflight, stale-lock cleanup, RTP sink check, and env setup in ONE SSH round-trip."""
    resolved_base = (app_base or os.path.basename(app_bin or "")).lower()
    q_bin = shlex.quote(app_bin or "")
    q_sink = shlex.quote(rtp_sink_name)
    parts: list[str] = [
        "export PATH=\"$HOME/.local/bin:$PATH\"",
        "echo \"HOME:$HOME\"",
        "echo \"XDG_RUNTIME:${XDG_RUNTIME_DIR:-/run/user/$(id -u)}\"",
    ]

    lock_script = build_lock_cleanup_script(resolved_base)
    if lock_script:
        parts.append(lock_script)

    if app_bin:
        parts.append(f"BIN=$(command -v {q_bin} 2>/dev/null); echo \"BIN:$BIN\"")
    else:
        parts.append("BIN=''; echo \"BIN:\"")

    if probe_version and app_bin:
        parts.append(
            "if [ -n \"$BIN\" ]; then "
            "timeout 10 \"$BIN\" --version >/tmp/wp-preflight.out 2>&1; "
            "echo \"VER_RC:$?\"; echo \"VER_OUT:$(head -c 300 /tmp/wp-preflight.out 2>/dev/null)\"; "
            "else echo \"VER_RC:skip\"; echo \"VER_OUT:\"; fi"
        )
    else:
        parts.append("echo \"VER_RC:skip\"; echo \"VER_OUT:\"")

    parts.append(
        "WP_BIN=$(command -v waypipe 2>/dev/null || ([ -x \"$HOME/.local/bin/waypipe\" ] && echo \"$HOME/.local/bin/waypipe\")); "
        "if [ -n \"$WP_BIN\" ]; then echo \"WAYPIPE:yes\"; echo \"WP_BIN:$WP_BIN\"; "
        "else echo \"WAYPIPE:no\"; echo \"WP_BIN:\"; fi"
    )

    if check_rtp_sink:
        parts.append(
            f"if command -v pactl >/dev/null 2>&1 && pactl list short sinks 2>/dev/null | grep -q {q_sink}; "
            "then echo \"RTP_SINK:yes\"; else echo \"RTP_SINK:no\"; fi"
        )
    else:
        parts.append("echo \"RTP_SINK:skip\"")

    return "; ".join(parts)


def parse_single_rtt_bootstrap_output(text: str) -> dict[str, Any]:
    """Parse output from ``build_single_rtt_bootstrap_script`` into a structured dict."""
    pre = parse_preflight_output(text)
    lock_lines: list[str] = []
    wp_bin = ""
    rtp_sink: Optional[bool] = None
    remote_home = ""
    xdg_runtime = ""

    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("WP_BIN:"):
            wp_bin = line[7:].strip()
        elif line.startswith("RTP_SINK:"):
            val = line[9:].strip()
            rtp_sink = True if val == "yes" else (False if val == "no" else None)
        elif line.startswith("HOME:"):
            remote_home = line[5:].strip()
        elif line.startswith("XDG_RUNTIME:"):
            xdg_runtime = line[12:].strip()
        elif not line.startswith(("BIN:", "VER_RC:", "VER_OUT:", "WAYPIPE:")):
            lock_lines.append(line)

    lock_status, lock_detail = ("skipped", "")
    if lock_lines:
        lock_status, lock_detail = parse_lock_cleanup_output("\n".join(lock_lines))

    return {
        **pre,
        "waypipe_bin": wp_bin,
        "rtp_sink": rtp_sink,
        "remote_home": remote_home,
        "xdg_runtime": xdg_runtime,
        "lock_status": lock_status,
        "lock_detail": lock_detail,
    }


@dataclass(frozen=True)
class LaunchPlan:
    """Pure, immutable launch plan shared across all Waypipe launchers."""

    target_host: str
    app_cmd: str
    app_base: str
    compression: str
    video_codec: Optional[str] = None
    bpf: Optional[int] = None
    threads: Optional[int] = None
    remote_node: Optional[str] = None
    remote_bin: Optional[str] = None
    title_prefix: str = ""
    drm_node: Optional[str] = None
    secctx: bool = False
    debug: bool = False
    snapshot_only: bool = False
    enable_audio: bool = False
    audio_transport: str = "muted"
    waypipe_flags: tuple[str, ...] = ()
    ssh_flags: tuple[str, ...] = ()
    control_ssh_flags: tuple[str, ...] = ()
    tunnel_flags: tuple[str, ...] = ()
    remote_env: str = ""

    def build_argv(self, remote_command: Optional[str] = None) -> list[str]:
        """Assemble the full ``waypipe ... ssh ... <host> <cmd>`` argv."""
        cmd_target = remote_command if remote_command is not None else self.app_cmd
        return [
            "waypipe",
            *self.waypipe_flags,
            "ssh",
            *self.ssh_flags,
            *self.tunnel_flags,
            self.target_host,
            cmd_target,
        ]


def build_launch_plan(
    target_host: str,
    app_cmd: str,
    *,
    compression: str = "auto",
    video: Optional[str | bool] = None,
    bpf: Optional[int] = None,
    threads: Optional[int] = None,
    remote_node: Optional[str] = None,
    remote_bin: Optional[str] = None,
    title_prefix: Optional[str] = None,
    drm_node: Optional[str] = None,
    secctx: bool = False,
    debug: bool = False,
    snapshot_only: Optional[bool] = None,
    enable_audio: bool = False,
    audio_transport: str = "muted",
    tunnel_flags: Sequence[str] = (),
    remote_env: str = "",
    tailnet_via: str = "unknown",
    rtt_ms: Optional[float] = None,
    window_cfg: Optional[Mapping[str, Any]] = None,
    reg_profile: Optional[Mapping[str, Any]] = None,
    telemetry: Optional[Mapping[str, Any]] = None,
    use_equal_flags: bool = True,
) -> LaunchPlan:
    """Build a pure ``LaunchPlan`` with consistent waypipe & SSH flags."""
    clean_host = (target_host or "").strip()
    low_host = clean_host.lower()
    clean_cmd = (app_cmd or "").strip()
    try:
        toks = shlex.split(clean_cmd)
    except ValueError:
        toks = clean_cmd.split()
    app_base = os.path.basename(toks[0]).lower() if toks else ""

    wcfg = dict(window_cfg or {})
    rprof = dict(reg_profile or {})

    # 1. Compression & snapshot policy
    is_snapshot = bool(snapshot_only is True)
    resolved_comp = (compression or "auto").strip().lower()
    if resolved_comp == "auto":
        if _wtp is not None and hasattr(_wtp, "compression_profile_for_link"):
            tier, z_lvl, is_snap, _ = _wtp.compression_profile_for_link(
                rtt_ms=rtt_ms,
                tailnet_via=tailnet_via,
                snapshot_only=snapshot_only,
            )
            resolved_comp = f"{tier}={z_lvl}" if (tier == "zstd" and z_lvl) else tier
            if snapshot_only is None:
                is_snapshot = is_snap
        else:
            resolved_comp = "zstd=3" if (tailnet_via == "derp" or (rtt_ms is not None and rtt_ms >= 15.0)) else "lz4"
    elif resolved_comp == "zstd":
        default_z = 3 if tailnet_via == "derp" else 1
        resolved_comp = f"zstd={wcfg.get('zstd_level', default_z)}"

    # 2. Video codec resolution
    video_codec: Optional[str] = None
    if isinstance(video, str):
        v = video.strip().lower()
        if v in ("h264", "vp9", "av1"):
            video_codec = v
        elif v in ("none", "false", "0", "off", "zerocopy"):
            video_codec = None
        elif v == "auto" and _wtp is not None and hasattr(_wtp, "resolve_video_mode"):
            mode = _wtp.resolve_video_mode(
                app_base, low_host, True, rprof.get("video_mode"), wcfg,
                tailnet_via=tailnet_via, rtt_ms=rtt_ms, telemetry=telemetry,
            )
            if mode in ("h264", "vp9", "av1"):
                video_codec = mode
    elif video is True:
        if _wtp is not None and hasattr(_wtp, "resolve_video_mode"):
            mode = _wtp.resolve_video_mode(
                app_base, low_host, True, rprof.get("video_mode"), wcfg,
                tailnet_via=tailnet_via, rtt_ms=rtt_ms, telemetry=telemetry,
            )
            video_codec = mode if mode in ("h264", "vp9", "av1") else "h264"
        else:
            video_codec = "h264"

    resolved_bpf = bpf
    if video_codec and resolved_bpf is None and _wtp is not None and hasattr(_wtp, "resolve_video_bpf"):
        resolved_bpf = _wtp.resolve_video_bpf(
            video_codec, window_cfg=wcfg, tailnet_via=tailnet_via, rtt_ms=rtt_ms
        )

    resolved_threads = threads
    if resolved_threads is None and _wtp is not None and hasattr(_wtp, "resolve_waypipe_threads"):
        resolved_threads = _wtp.resolve_waypipe_threads(app_base, wcfg)

    resolved_remote_node = remote_node
    if not resolved_remote_node and _wtp is not None and hasattr(_wtp, "select_healthy_remote_dri_node"):
        resolved_remote_node = _wtp.select_healthy_remote_dri_node(low_host, telemetry=telemetry)

    # 3. Assemble waypipe flags
    wp_flags: list[str] = []
    if debug:
        wp_flags.append("--debug")
    if use_equal_flags:
        wp_flags.append(f"--compress={resolved_comp}")
    else:
        wp_flags.extend(["-c", resolved_comp])

    if video_codec:
        v_spec = f"{video_codec},bpf={resolved_bpf}" if (resolved_bpf and resolved_bpf > 0) else video_codec
        wp_flags.append(f"--video={v_spec}")

    if resolved_threads:
        wp_flags.extend(["--threads", str(resolved_threads)])

    if remote_bin:
        wp_flags.extend(["--remote-bin", remote_bin])

    eff_title = f"[remote:{clean_host}] " if title_prefix is None else title_prefix
    if eff_title:
        wp_flags.extend(["--title-prefix", eff_title])

    if drm_node:
        wp_flags.extend(["--drm-node", drm_node])
    if resolved_remote_node:
        wp_flags.extend(["--remote-node", str(resolved_remote_node)])
    if secctx:
        safe_host = re.sub(r"[^a-zA-Z0-9._-]+", "-", low_host).strip("-") or "remote"
        wp_flags.extend(["--secctx", f"org.pixos.remote.{safe_host}"])

    return LaunchPlan(
        target_host=clean_host,
        app_cmd=clean_cmd,
        app_base=app_base,
        compression=resolved_comp,
        video_codec=video_codec,
        bpf=resolved_bpf,
        threads=resolved_threads,
        remote_node=resolved_remote_node,
        remote_bin=remote_bin,
        title_prefix=eff_title,
        drm_node=drm_node,
        secctx=secctx,
        debug=debug,
        snapshot_only=is_snapshot,
        enable_audio=enable_audio,
        audio_transport=audio_transport,
        waypipe_flags=tuple(wp_flags),
        ssh_flags=tuple(build_data_ssh_opts()),
        control_ssh_flags=tuple(build_control_ssh_opts()),
        tunnel_flags=tuple(tunnel_flags),
        remote_env=remote_env,
    )


def _parse_version_tuple(version_str: str) -> tuple[int, ...]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", version_str or "")
    if not m:
        return ()
    parts = [int(m.group(1)), int(m.group(2))]
    if m.group(3) is not None:
        parts.append(int(m.group(3)))
    return tuple(parts)


def parse_waypipe_version_capabilities(version_text: str) -> dict[str, Any]:
    """Parse ``waypipe --version`` output into structured capability flags."""
    text = (version_text or "").strip()
    first_line = text.splitlines()[0].strip() if text else ""
    ver_tuple = _parse_version_tuple(first_line)
    ver_str = ".".join(str(x) for x in ver_tuple) if ver_tuple else ""

    def _feat(name: str, default: bool) -> bool:
        m = re.search(rf"^\s*{re.escape(name)}\s*:\s*(true|false|yes|no)\b", text, re.IGNORECASE | re.MULTILINE)
        if m:
            return m.group(1).lower() in ("true", "yes")
        return default

    has_ver = bool(ver_tuple)
    return {
        "raw": first_line,
        "version": ver_str,
        "version_tuple": ver_tuple,
        "lz4": _feat("lz4", True),
        "zstd": _feat("zstd", ver_tuple >= (0, 8, 0) if has_ver else False),
        "dmabuf": _feat("dmabuf", True),
        "video": _feat("video", ver_tuple >= (0, 8, 0) if has_ver else False),
        "secctx": ver_tuple >= (0, 9, 0) if has_ver else False,
        "title_prefix": ver_tuple >= (0, 9, 0) if has_ver else False,
        "pixos_features": "pixos" in text.lower(),
    }


_TWO_TOKEN_FLAGS = {
    "-c", "--compress", "--video", "--threads", "--remote-bin", "--title-prefix",
    "--drm-node", "--remote-node", "--secctx", "--display", "--ssh-bin",
    "--remote-socket", "-s", "--socket",
}


def filter_flags_for_remote_capabilities(
    waypipe_flags: Sequence[str],
    remote_caps: Optional[Mapping[str, Any]] = None,
) -> list[str]:
    """Strip or downgrade waypipe CLI flags unsupported by ``remote_caps``.

    Handles both ``--flag=value`` and two-token ``--flag value`` forms cleanly
    so launching against older or non-PiX-OS remote binaries does not fail.
    """
    flags = list(waypipe_flags or ())
    if not remote_caps:
        return flags

    ver_tuple = tuple(remote_caps.get("version_tuple") or ())
    if not ver_tuple and isinstance(remote_caps.get("version"), str):
        ver_tuple = _parse_version_tuple(remote_caps["version"])

    allow_video = remote_caps.get("video", True) is not False and (not ver_tuple or ver_tuple >= (0, 8, 0))
    allow_zstd = remote_caps.get("zstd", True) is not False
    allow_lz4 = remote_caps.get("lz4", True) is not False
    allow_dmabuf = remote_caps.get("dmabuf", True) is not False
    allow_secctx = remote_caps.get("secctx", True) is not False and (not ver_tuple or ver_tuple >= (0, 9, 0))
    allow_title = remote_caps.get("title_prefix", True) is not False and (not ver_tuple or ver_tuple >= (0, 9, 0))

    supported_set = set(remote_caps["supported_flags"]) if remote_caps.get("supported_flags") is not None else None
    unsupported_set = set(remote_caps.get("unsupported_flags") or ())

    def _is_dropped(name: str) -> bool:
        if name in unsupported_set:
            return True
        if supported_set is not None and name not in supported_set:
            if name == "-c" and "--compress" in supported_set:
                return False
            if name == "-d" and "--debug" in supported_set:
                return False
            return True
        if name == "--video" and not allow_video:
            return True
        if name == "--secctx" and not allow_secctx:
            return True
        if name == "--title-prefix" and not allow_title:
            return True
        if name in ("--remote-node", "--drm-node") and not allow_dmabuf:
            return True
        return False

    def _downgrade_comp(val: str) -> str:
        low = (val or "").lower()
        if low.startswith("zstd") and not allow_zstd:
            return "lz4" if allow_lz4 else "none"
        if low.startswith("lz4") and not allow_lz4:
            return "zstd" if allow_zstd else "none"
        return val

    out: list[str] = []
    i = 0
    while i < len(flags):
        tok = str(flags[i])
        if "=" in tok and tok.startswith("--"):
            name, val = tok.split("=", 1)
            if _is_dropped(name):
                i += 1
                continue
            if name == "--compress":
                val = _downgrade_comp(val)
            out.append(f"{name}={val}")
            i += 1
            continue

        if tok in _TWO_TOKEN_FLAGS and i + 1 < len(flags):
            val = str(flags[i + 1])
            if _is_dropped(tok):
                i += 2
                continue
            if tok in ("-c", "--compress"):
                val = _downgrade_comp(val)
            out.extend([tok, val])
            i += 2
            continue

        if _is_dropped(tok):
            i += 1
            continue
        out.append(tok)
        i += 1

    return out


def filter_env_for_remote_capabilities(
    remote_env: Union[str, Mapping[str, str]],
    remote_caps: Optional[Mapping[str, Any]] = None,
) -> Union[str, dict[str, str]]:
    """Strip PiX-OS-specific or unsupported remote env vars for ``remote_caps``."""
    if not remote_caps:
        return dict(remote_env) if isinstance(remote_env, Mapping) else str(remote_env or "")

    pixos_ok = remote_caps.get("pixos_features", True) is not False
    unsupported_env = set(remote_caps.get("unsupported_env") or ())

    def _keep(key: str) -> bool:
        if key in unsupported_env:
            return False
        if not pixos_ok and key.startswith("PIXOS_"):
            return False
        return True

    if isinstance(remote_env, Mapping):
        return {str(k): str(v) for k, v in remote_env.items() if _keep(str(k))}

    tokens = shlex.split(remote_env or "")
    kept: list[str] = []
    for tok in tokens:
        if "=" in tok:
            key = tok.split("=", 1)[0]
            if not _keep(key):
                continue
        kept.append(tok)
    return " ".join(kept)


def _probe_waypipe_version(
    host: Optional[str],
    *,
    timeout: int = 10,
    run_fn: Optional[Callable[..., Any]] = None,
) -> tuple[str, dict[str, Any], str]:
    runner = run_fn or subprocess.run
    try:
        if host:
            cmd = [
                "ssh",
                *build_control_ssh_opts(),
                host,
                "export PATH=\"$HOME/.local/bin:$PATH\"; waypipe --version 2>&1",
            ]
        else:
            cmd = ["waypipe", "--version"]
        res = runner(cmd, capture_output=True, text=True, timeout=timeout)
        out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        if res.returncode == 0 and out:
            caps = parse_waypipe_version_capabilities(out)
            return (caps.get("raw") or out.splitlines()[0], caps, "")
        return ("", {}, out[:200] or f"rc={res.returncode}")
    except Exception as e:
        return ("", {}, str(e)[:200])


def run_waypipe_doctor(
    host: Optional[str] = None,
    *,
    timeout: int = 10,
    env: Optional[Mapping[str, str]] = None,
    run_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """Collect local (and optional remote) Waypipe health & capability diagnostics."""
    local_ver, local_caps, local_err = _probe_waypipe_version(None, timeout=timeout, run_fn=run_fn)

    remote_ver: Optional[str] = None
    remote_caps: Optional[dict[str, Any]] = None
    remote_err: str = ""
    clean_host = (host or "").strip() or None
    if clean_host:
        rv, rcaps, rerr = _probe_waypipe_version(clean_host, timeout=timeout, run_fn=run_fn)
        remote_ver = rv or None
        remote_caps = rcaps or None
        remote_err = rerr

    try:
        import waypipe_device_env as _wde
        gpu_vendor = _wde.detect_gpu_vendor()
    except Exception:
        gpu_vendor = "unknown"

    drm_nodes = sorted(glob.glob("/dev/dri/renderD*"))

    comp_info: dict[str, Any] = {"name": "generic", "available": False, "displays": []}
    try:
        import waypipe_compositor as _wc
        comp = _wc.detect_compositor(env=env)
        comp_info = {
            "name": comp.name,
            "available": bool(comp.is_available(env=env)),
            "displays": comp.discover_displays(env=env),
        }
    except Exception:
        pass

    tailscale_info: dict[str, Any] = {"via": "local" if not clean_host else "unknown", "rtt_ms": 0.0 if not clean_host else None}
    if clean_host and _wtp is not None:
        try:
            via = _wtp.classify_tailnet_path(clean_host) if hasattr(_wtp, "classify_tailnet_path") else "unknown"
            rtt = _wtp.measure_host_rtt_ms(clean_host) if hasattr(_wtp, "measure_host_rtt_ms") else None
            tailscale_info = {"via": via, "rtt_ms": rtt}
        except Exception:
            pass

    rtp_opus_ok = False
    try:
        import waypipe_audio_transport as _wat
        rtp_opus_ok = bool(_wat.local_rtp_opus_available())
    except Exception:
        pass
    pactl_ok = shutil.which("pactl") is not None
    pipewire_rtp = {
        "ready": bool(rtp_opus_ok and pactl_ok),
        "rtp_opus_available": rtp_opus_ok,
        "pactl_available": pactl_ok,
    }

    pixos_features = {
        "single_rtt_bootstrap": True,
        "control_master_split": True,
        "compositor_abstraction": True,
        "capability_handshake": True,
        "pipewire_rtp_opus": rtp_opus_ok,
        "video": bool(local_caps.get("video", False)),
        "dmabuf": bool(local_caps.get("dmabuf", False)),
        "zstd": bool(local_caps.get("zstd", False)),
        "lz4": bool(local_caps.get("lz4", False)),
        "secctx": bool(local_caps.get("secctx", False)),
    }

    return {
        "ok": bool(local_ver) and (clean_host is None or bool(remote_ver)),
        "host": clean_host,
        "waypipe_version": {
            "local": local_ver,
            "remote": remote_ver,
            "local_error": local_err,
            "remote_error": remote_err,
        },
        "local_capabilities": local_caps,
        "remote_capabilities": remote_caps,
        "gpu_vendor": gpu_vendor,
        "drm_render_nodes": drm_nodes,
        "compositor": comp_info,
        "tailscale": tailscale_info,
        "pipewire_rtp": pipewire_rtp,
        "pixos_features": pixos_features,
    }
