"""Hardened git-worktree + Docker/Kiri sandbox for durable coding agents (stdlib only).

Mounts ONLY the isolated task worktree at /work (never $HOME, ~/.ssh, ~/.config/pix,
or docker.sock), enforces --cap-drop=ALL / no-new-privileges / pids+memory limits,
and proxies inference through PixOS :8400 via host.docker.internal.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from compute.container_driver import ContainerServiceDriver

Runner = Callable[[list[str], int], subprocess.CompletedProcess]
FORBIDDEN_MOUNT_PARTS = (".ssh", ".config/pix", "docker.sock")


def _default_run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def safe_task_slug(task_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (task_id or "task").strip().lower()).strip("-")
    return slug or "task"


@dataclass
class SandboxSpec:
    task_id: str
    worktree_path: Path
    image: str = "python:3.12-slim"
    gateway_port: int = 8400
    network_mode: str = "bridge"  # "none" for offline lint/test, "bridge" for :8400 + registries
    memory: str = "4g"
    cpus: str = "2"
    pids_limit: int = 256
    read_only_root: bool = True
    extra_env: Optional[dict[str, str]] = field(default=None)


def build_sandbox_run_cmd(
    spec: SandboxSpec,
    cmd_args: list[str],
    *,
    engine: str = "docker",
) -> list[str]:
    """Build a hardened container run command with zero host-secret mounts."""
    wt = str(spec.worktree_path.resolve())
    for bad in FORBIDDEN_MOUNT_PARTS:
        if bad in wt:
            raise ValueError(f"Refusing to mount sensitive path containing {bad!r}: {wt}")
    if spec.network_mode not in ("none", "bridge"):
        raise ValueError(f"Unsupported sandbox network_mode: {spec.network_mode!r}")

    slug = safe_task_slug(spec.task_id)
    cmd = [
        engine, "run", "--rm",
        "--name", f"pixos-sbx-{slug}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        f"--pids-limit={int(spec.pids_limit)}",
        f"--memory={spec.memory}",
        f"--cpus={spec.cpus}",
        "--network", spec.network_mode,
        "-w", "/work",
        "-v", f"{wt}:/work:rw",
    ]
    if spec.read_only_root:
        cmd.extend(["--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=512m"])
    if spec.network_mode == "bridge":
        cmd.extend([
            "--add-host=host.docker.internal:host-gateway",
            "-e", f"OPENAI_BASE_URL=http://host.docker.internal:{int(spec.gateway_port)}/v1",
            "-e", f"PIXOS_CALLER=sandbox-{slug}",
        ])
    cmd.extend(["-e", "NO_PROXY=127.0.0.1,localhost,host.docker.internal"])
    for k, v in sorted((spec.extra_env or {}).items()):
        cmd.extend(["-e", f"{k}={v}"])
    cmd.append(spec.image)
    cmd.extend(cmd_args)
    return cmd


def run_in_sandbox(
    spec: SandboxSpec,
    cmd_args: list[str],
    *,
    engine: str = "auto",
    driver: Optional[ContainerServiceDriver] = None,
    runner: Runner = _default_run,
    timeout: int = 300,
) -> dict[str, Any]:
    drv = driver or ContainerServiceDriver(engine, runner=runner)
    if not drv.engine:
        raise RuntimeError("No container engine available (install Docker or Kiri)")
    cmd = build_sandbox_run_cmd(spec, cmd_args, engine=drv.engine)
    res = runner(cmd, timeout)
    return {
        "ok": res.returncode == 0,
        "engine": drv.engine,
        "returncode": res.returncode,
        "stdout": res.stdout,
        "stderr": res.stderr,
    }
