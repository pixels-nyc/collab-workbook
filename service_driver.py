"""Unified ServiceDriver contract across Container (Kiri/Docker), Free API, and Colab."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Protocol


@dataclass
class ServiceSpec:
    name: str
    kind: str  # e.g. "llm", "inpaint", "comfyui", "audio", "mcp", "tool"
    preferred_driver: str = "auto"  # "auto" | "kiri" | "docker" | "free_api" | "colab"
    image: str = ""
    cmd: list[str] = field(default_factory=list)
    host_port: int = 0
    container_port: int = 8000
    health_path: str = "/health"
    env: dict[str, str] = field(default_factory=dict)
    mounts: list[tuple[str, str]] = field(default_factory=list)  # (host_path, container_path)
    gpu_tier: str = ""  # "" for CPU, or "T4" | "L4" | "A100" | "local"
    model: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class ServiceHandle:
    service_id: str
    name: str
    driver: str
    endpoint: str
    status: str = "running"
    account: str = ""
    container_id: str = ""
    local_domain: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class ServiceDriver(Protocol):
    driver_name: str

    def doctor(self) -> dict[str, Any]: ...

    def start(self, spec: ServiceSpec) -> ServiceHandle: ...

    def status(self, handle: ServiceHandle) -> dict[str, Any]: ...

    def logs(self, handle: ServiceHandle, tail: int = 60) -> str: ...

    def stop(self, handle: ServiceHandle) -> None: ...
