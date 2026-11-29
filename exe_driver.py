"""Persistent Linux VM ServiceDriver backed by exe.dev (SSH-only, 100% stdlib).

Uses `ssh exe.dev ls --json` / `new` / `rm` so always-on control surfaces (Nod,
Paseo, T3 Code, Herdr core, Pi Durable) stay alive when laptop `tp` sleeps.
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


class ExeDevServiceDriver:
    """Tier-2.5 persistent VM ServiceDriver via `ssh exe.dev`."""

    driver_name = "exe_dev"

    def __init__(
        self,
        *,
        ssh_host: str = "exe.dev",
        which: Callable[[str], Optional[str]] = shutil.which,
        runner: Runner = _default_runner,
    ):
        self._ssh_host = ssh_host
        self._which = which
        self._runner = runner

    def _ssh(self, remote_args: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", self._ssh_host, *remote_args]
        return self._runner(cmd, timeout)

    def doctor(self) -> dict[str, Any]:
        if not self._which("ssh"):
            return {"driver": self.driver_name, "ok": False, "vms": [], "issues": ["ssh_not_found"]}
        res = self._ssh(["ls", "--json"], 15)
        if res.returncode != 0:
            return {
                "driver": self.driver_name,
                "ok": False,
                "vms": [],
                "issues": [res.stderr.strip() or f"ssh_exe_dev_failed_rc_{res.returncode}"],
            }
        try:
            data = json.loads(res.stdout.strip() or "{}")
            vms = data.get("vms") if isinstance(data, dict) else []
        except Exception:
            vms = []
        return {"driver": self.driver_name, "ok": True, "vm_count": len(vms), "vms": vms, "issues": []}

    def start(self, spec: ServiceSpec) -> ServiceHandle:
        vm_name = (spec.extra or {}).get("vm_name") or f"pixos-{spec.name}"
        res = self._ssh(["new", "--name", vm_name, "--json"], 60)
        if res.returncode != 0:
            raise RuntimeError(f"exe.dev new failed (rc={res.returncode}): {res.stderr.strip()}")
        info: dict[str, Any] = {}
        try:
            info = json.loads(res.stdout.strip() or "{}")
        except Exception:
            pass
        https_url = str(info.get("https_url") or f"https://{vm_name}.exe.xyz")
        ssh_dest = str(info.get("ssh_dest") or f"{vm_name}.exe.xyz")
        return ServiceHandle(
            service_id=vm_name,
            name=spec.name,
            driver=self.driver_name,
            endpoint=https_url,
            status="running",
            meta={"ssh_dest": ssh_dest, "https_url": https_url, "vm": info},
        )

    def status(self, handle: ServiceHandle) -> dict[str, Any]:
        doc = self.doctor()
        match = next((v for v in doc.get("vms", []) if v.get("name") == handle.service_id), None)
        return {
            "service_id": handle.service_id,
            "driver": self.driver_name,
            "endpoint": handle.endpoint,
            "running": match is not None,
            "vm": match,
        }

    def logs(self, handle: ServiceHandle, tail: int = 60) -> str:
        dest = handle.meta.get("ssh_dest") or f"{handle.service_id}.exe.xyz"
        res = self._runner(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", dest, f"journalctl -n {int(tail)} --no-pager 2>&1 || true"],
            20,
        )
        return (res.stdout or "") + (res.stderr or "")

    def stop(self, handle: ServiceHandle) -> None:
        self._ssh(["rm", handle.service_id], 30)
