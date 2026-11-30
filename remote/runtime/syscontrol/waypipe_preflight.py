"""Preflight, stale-lock cleanup, and remote session/PID management for Waypipe.

Extracted from waypipe_dbus_service.py so launchers and tests can share
pure script builders and remote process helpers without importing the D-Bus daemon.
"""

from __future__ import annotations

import os
import shlex
import socket
import subprocess
import sys
from typing import Any, Callable, Optional, Sequence

try:
    from waypipe_transport_policy import get_control_ssh_flags, get_ssh_config_flags
except ImportError:
    def get_ssh_config_flags() -> list[str]:
        return [
            "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "Compression=no",
            "-o", "ControlMaster=no",
        ]

    def get_control_ssh_flags() -> list[str]:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        return [
            "-o", "ConnectTimeout=10",
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ControlMaster=auto",
            "-o", f"ControlPath={runtime_dir}/syscontrol-ssh-%r@%h:%p",
            "-o", "ControlPersist=10m",
        ]


def _svc_attr(name: str, default):
    """Look up an attribute on waypipe_dbus_service if loaded (supports mock.patch on svc)."""
    svc = sys.modules.get("waypipe_dbus_service")
    if svc is not None and hasattr(svc, name):
        return getattr(svc, name)
    return default


def _run_target_script(
    target_host: str,
    script: str,
    timeout: int,
    *,
    is_local_fn: Optional[Callable[[str], bool]] = None,
    run_fn: Optional[Callable[..., Any]] = None,
    control_ssh_flags_fn: Optional[Callable[[], Sequence[str]]] = None,
):
    """Execute a shell script locally or over SSH with explicit DI or _svc_attr fallback."""
    resolved_is_local = is_local_fn if is_local_fn is not None else _svc_attr("is_local_fleet_host", is_local_fleet_host)
    resolved_run = run_fn if run_fn is not None else _svc_attr("subprocess", subprocess).run
    resolved_ctrl_flags = (
        control_ssh_flags_fn
        if control_ssh_flags_fn is not None
        else _svc_attr("get_control_ssh_flags", get_control_ssh_flags)
    )
    if resolved_is_local(target_host):
        return resolved_run(["sh", "-c", script], capture_output=True, text=True, timeout=timeout)
    return resolved_run(
        ["ssh", *resolved_ctrl_flags(), target_host, script],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def is_local_fleet_host(target_host: str | None) -> bool:
    """True when target_host is this machine (scan locally, no SSH)."""
    h = (target_host or "").strip().lower()
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        local = socket.gethostname().lower()
    except Exception:
        return False
    return h in (local, local.split(".")[0])


# Single-instance lock files per app. Stale locks (owner pid dead) are
# cleared before launch; running apps keep theirs, since a second
# instance would corrupt the profile or hang on the socket. Styles:
# "singleton" (chromium/electron: SingletonLock symlink "host-PID") and
# "mozilla" (firefox/zen: lock files + live-process check).
APP_LOCK_FILES = {
    "chromium": {
        "style": "singleton",
        "lock": "~/.config/chromium/SingletonLock",
        "paths": [
            "~/.config/chromium/SingletonLock",
            "~/.config/chromium/SingletonCookie",
            "~/.config/chromium/SingletonSocket",
            "/tmp/.org.chromium.Chromium.*",
        ],
    },
    "chromium-browser": {
        "style": "singleton",
        "lock": "~/.config/chromium/SingletonLock",
        "paths": [
            "~/.config/chromium/SingletonLock",
            "~/.config/chromium/SingletonCookie",
            "~/.config/chromium/SingletonSocket",
            "/tmp/.org.chromium.Chromium.*",
        ],
    },
    "google-chrome": {
        "style": "singleton",
        "lock": "~/.config/google-chrome/SingletonLock",
        "paths": [
            "~/.config/google-chrome/SingletonLock",
            "~/.config/google-chrome/SingletonCookie",
            "~/.config/google-chrome/SingletonSocket",
        ],
    },
    "google-chrome-stable": {
        "style": "singleton",
        "lock": "~/.config/google-chrome/SingletonLock",
        "paths": [
            "~/.config/google-chrome/SingletonLock",
            "~/.config/google-chrome/SingletonCookie",
            "~/.config/google-chrome/SingletonSocket",
        ],
    },
    "obsidian": {
        "style": "singleton",
        "lock": "~/.config/obsidian/SingletonLock",
        "paths": [
            "~/.config/obsidian/SingletonLock",
            "~/.config/obsidian/SingletonCookie",
            "~/.config/obsidian/SingletonSocket",
        ],
    },
    "code": {
        "style": "singleton",
        "lock": "~/.config/Code/SingletonLock",
        "paths": [
            "~/.config/Code/SingletonLock",
            "~/.config/Code/SingletonCookie",
            "~/.config/Code/SingletonSocket",
        ],
    },
    "firefox": {
        "style": "mozilla",
        "process": "firefox",
        "paths": [
            "~/.mozilla/firefox/*/lock",
            "~/.mozilla/firefox/*/parent.lock",
            "~/.mozilla/firefox/*/.parentlock",
        ],
    },
    "zen": {
        "style": "mozilla",
        "process": "zen",
        "paths": [
            "~/.zen/*/lock",
            "~/.zen/*/parent.lock",
            "~/.zen/*/*/lock",
            "~/.zen/*/*/parent.lock",
        ],
    },
}

CRASH_SIGNALS = {132, 134, 136, 139}  # SIGILL, SIGABRT, SIGFPE, SIGSEGV


def build_lock_cleanup_script(app_base: str) -> str:
    """Bash snippet clearing single-instance locks iff the owner is dead.

    Prints CLEARED, RUNNING[:pid], or nothing for unknown apps. Runs
    through ssh (or sh -c locally); globs stay unquoted for remote
    expansion. Pure; see test_launch_preflight.
    """
    spec = APP_LOCK_FILES.get((app_base or "").lower())
    if spec is None:
        return ""
    paths = " ".join(spec["paths"])
    if spec["style"] == "singleton":
        return (
            f"L=$(readlink {spec['lock']} 2>/dev/null); P=${{L##*-}}; "
            "if [ -z \"$L\" ] || ! ps -p \"$P\" >/dev/null 2>&1; then "
            f"rm -rf {paths} 2>/dev/null; echo CLEARED; "
            "else echo \"RUNNING:$P\"; fi"
        )
    return (
        f"if pgrep -x \"{spec['process']}\" >/dev/null 2>&1; then echo RUNNING; "
        f"else rm -f {paths} 2>/dev/null; echo CLEARED; fi"
    )


def parse_lock_cleanup_output(text: str) -> tuple[str, str]:
    """Parse build_lock_cleanup_script output into (status, detail)."""
    out = (text or "").strip()
    if out.startswith("RUNNING:"):
        return ("running", out.split("RUNNING:", 1)[1].strip())
    if "RUNNING" in out:
        return ("running", "")
    if "CLEARED" in out:
        return ("cleared", "")
    return ("error", out[:200])


def clear_stale_locks(
    target_host: str,
    app_base: str,
    timeout: int = 10,
    *,
    is_local_fn: Optional[Callable[[str], bool]] = None,
    run_fn: Optional[Callable[..., Any]] = None,
    control_ssh_flags_fn: Optional[Callable[[], Sequence[str]]] = None,
) -> dict:
    """Clear dead-owner locks on target host; never touches live apps.

    Returns {"status": cleared|running|skipped|error, ...}. Best-effort:
    any transport failure yields error and the launch proceeds.
    """
    script = build_lock_cleanup_script(app_base)
    if not script:
        return {"status": "skipped", "app": app_base or ""}
    try:
        res = _run_target_script(
            target_host,
            script,
            timeout,
            is_local_fn=is_local_fn,
            run_fn=run_fn,
            control_ssh_flags_fn=control_ssh_flags_fn,
        )
    except Exception as e:
        return {"status": "error", "app": app_base, "detail": str(e)[:200]}
    status, detail = parse_lock_cleanup_output(res.stdout)
    return {"status": status, "app": app_base, "detail": detail}


def remote_pid_is_our_waypipe_app(
    target_host: str,
    pid,
    timeout: int = 10,
    *,
    is_local_fn: Optional[Callable[[str], bool]] = None,
    run_fn: Optional[Callable[..., Any]] = None,
    control_ssh_flags_fn: Optional[Callable[[], Sequence[str]]] = None,
) -> bool:
    """True when remote pid belongs to one of our waypipe launches."""
    try:
        pid_int = int(str(pid).strip())
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    check = (
        f"P={pid_int}; OURS=0; "
        "while [ \"$P\" -gt 1 ] 2>/dev/null; do "
        "A=$(tr '\\0' ' ' < /proc/$P/cmdline 2>/dev/null); "
        "case \"$A\" in *waypipe*|*\"cgs \"*) OURS=1; break;; esac; "
        "P=$(awk '{print $4}' /proc/$P/stat 2>/dev/null); "
        "case \"$P\" in ''|*[!0-9]*) break;; esac; "
        "done; if [ \"$OURS\" = 1 ]; then echo OURS; else echo FOREIGN; fi"
    )
    try:
        res = _run_target_script(
            target_host,
            check,
            timeout,
            is_local_fn=is_local_fn,
            run_fn=run_fn,
            control_ssh_flags_fn=control_ssh_flags_fn,
        )
    except Exception:
        return False
    return "OURS" in (res.stdout or "")


def kill_remote_session_tree(
    target_host: str,
    session_id: str,
    timeout: int = 15,
    *,
    is_local_fn: Optional[Callable[[str], bool]] = None,
    run_fn: Optional[Callable[..., Any]] = None,
    control_ssh_flags_fn: Optional[Callable[[], Sequence[str]]] = None,
) -> tuple[int, int]:
    """Reap a session's remote waypipe tree on target_host."""
    if not session_id or not target_host:
        return (0, 0)
    script = (
        f"T1=\"pulse-waypipe-\"; T2=\"{session_id}.sock\"; TOKEN=\"$T1$T2\"; "
        "desc() { echo \"$1\"; for C in $(ps --ppid \"$1\" -o pid= 2>/dev/null); do desc \"$C\"; done; }; "
        "ROOTS=\"\"; "
        f"for P in $(pgrep -f \"[p]ulse-waypipe-{session_id}.sock\" 2>/dev/null); do "
        "[ \"$P\" = \"$$\" ] && continue; "
        "C=$(tr '\\0' ' ' < /proc/$P/cmdline 2>/dev/null); "
        "case \"$C\" in *waypipe*\"$TOKEN\"*) ROOTS=\"$ROOTS $P\";; esac; "
        "done; "
        "VICTIMS=\"\"; "
        "for R in $ROOTS; do VICTIMS=\"$VICTIMS $(desc $R)\"; done; "
        "REAPED=0; "
        "for V in $VICTIMS; do [ \"$V\" = \"$$\" ] && continue; "
        "kill $V 2>/dev/null && REAPED=$((REAPED+1)); done; "
        "sleep 2; "
        "for V in $VICTIMS; do [ \"$V\" = \"$$\" ] && continue; "
        "kill -9 $V 2>/dev/null; done; "
        "sleep 1; "
        "LEFT=0; "
        f"for P in $(pgrep -f \"[p]ulse-waypipe-{session_id}.sock\" 2>/dev/null); do "
        "[ \"$P\" = \"$$\" ] && continue; LEFT=$((LEFT+1)); done; "
        "echo \"REAPED:$REAPED LEFT:$LEFT\""
    )
    try:
        res = _run_target_script(
            target_host,
            script,
            timeout,
            is_local_fn=is_local_fn,
            run_fn=run_fn,
            control_ssh_flags_fn=control_ssh_flags_fn,
        )
    except Exception as e:
        print(f"[WaypipeService] Remote session-tree reap failed: {e}")
        return (0, -1)
    reaped, left = 0, -1
    try:
        for part in (res.stdout or "").strip().split():
            if part.startswith("REAPED:"):
                reaped = int(part.split(":", 1)[1])
            elif part.startswith("LEFT:"):
                left = int(part.split(":", 1)[1])
    except (TypeError, ValueError):
        pass
    return (reaped, left)


def kill_remote_pid(
    target_host: str,
    pid,
    timeout: int = 10,
    *,
    is_local_fn: Optional[Callable[[str], bool]] = None,
    run_fn: Optional[Callable[..., Any]] = None,
    control_ssh_flags_fn: Optional[Callable[[], Sequence[str]]] = None,
) -> bool:
    """SIGTERM then SIGKILL a remote pid; True when it is gone. Best-effort."""
    try:
        pid_int = int(str(pid).strip())
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    script = (
        f"P={pid_int}; kill $P 2>/dev/null; sleep 1; "
        "if ps -p $P >/dev/null 2>&1; then kill -9 $P 2>/dev/null; sleep 1; fi; "
        "if ps -p $P >/dev/null 2>&1; then echo ALIVE; else echo GONE; fi"
    )
    try:
        res = _run_target_script(
            target_host,
            script,
            timeout,
            is_local_fn=is_local_fn,
            run_fn=run_fn,
            control_ssh_flags_fn=control_ssh_flags_fn,
        )
    except Exception:
        return False
    return "GONE" in (res.stdout or "")


def wayland_env_extras(app_base: str) -> str:
    """Extra remote env exports Wayland needs per app family (pure)."""
    if (app_base or "").lower() in ("firefox", "zen"):
        return "MOZ_ENABLE_WAYLAND=1 "
    return ""


def build_preflight_script(app_bin: str, probe_version: bool = True) -> str:
    """One-ssh launch preflight: binary, optional --version crash probe, waypipe.

    Prints BIN:<path|empty>, VER_RC:<rc|skip>, VER_OUT:<first bytes>,
    WAYPIPE:<yes|no>. Pure; see test_launch_preflight.
    """
    q = shlex.quote(app_bin)
    parts = [
        "export PATH=\"$HOME/.local/bin:$PATH\"",
        f"BIN=$(command -v {q} 2>/dev/null); echo \"BIN:$BIN\"",
    ]
    if probe_version:
        parts.append(
            "if [ -n \"$BIN\" ]; then "
            "timeout 10 \"$BIN\" --version >/tmp/wp-preflight.out 2>&1; "
            "echo \"VER_RC:$?\"; echo \"VER_OUT:$(head -c 300 /tmp/wp-preflight.out 2>/dev/null)\"; "
            "else echo \"VER_RC:skip\"; echo \"VER_OUT:\"; fi"
        )
    else:
        parts.append("echo \"VER_RC:skip\"; echo \"VER_OUT:\"")
    parts.append("WP_BIN=$(command -v waypipe 2>/dev/null); [ -n \"$WP_BIN\" ] && echo \"WAYPIPE:yes\" || echo \"WAYPIPE:no\"; echo \"WAYPIPE_BIN:$WP_BIN\"")
    return "; ".join(parts)


def build_combined_preflight_script(app_bin: str, app_base: str, probe_version: bool = False) -> str:
    """Combines lock cleanup and launch preflight into a single SSH round trip."""
    lock_script = build_lock_cleanup_script(app_base)
    preflight_script = build_preflight_script(app_bin, probe_version=probe_version)
    if lock_script:
        return f"{lock_script}; {preflight_script}"
    return preflight_script


def parse_preflight_output(text: str) -> dict:
    """Parse build_preflight_script output into a result dict (pure)."""
    res = {
        "binary": "",
        "ver_rc": None,
        "ver_out": "",
        "waypipe": False,
        "waypipe_bin": "",
        "crashed": False,
        "hung": False,
    }
    for line in (text or "").splitlines():
        line = line.strip()
        if line.startswith("BIN:"):
            res["binary"] = line[4:].strip()
        elif line.startswith("VER_RC:"):
            val = line[7:].strip()
            res["ver_rc"] = None if val in ("", "skip") else int(val) if val.lstrip("-").isdigit() else None
        elif line.startswith("VER_OUT:"):
            res["ver_out"] = line[8:][:300]
        elif line.startswith("WAYPIPE:"):
            res["waypipe"] = line[8:].strip() == "yes"
        elif line.startswith("WAYPIPE_BIN:"):
            res["waypipe_bin"] = line[12:].strip()
            if res["waypipe_bin"]:
                res["waypipe"] = True
    if res["ver_rc"] in CRASH_SIGNALS:
        res["crashed"] = True
    if res["ver_rc"] == 124:
        res["hung"] = True
    return res


def preflight_recommendation(pre: dict, app_base: str) -> str:
    """Human action line for a preflight result (pure)."""
    if not pre.get("binary"):
        return f"{app_base or 'app'} is not on PATH on the target host"
    if not pre.get("waypipe"):
        return "waypipe missing on target host: install waypipe or ~/.local/bin/waypipe"
    return "ready"


def preflight_warnings(pre: dict, app_base: str) -> list[str]:
    """Non-blocking warning lines for a preflight result (pure)."""
    warnings = []
    if pre.get("crashed"):
        warnings.append(
            f"{app_base} segfaults on --version (rc={pre.get('ver_rc')}): "
            "binary unstable, GUI may still run; consider reinstall"
        )
    if pre.get("hung"):
        warnings.append(f"{app_base} hangs on --version: check GPU lockup or stale mounts")
    return warnings


def run_launch_preflight(
    target_host: str,
    app_cmd: str,
    timeout: int = 20,
    probe_version: bool = True,
    combined: bool = False,
    *,
    is_local_fn: Optional[Callable[[str], bool]] = None,
    run_fn: Optional[Callable[..., Any]] = None,
    control_ssh_flags_fn: Optional[Callable[[], Sequence[str]]] = None,
) -> dict:
    """Full launch preflight: locks (auto-fix) + binary/version/waypipe.

    When combined=True, runs lock cleanup + preflight in a single SSH round trip.
    Returns a JSON-serializable dict; never raises (transport failure -> error).
    """
    app_cmd = (app_cmd or "").strip()
    try:
        toks = shlex.split(app_cmd)
    except ValueError:
        toks = app_cmd.split()
    app_bin = toks[0] if toks else ""
    app_base = os.path.basename(app_bin).lower()
    pre = {
        "binary": "",
        "ver_rc": None,
        "ver_out": "",
        "waypipe": False,
        "waypipe_bin": "",
        "crashed": False,
        "hung": False,
    }
    error = ""

    if combined:
        has_lock = bool(build_lock_cleanup_script(app_base))
        locks = {"status": "skipped", "app": app_base or ""}
        script = build_combined_preflight_script(app_bin, app_base, probe_version=probe_version) if app_bin else ""
        if script:
            try:
                res = _run_target_script(
                    target_host,
                    script,
                    timeout,
                    is_local_fn=is_local_fn,
                    run_fn=run_fn,
                    control_ssh_flags_fn=control_ssh_flags_fn,
                )
                stdout = res.stdout or ""
                if has_lock:
                    lock_lines = []
                    pre_lines = []
                    for line in stdout.splitlines():
                        s = line.strip()
                        if s.startswith(("BIN:", "VER_RC:", "VER_OUT:", "WAYPIPE:", "WAYPIPE_BIN:")):
                            pre_lines.append(line)
                        elif s:
                            lock_lines.append(line)
                    status, detail = parse_lock_cleanup_output("\n".join(lock_lines))
                    locks = {"status": status, "app": app_base, "detail": detail}
                    pre = parse_preflight_output("\n".join(pre_lines))
                else:
                    pre = parse_preflight_output(stdout)
            except Exception as e:
                error = str(e)[:200]
    else:
        locks = clear_stale_locks(
            target_host,
            app_base,
            timeout=min(timeout, 10),
            is_local_fn=is_local_fn,
            run_fn=run_fn,
            control_ssh_flags_fn=control_ssh_flags_fn,
        )
        script = build_preflight_script(app_bin, probe_version=probe_version) if app_bin else ""
        if script:
            try:
                res = _run_target_script(
                    target_host,
                    script,
                    timeout,
                    is_local_fn=is_local_fn,
                    run_fn=run_fn,
                    control_ssh_flags_fn=control_ssh_flags_fn,
                )
                pre = parse_preflight_output(res.stdout)
            except Exception as e:
                error = str(e)[:200]
    slim = {
        "binary": pre["binary"],
        "ver_rc": pre["ver_rc"],
        "crashed": pre["crashed"],
        "hung": pre["hung"],
        "waypipe": pre["waypipe"],
    }
    return {
        "host": target_host,
        "app": app_base,
        "locks": locks,
        "binary": pre["binary"],
        "version_rc": pre["ver_rc"],
        "version_output": pre["ver_out"],
        "crashed": pre["crashed"],
        "hung": pre["hung"],
        "waypipe_remote": pre["waypipe"],
        "waypipe_bin": pre.get("waypipe_bin", ""),
        "warnings": [] if error else preflight_warnings(slim, app_base),
        "recommendation": preflight_recommendation(slim, app_base) if not error else error,
        "error": error,
    }


def preflight_blocks(report: dict | None) -> bool:
    """True when a preflight report should veto the launch (pure)."""
    if not report or report.get("error"):
        return False
    return not report.get("binary") or not report.get("waypipe_remote")
