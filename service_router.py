"""3-Tier ServiceRouter: selects cheapest healthy driver per ServiceSpec."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from compute.free_api_driver import load_services_config
from compute.service_driver import ServiceDriver, ServiceHandle, ServiceSpec

_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"


class ServiceRouter:
    """Routes ServiceSpecs across Container (Kiri/Docker), Free API, and Colab."""

    def __init__(
        self,
        drivers: dict[str, ServiceDriver],
        *,
        pix_dir: Path = _DEFAULT_PIX_DIR,
        repo_config_path: Optional[Path] = None,
    ):
        self.drivers = dict(drivers)
        self._pix_dir = pix_dir
        self._repo_config_path = repo_config_path

    def _routing_table(self) -> dict[str, list[str]]:
        kwargs: dict[str, Any] = {"pix_dir": self._pix_dir}
        if self._repo_config_path is not None:
            kwargs["repo_config_path"] = self._repo_config_path
        return load_services_config(**kwargs)["routing"]

    def doctor_all(self) -> dict[str, Any]:
        results = {name: drv.doctor() for name, drv in self.drivers.items()}
        return {
            "ok": any(r.get("ok") for r in results.values()),
            "drivers": results,
        }

    def select_driver(self, spec: ServiceSpec) -> tuple[str, ServiceDriver]:
        if spec.preferred_driver and spec.preferred_driver != "auto":
            order = [spec.preferred_driver]
        else:
            order = self._routing_table().get(spec.kind, ["kiri", "docker", "free_api", "colab"])

        reasons: dict[str, Any] = {}
        for name in order:
            drv = self.drivers.get(name)
            if drv is None:
                reasons[name] = "driver_not_registered"
                continue
            health = drv.doctor()
            if health.get("ok"):
                return name, drv
            reasons[name] = health.get("issues") or "unhealthy"

        raise RuntimeError(
            f"No healthy driver for service={spec.name!r} kind={spec.kind!r} (tried {order}): {reasons}"
        )

    def start(self, spec: ServiceSpec) -> ServiceHandle:
        _, drv = self.select_driver(spec)
        return drv.start(spec)
