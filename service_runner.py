"""Shared supervisor for remote Colab services (vLLM, ComfyUI, Diffusers).

Guarantees split logs, atomic status.json phase tracking, proxy-free loopback
health checks, and fail-fast child-exit detection using Python stdlib only.
"""
from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional


def no_proxy_opener() -> urllib.request.OpenerDirector:
    """Return a urllib opener that never routes loopback through http_proxy."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def sanitized_child_env(extra: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Build child env with unbuffered Python and loopback NO_PROXY."""
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"
    existing = env.get("NO_PROXY") or env.get("no_proxy") or ""
    parts = [p.strip() for p in existing.split(",") if p.strip()]
    for host in ("127.0.0.1", "localhost", "::1"):
        if host not in parts:
            parts.append(host)
    joined = ",".join(parts)
    env["NO_PROXY"] = joined
    env["no_proxy"] = joined
    if extra:
        env.update(extra)
    return env


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@dataclass
class ServicePaths:
    name: str
    base_dir: Path = field(default_factory=lambda: Path("/tmp"))

    @property
    def status_json(self) -> Path:
        return self.base_dir / f"pixos_{self.name}.status.json"

    @property
    def bridge_log(self) -> Path:
        return self.base_dir / f"pixos_{self.name}.bridge.log"

    @property
    def engine_log(self) -> Path:
        return self.base_dir / f"pixos_{self.name}.engine.log"

    @property
    def pid_file(self) -> Path:
        return self.base_dir / f"pixos_{self.name}.pid"


class ServiceSupervisor:
    """Supervises one engine child process with structured phase telemetry."""

    def __init__(self, name: str, endpoint: str, base_dir: Optional[Path] = None):
        self.paths = ServicePaths(name=name, base_dir=base_dir or Path("/tmp"))
        self.endpoint = endpoint.rstrip("/")
        self.started_at = time.time()
        self.child: Optional[subprocess.Popen] = None
        self._opener = no_proxy_opener()
        self.paths.base_dir.mkdir(parents=True, exist_ok=True)
        self.paths.pid_file.write_text(f"{os.getpid()}\n", encoding="utf-8")

    def log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S", time.gmtime())
        line = f"[bridge {ts}] {msg}\n"
        with self.paths.bridge_log.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
        sys.stdout.write(line)
        sys.stdout.flush()

    def set_phase(self, phase: str, *, last_error: str = "", extra: Optional[dict] = None) -> None:
        state = {
            "service": self.paths.name,
            "phase": phase,
            "pid": os.getpid(),
            "child_pid": self.child.pid if self.child else None,
            "child_rc": self.child.poll() if self.child else None,
            "endpoint": self.endpoint,
            "started_at": round(self.started_at, 3),
            "updated_at": round(time.time(), 3),
            "elapsed_s": round(time.time() - self.started_at, 2),
            "last_error": last_error,
            "bridge_log": str(self.paths.bridge_log),
            "engine_log": str(self.paths.engine_log),
        }
        if extra:
            state.update(extra)
        atomic_write_json(self.paths.status_json, state)

    def spawn(self, cmd: list[str], extra_env: Optional[dict[str, str]] = None) -> subprocess.Popen:
        self.set_phase("booting", extra={"cmd": cmd})
        self.log(f"spawning engine: {' '.join(shlex.quote(c) for c in cmd)}")
        eng_fh = self.paths.engine_log.open("ab")
        self.child = subprocess.Popen(
            cmd,
            stdout=eng_fh,
            stderr=subprocess.STDOUT,
            env=sanitized_child_env(extra_env),
            start_new_session=True,
            close_fds=True,
        )
        eng_fh.close()
        self.set_phase("waiting_ready")
        self.log(f"engine pid={self.child.pid} -> {self.paths.engine_log}")
        return self.child

    def wait_ready(
        self,
        health_path: str = "/v1/models",
        *,
        timeout_s: float = 600.0,
        poll_s: float = 2.0,
        req_timeout_s: float = 5.0,
        validator: Optional[Callable[[bytes], bool]] = None,
    ) -> bytes:
        url = f"{self.endpoint}{health_path}"
        deadline = time.monotonic() + timeout_s
        last_err = ""
        last_log_t = 0.0

        while time.monotonic() < deadline:
            if self.child is not None:
                rc = self.child.poll()
                if rc is not None:
                    err = f"engine exited prematurely with rc={rc}"
                    self.log(err)
                    self.set_phase("failed", last_error=err)
                    raise RuntimeError(err)
            try:
                req = urllib.request.Request(url, method="GET")
                with self._opener.open(req, timeout=req_timeout_s) as resp:
                    body = resp.read()
                    if resp.status == 200 and (validator is None or validator(body)):
                        self.log(f"ready on {url} ({len(body)} bytes)")
                        self.set_phase("probing")
                        return body
                    last_err = f"HTTP {resp.status} validation failed"
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"

            now = time.monotonic()
            if now - last_log_t >= 15.0:
                self.log(f"waiting_ready ({url}): {last_err}")
                self.set_phase("waiting_ready", last_error=last_err)
                last_log_t = now
            time.sleep(min(poll_s, max(0.05, deadline - time.monotonic())))

        err = f"wait_ready timed out after {timeout_s}s ({url}); last_error={last_err}"
        self.log(err)
        self.set_phase("failed", last_error=err)
        raise TimeoutError(err)

    def http_json(self, path: str, payload: dict, *, timeout_s: float = 60.0) -> dict:
        url = f"{self.endpoint}{path}"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._opener.open(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def stop_child(self, grace_s: float = 5.0) -> None:
        if self.child is None or self.child.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(self.child.pid), signal.SIGTERM)
            self.child.wait(timeout=grace_s)
        except Exception:
            try:
                os.killpg(os.getpgid(self.child.pid), signal.SIGKILL)
            except Exception:
                pass


def build_diag_cmd(name: str, base_dir: str = "/tmp", engine_tail: int = 40) -> str:
    """One-shot shell command to dump full service state before teardown."""
    p = ServicePaths(name=name, base_dir=Path(base_dir))
    return (
        f"echo '=== STATUS ==='; cat {shlex.quote(str(p.status_json))} 2>&1 || true; "
        f"echo '=== BRIDGE LOG ==='; cat {shlex.quote(str(p.bridge_log))} 2>&1 || true; "
        f"echo '=== ENGINE TAIL ==='; tail -n {int(engine_tail)} {shlex.quote(str(p.engine_log))} 2>&1 || true; "
        f"echo '=== LISTEN ==='; (ss -tlnp 2>/dev/null || netstat -tlnp 2>/dev/null || true); "
        f"echo '=== PS ==='; ps -eo pid,ppid,pcpu,pmem,etime,cmd | grep -E 'python|vllm|comfy|diffusers' | grep -v grep || true"
    )
