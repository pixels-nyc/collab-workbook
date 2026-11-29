"""Colab ServiceDriver backed by account_scope (lease locks) + service_runner."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from colab.account_scope import AccountLease, acquire_account_lease, doctor_accounts
from colab.service_runner import build_diag_cmd
from compute.service_driver import ServiceHandle, ServiceSpec

Runner = Callable[[list[str], dict[str, str], int], subprocess.CompletedProcess]


def _default_runner(cmd: list[str], env: dict[str, str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout, check=False)


class ColabServiceDriver:
    """Tier-3 ephemeral GPU ServiceDriver with strict per-account lease scoping."""

    driver_name = "colab"

    def __init__(
        self,
        *,
        pix_dir: Optional[Path] = None,
        runner: Runner = _default_runner,
    ):
        self._pix_dir = pix_dir or (Path.home() / ".config" / "pix")
        self._runner = runner
        self._leases: dict[str, AccountLease] = {}

    def doctor(self) -> dict[str, Any]:
        report = doctor_accounts(pix_dir=self._pix_dir, hydrate=True)
        return {
            "driver": self.driver_name,
            "ok": report["ok"],
            "eligible_count": report["eligible_count"],
            "accounts": report["accounts"],
            "issues": [] if report["ok"] else ["no_eligible_colab_accounts"],
        }

    def start(self, spec: ServiceSpec) -> ServiceHandle:
        tier = spec.gpu_tier or "T4"
        preferred = spec.extra.get("account") or None
        lease = acquire_account_lease(
            spec.name,
            tier=tier,
            preferred_email=preferred,
            pix_dir=self._pix_dir,
        )
        env = lease.scope.scoped_env()
        session = f"pixos-{spec.name}"
        cmd = [
            "pixos", "colab", "up",
            "--account", lease.scope.email,
            "--name", session,
            "--gpu", tier,
            "--no-drive",
        ]
        res = self._runner(cmd, env, 180)
        if res.returncode != 0:
            lease.release()
            raise RuntimeError(
                f"colab up failed for account={lease.scope.slug} tier={tier}: {res.stderr.strip()}"
            )

        self._leases[session] = lease
        return ServiceHandle(
            service_id=session,
            name=spec.name,
            driver=self.driver_name,
            endpoint=f"http://127.0.0.1:{spec.host_port or spec.container_port}",
            status="booting",
            account=lease.scope.email,
            meta={
                "account_slug": lease.scope.slug,
                "lease_id": lease.lease_id,
                "tier": tier,
                "status_path": f"/tmp/pixos_{spec.name}.status.json",
            },
        )

    def status(self, handle: ServiceHandle) -> dict[str, Any]:
        lease = self._leases.get(handle.service_id)
        env = lease.scope.scoped_env() if lease else {}
        status_path = handle.meta.get("status_path", f"/tmp/pixos_{handle.name}.status.json")
        res = self._runner(
            ["pixos", "colab", "exec", "--account", handle.account, "--name", handle.service_id, "--", f"cat {status_path}"],
            env,
            25,
        )
        if res.returncode != 0:
            return {"service_id": handle.service_id, "running": False, "error": res.stderr.strip()}
        try:
            data = json.loads(res.stdout.strip())
            data["running"] = data.get("phase") not in ("failed", "stopped")
            return data
        except Exception:
            return {"service_id": handle.service_id, "running": False, "raw": res.stdout.strip()}

    def logs(self, handle: ServiceHandle, tail: int = 60) -> str:
        lease = self._leases.get(handle.service_id)
        env = lease.scope.scoped_env() if lease else {}
        diag = build_diag_cmd(handle.name, engine_tail=tail)
        res = self._runner(
            ["pixos", "colab", "exec", "--account", handle.account, "--name", handle.service_id, "--", diag],
            env,
            25,
        )
        return (res.stdout or "") + (res.stderr or "")

    def stop(self, handle: ServiceHandle) -> None:
        lease = self._leases.get(handle.service_id)
        env = lease.scope.scoped_env() if lease else {}
        try:
            self._runner(
                ["pixos", "colab", "down", "--account", handle.account, "--name", handle.service_id],
                env,
                60,
            )
        finally:
            if lease is not None:
                lease.release()
                self._leases.pop(handle.service_id, None)
