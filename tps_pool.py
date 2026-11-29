"""Modular multi-account upstream pool with failover, least-inflight TPS sharing, and EWMA metrics.

100% Python stdlib. Designed to be shared by LocalComputeGateway, tmux, pixelbar,
Herdr, Orca, and Nod without coupling routing logic to HTTP handling.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class UpstreamSlot:
    name: str
    base_url: str
    api_key: str = ""
    model_override: str = ""
    healthy: bool = True
    last_error: str = ""
    inflight: int = 0
    requests_ok: int = 0
    requests_err: int = 0
    total_completion_tokens: int = 0
    ewma_tps: float = 0.0
    avg_latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "base_url": self.base_url,
            "healthy": self.healthy,
            "inflight": self.inflight,
            "requests_ok": self.requests_ok,
            "requests_err": self.requests_err,
            "total_tokens": self.total_completion_tokens,
            "ewma_tps": round(self.ewma_tps, 2),
            "avg_latency_ms": round(self.avg_latency_ms, 1),
            "last_error": self.last_error,
        }


def extract_completion_tokens(resp_body: bytes) -> int:
    try:
        data = json.loads(resp_body.decode("utf-8"))
        usage = data.get("usage") or {}
        return int(usage.get("completion_tokens") or 0)
    except Exception:
        return 0


class UpstreamPool:
    """Selects upstreams via 'failover' (save CU) or 'least_inflight' (share TPS)."""

    def __init__(self, slots: list[UpstreamSlot], strategy: str = "failover", ewma_alpha: float = 0.35):
        if not slots:
            raise ValueError("UpstreamPool requires at least one UpstreamSlot")
        if strategy not in ("failover", "least_inflight"):
            raise ValueError(f"Unsupported strategy: {strategy!r}")
        self.slots = list(slots)
        self.strategy = strategy
        self._alpha = ewma_alpha
        self._lock = threading.Lock()
        self._active_idx = 0
        self.failover_count = 0

    def candidate_order(self) -> list[int]:
        with self._lock:
            n = len(self.slots)
            if self.strategy == "failover":
                return list(range(self._active_idx, n)) + list(range(0, self._active_idx))
            # least_inflight: healthy first, lowest inflight, highest ewma_tps tie-breaker
            return sorted(
                range(n),
                key=lambda i: (
                    0 if self.slots[i].healthy else 1,
                    self.slots[i].inflight,
                    -self.slots[i].ewma_tps,
                    i,
                ),
            )

    def begin_request(self, idx: int) -> UpstreamSlot:
        with self._lock:
            slot = self.slots[idx]
            slot.inflight += 1
            return slot

    def record_success(self, idx: int, *, elapsed_s: float, completion_tokens: int = 0) -> tuple[bool, bool]:
        """Return (switched_active, recovered_from_unhealthy)."""
        with self._lock:
            slot = self.slots[idx]
            slot.inflight = max(0, slot.inflight - 1)
            was_unhealthy = not slot.healthy
            switched = idx != self._active_idx
            slot.healthy = True
            slot.last_error = ""
            slot.requests_ok += 1
            lat_ms = max(0.1, elapsed_s * 1000.0)
            slot.avg_latency_ms = lat_ms if slot.avg_latency_ms == 0 else (
                self._alpha * lat_ms + (1.0 - self._alpha) * slot.avg_latency_ms
            )
            if completion_tokens > 0 and elapsed_s > 0:
                slot.total_completion_tokens += completion_tokens
                tps = completion_tokens / elapsed_s
                slot.ewma_tps = tps if slot.ewma_tps == 0 else (
                    self._alpha * tps + (1.0 - self._alpha) * slot.ewma_tps
                )
            if switched:
                self._active_idx = idx
                if self.strategy == "failover":
                    self.failover_count += 1
            return switched, was_unhealthy

    def record_error(self, idx: int, err_msg: str) -> None:
        with self._lock:
            slot = self.slots[idx]
            slot.inflight = max(0, slot.inflight - 1)
            slot.healthy = False
            slot.requests_err += 1
            slot.last_error = err_msg

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            active = self.slots[self._active_idx]
            agg_tps = sum(s.ewma_tps for s in self.slots if s.healthy)
            return {
                "strategy": self.strategy,
                "active_upstream": active.name,
                "failover_count": self.failover_count,
                "aggregate_tps": round(agg_tps, 2),
                "upstreams": [s.to_dict() for s in self.slots],
            }
