"""Container ServiceDriver targeting Kiri (preferred) or Docker Engine API.

Kiri speaks the Docker Engine API (`kiri run`, `kiri ps`, `kiri logs`,
`kiri doctor --json`, `kiri share`) and exposes `http://<name>.kiri.local`.
Falls back cleanly to standard `docker` CLI with zero code changes.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any, Callable, Optional

from compute.service_driver import ServiceHandle, ServiceSpec

Runner = Callable[[list[str], int], subprocess.CompletedProcess]


def _default_runner(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


class ContainerServiceDriver:
    """Runs PixOS services in local/fleet containers via Kiri or Docker."""

    def __init__(
        self,
        engine: str = "auto",  # "auto" | "kiri" | "docker"
        *,
        which: Callable[[str], Optional[str]] = shutil.which,
        runner: Runner = _default_runner,
    ):
        self._requested_engine = engine
        self._which = which
        self._runner = runner
        self.engine = self._resolve_engine()
        self.driver_name = self.engine or "container"

    def _resolve_engine(self) -> Optional[str]:
        if self._requested_engine in ("kiri", "docker"):
            return self._requested_engine if self._which(self._requested_engine) else None
        if self._which("kiri"):
            return "kiri"
        if self._which("docker"):
            return "docker"
        return None

    def _cli(self) -> list[str]:
        if not self.engine:
            raise RuntimeError("No container runtime installed (install Kiri or Docker)")
        return [self.engine]

    def doctor(self) -> dict[str, Any]:
        if not self.engine:
            return {
                "driver": "container",
                "engine": None,
                "ok": False,
                "supports_share": False,
                "issues": ["neither_kiri_nor_docker_found_in_PATH"],
            }
        if self.engine == "kiri":
            res = self._runner(["kiri", "doctor", "--json"], 15)
            parsed = {}
            try:
                parsed = json.loads(res.stdout.strip() or "{}")
            except Exception:
                parsed = {"raw": res.stdout.strip()}
            return {
                "driver": "kiri",
                "engine": "kiri",
                "ok": res.returncode == 0,
                "supports_share": True,
                "details": parsed,
                "issues": [] if res.returncode == 0 else [res.stderr.strip() or "kiri_doctor_failed"],
            }

        res = self._runner(["docker", "info", "--format", "{{json .ServerVersion}}"], 15)
        return {
            "driver": "docker",
            "engine": "docker",
            "ok": res.returncode == 0,
            "supports_share": False,
            "details": {"server_version": res.stdout.strip().strip('"')},
            "issues": [] if res.returncode == 0 else [res.stderr.strip() or "docker_daemon_unreachable"],
        }

    def start(self, spec: ServiceSpec) -> ServiceHandle:
        if not spec.image:
            raise ValueError(f"ServiceSpec({spec.name}) requires an image for container driver")
        cname = f"pixos-{spec.name}"
        host_port = spec.host_port or spec.container_port
        cmd = [
            *self._cli(), "run", "-d", "--rm",
            "--name", cname,
            "-p", f"127.0.0.1:{host_port}:{spec.container_port}",
            "-e", "NO_PROXY=127.0.0.1,localhost,::1",
            "-e", "PYTHONUNBUFFERED=1",
        ]
        for k, v in sorted(spec.env.items()):
            cmd.extend(["-e", f"{k}={v}"])
        for host_path, cont_path in spec.mounts:
            cmd.extend(["-v", f"{host_path}:{cont_path}"])
        if spec.gpu_tier == "local":
            cmd.extend(["--gpus", "all"])
        cmd.append(spec.image)
        cmd.extend(spec.cmd)

        res = self._runner(cmd, 60)
        if res.returncode != 0:
            raise RuntimeError(f"{self.engine} run failed (rc={res.returncode}): {res.stderr.strip()}")
        cid = res.stdout.strip().splitlines()[-1].strip() if res.stdout.strip() else cname
        local_domain = f"http://{cname}.kiri.local" if self.engine == "kiri" else ""
        return ServiceHandle(
            service_id=cname,
            name=spec.name,
            driver=self.engine or "container",
            endpoint=f"http://127.0.0.1:{host_port}",
            status="running",
            container_id=cid,
            local_domain=local_domain,
            meta={"image": spec.image, "host_port": host_port},
        )

    def status(self, handle: ServiceHandle) -> dict[str, Any]:
        target = handle.container_id or handle.service_id
        res = self._runner([*self._cli(), "inspect", "--format", "{{json .State}}", target], 10)
        if res.returncode != 0:
            return {"service_id": handle.service_id, "running": False, "error": res.stderr.strip()}
        try:
            state = json.loads(res.stdout.strip())
        except Exception:
            state = {"raw": res.stdout.strip()}
        return {
            "service_id": handle.service_id,
            "driver": handle.driver,
            "endpoint": handle.endpoint,
            "local_domain": handle.local_domain,
            "running": bool(state.get("Running", False)),
            "state": state,
        }

    def logs(self, handle: ServiceHandle, tail: int = 60) -> str:
        target = handle.container_id or handle.service_id
        res = self._runner([*self._cli(), "logs", "--tail", str(int(tail)), target], 15)
        return (res.stdout or "") + (res.stderr or "")

    def stop(self, handle: ServiceHandle) -> None:
        target = handle.container_id or handle.service_id
        self._runner([*self._cli(), "rm", "-f", target], 20)

    def share(self, handle: ServiceHandle) -> dict[str, Any]:
        """Expose a running Kiri container via built-in `kiri share`."""
        if self.engine != "kiri":
            raise RuntimeError("Built-in share tunnel requires engine='kiri'")
        res = self._runner(["kiri", "share", handle.service_id, "--json"], 20)
        if res.returncode != 0:
            raise RuntimeError(f"kiri share failed: {res.stderr.strip()}")
        try:
            return json.loads(res.stdout.strip())
        except Exception:
            return {"raw": res.stdout.strip()}
