"""Wait primitives: predicate polling, DOM stability with delta streaming, and network idle."""
from __future__ import annotations

import time
from typing import Any, Callable, Optional

from ..core.cdp import CdpConnection
from ..core.errors import Timeout
from ..core.errors_detect import ErrorClassifier
from ..core.safety import GateGuard


class WaitCaps:
    def __init__(self, conn: CdpConnection, guard: Optional[GateGuard] = None):
        self.c = conn
        self.guard = guard

    def _check_gate(self, check_gate: Optional[Callable[[], Any]]) -> None:
        if not check_gate:
            return
        if callable(check_gate):
            check_gate()
            return
        url = self.c.evaluate("location.href") or ""
        text = self.c.evaluate("document.body ? document.body.innerText.slice(0, 4000) : ''") or ""
        if self.guard:
            self.guard.check(url, text)
        err = ErrorClassifier.classify_dom(text, url)
        if err is not None:
            raise err

    def until(
        self,
        fn: Callable[[], Any],
        timeout: float = 30.0,
        poll: float = 0.4,
        what: str = "condition",
        check_gate: Optional[Callable[[], Any]] = None,
    ) -> Any:
        deadline = time.monotonic() + timeout
        while True:
            self._check_gate(check_gate)
            val = fn()
            if val:
                return val
            if time.monotonic() >= deadline:
                raise Timeout(f"timed out waiting for {what} after {timeout}s", what=what, timeout=timeout)
            time.sleep(min(poll, max(0.05, deadline - time.monotonic())))

    def dom_stable(
        self,
        getter: Callable[[], Any],
        stable_s: float = 1.5,
        timeout: float = 120.0,
        poll: float = 0.4,
        is_busy: Optional[Callable[[], bool]] = None,
        on_delta: Optional[Callable[[Any, Any], None]] = None,
        check_gate: Optional[Callable[[], Any]] = None,
    ) -> Any:
        deadline = time.monotonic() + timeout
        last_val = getter()
        last_change = time.monotonic()
        while True:
            self._check_gate(check_gate)
            busy = bool(is_busy()) if is_busy else False
            val = getter()
            now = time.monotonic()
            if val != last_val:
                if on_delta is not None:
                    on_delta(val, last_val)
                last_val = val
                last_change = now
            elif busy:
                last_change = now
            elif now - last_change >= stable_s:
                return val
            if now >= deadline:
                raise Timeout(f"DOM did not stabilize within {timeout}s", timeout=timeout)
            time.sleep(min(poll, max(0.05, deadline - now)))

    def network_idle(self, quiet_s: float = 1.0, timeout: float = 15.0) -> dict:
        self.c.call("Network.enable")
        inflight: set = set()
        self.c.on("Network.requestWillBeSent", lambda p: inflight.add(p.get("requestId")))
        self.c.on("Network.loadingFinished", lambda p: inflight.discard(p.get("requestId")))
        self.c.on("Network.loadingFailed", lambda p: inflight.discard(p.get("requestId")))
        deadline = time.monotonic() + timeout
        idle_since = time.monotonic() if not inflight else None
        while time.monotonic() < deadline:
            try:
                self.c.wait_event("Network.loadingFinished", timeout=min(0.2, max(0.02, deadline - time.monotonic())))
            except Timeout:
                pass
            now = time.monotonic()
            if inflight:
                idle_since = None
            else:
                if idle_since is None:
                    idle_since = now
                if now - idle_since >= quiet_s:
                    return {"idle": True, "quiet_s": quiet_s}
        raise Timeout(f"network not idle for {quiet_s}s within {timeout}s", inflight=len(inflight))
