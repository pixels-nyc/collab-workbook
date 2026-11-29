"""On-demand Colab compute feeder with single-flight boot, 4-account rotation, and idle teardown.

Wires into LocalComputeGateway.on_failover so requests to 127.0.0.1:8400 automatically
lease the next healthy Colab Pro account, open the multiplexed ControlMaster tunnel
to the local upstream port (e.g. 18000), and tear down cleanly after idle timeout.
100% Python stdlib.
"""
from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from colab.account_scope import AccountLease, acquire_account_lease
from colab.colab import _ssh_host
from compute.island_telemetry import IslandEvent, IslandPublisher

Runner = Callable[[list[str], dict[str, str], int], subprocess.CompletedProcess]


def _default_runner(cmd: list[str], env: dict[str, str], timeout: int = 180) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout, check=False)


class ColabAutoFeeder:
    """Single-flight auto-boot + idle-teardown manager for LocalComputeGateway."""

    def __init__(
        self,
        *,
        session_name: str = "gateway-coder",
        tier: str = "T4",
        local_port: int = 18000,
        remote_port: int = 8000,
        model: str = "Qwen/Qwen2.5-Coder-7B-Instruct-AWQ",
        idle_down_s: float = 900.0,
        min_boot_interval_s: float = 120.0,
        pix_dir: Optional[Path] = None,
        runner: Runner = _default_runner,
        publisher: Optional[IslandPublisher] = None,
    ):
        self.session_name = session_name
        self.tier = tier
        self.local_port = local_port
        self.remote_port = remote_port
        self.model = model
        self.idle_down_s = idle_down_s
        self.min_boot_interval_s = min_boot_interval_s
        self._pix_dir = pix_dir or (Path.home() / ".config" / "pix")
        self._runner = runner
        self._publisher = publisher

        self._lock = threading.Lock()
        self._booting = False
        self._last_boot_t = 0.0
        self._last_activity_t = time.monotonic()
        self.active_lease: Optional[AccountLease] = None
        self.boot_count = 0
        self.last_error = ""

    def touch(self) -> None:
        self._last_activity_t = time.monotonic()

    def _say(self, phase: str, detail: str) -> None:
        if self._publisher:
            self._publisher.publish(
                IslandEvent(job_id="gateway", ai_type="llm", phase=phase, model=self.model, detail=detail),
                force=True,
            )

    def trigger_boot(self, reason: str = "failover") -> bool:
        """Start a single-flight async Colab boot if not already booting or in cooldown."""
        now = time.monotonic()
        with self._lock:
            if self._booting:
                return False
            if self._last_boot_t > 0 and (now - self._last_boot_t) < self.min_boot_interval_s:
                return False
            self._booting = True
            self._last_boot_t = now
            self._last_activity_t = now

        threading.Thread(target=self._boot_worker, args=(reason,), daemon=True).start()
        return True

    def _boot_worker(self, reason: str) -> None:
        try:
            self._say("booting", f"auto-boot ({reason})")
            lease = acquire_account_lease(self.session_name, tier=self.tier, pix_dir=self._pix_dir)
            env = lease.scope.scoped_env()
            up = self._runner(
                ["pixos", "colab", "up", "-a", lease.scope.email, self.session_name, "--gpu", self.tier, "--no-drive"],
                env,
                180,
            )
            if up.returncode != 0:
                lease.release()
                self.last_error = f"colab up failed: {up.stderr.strip()}"
                self._say("failed", self.last_error[:80])
                return

            host = _ssh_host(self.session_name, lease.scope.email)
            self._say("tunnel", f"{lease.scope.slug} -> :{self.local_port}")
            tun = self._runner(
                [
                    "ssh", "-f", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                    "-L", f"127.0.0.1:{self.local_port}:127.0.0.1:{self.remote_port}",
                    host,
                ],
                env,
                30,
            )
            if tun.returncode != 0:
                self._runner(["pixos", "colab", "down", "-a", lease.scope.email, self.session_name], env, 60)
                lease.release()
                self.last_error = f"tunnel failed: {tun.stderr.strip()}"
                self._say("failed", self.last_error[:80])
                return

            with self._lock:
                self.active_lease = lease
                self.boot_count += 1
                self.last_error = ""
            self._say("ready", f"{lease.scope.slug} :{self.local_port}")
        except Exception as exc:
            self.last_error = str(exc)
            self._say("failed", self.last_error[:80])
        finally:
            with self._lock:
                self._booting = False

    def maybe_idle_teardown(self, now: Optional[float] = None) -> bool:
        """Tear down active Colab session if idle past idle_down_s."""
        t = time.monotonic() if now is None else now
        with self._lock:
            if self._booting or self.active_lease is None:
                return False
            if (t - self._last_activity_t) < self.idle_down_s:
                return False
            lease = self.active_lease
            self.active_lease = None

        env = lease.scope.scoped_env()
        host = _ssh_host(self.session_name, lease.scope.email)
        self._runner(["ssh", "-O", "exit", host], env, 10)
        self._runner(["pixos", "colab", "down", "-a", lease.scope.email, self.session_name], env, 60)
        lease.release()
        self._say("queued", "idle teardown complete")
        return True
