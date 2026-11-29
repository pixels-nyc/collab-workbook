"""0-CU ServiceDriver for free/managed OpenAI-compatible HTTP APIs.

Reads provider definitions from config/runtimes/services.json (+ ~/.config/pix/services.json)
and resolves credentials from env vars or ~/.config/pix/keys.json without ever
exposing raw secrets in ServiceHandle.meta, status(), or logs().
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from compute.service_driver import ServiceHandle, ServiceSpec

_REPO_SERVICES = Path(__file__).resolve().parents[3] / "config" / "runtimes" / "services.json"
_DEFAULT_PIX_DIR = Path.home() / ".config" / "pix"


def _read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def load_services_config(
    *,
    pix_dir: Path = _DEFAULT_PIX_DIR,
    repo_config_path: Path = _REPO_SERVICES,
) -> dict[str, Any]:
    base = _read_json(repo_config_path)
    user = _read_json(pix_dir / "services.json")
    routing = dict(base.get("routing", {}))
    routing.update(user.get("routing", {}))
    providers = dict(base.get("free_api_providers", {}))
    providers.update(user.get("free_api_providers", {}))
    return {"routing": routing, "free_api_providers": providers}


class FreeApiServiceDriver:
    """Zero-boot HTTP API driver backed by configured free/managed tiers."""

    driver_name = "free_api"

    def __init__(
        self,
        *,
        pix_dir: Path = _DEFAULT_PIX_DIR,
        repo_config_path: Path = _REPO_SERVICES,
        env: Optional[dict[str, str]] = None,
    ):
        self._pix_dir = pix_dir
        self._repo_config_path = repo_config_path
        self._env = env if env is not None else os.environ

    def _has_key(self, cfg: dict[str, Any]) -> bool:
        key_env = cfg.get("key_env", "")
        if key_env and self._env.get(key_env):
            return True
        keys = _read_json(self._pix_dir / "keys.json")
        pix_key = cfg.get("pix_key", "")
        if not pix_key:
            return False
        top = keys.get(pix_key) or (keys.get("providers") or {}).get(pix_key)
        if isinstance(top, dict):
            return bool(top.get("key") or top.get("token"))
        return bool(top)

    def doctor(self) -> dict[str, Any]:
        cfg = load_services_config(pix_dir=self._pix_dir, repo_config_path=self._repo_config_path)
        ready: list[str] = []
        missing: list[str] = []
        for name, pcfg in cfg["free_api_providers"].items():
            if self._has_key(pcfg):
                ready.append(name)
            else:
                missing.append(name)
        return {
            "driver": self.driver_name,
            "ok": len(ready) > 0,
            "ready_providers": ready,
            "missing_key_providers": missing,
            "issues": [] if ready else ["no_free_api_keys_configured"],
        }

    def start(self, spec: ServiceSpec) -> ServiceHandle:
        cfg = load_services_config(pix_dir=self._pix_dir, repo_config_path=self._repo_config_path)
        preferred = spec.extra.get("provider")
        for name, pcfg in cfg["free_api_providers"].items():
            if preferred and name != preferred:
                continue
            kinds = pcfg.get("kinds") or ["llm_fast", "llm"]
            if spec.kind not in kinds:
                continue
            if self._has_key(pcfg):
                return ServiceHandle(
                    service_id=f"free_api:{name}:{spec.name}",
                    name=spec.name,
                    driver=self.driver_name,
                    endpoint=str(pcfg["base_url"]).rstrip("/"),
                    status="ready",
                    meta={
                        "provider": name,
                        "model": spec.model or pcfg.get("default_model", ""),
                        "key_env": pcfg.get("key_env", ""),
                        "pix_key": pcfg.get("pix_key", ""),
                    },
                )
        raise RuntimeError(f"No configured free_api provider available for kind={spec.kind!r}")

    def status(self, handle: ServiceHandle) -> dict[str, Any]:
        return {
            "service_id": handle.service_id,
            "driver": self.driver_name,
            "endpoint": handle.endpoint,
            "running": True,
            "provider": handle.meta.get("provider", ""),
            "model": handle.meta.get("model", ""),
        }

    def logs(self, handle: ServiceHandle, tail: int = 60) -> str:
        return f"[free_api] stateless endpoint {handle.endpoint} (provider={handle.meta.get('provider')})\n"

    def stop(self, handle: ServiceHandle) -> None:
        return
