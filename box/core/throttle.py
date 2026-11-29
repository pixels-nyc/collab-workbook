"""Per-(profile, site) cross-process rate limiter and circuit breaker."""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

from . import session
from .errors import RateLimited


def _safe_name(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in s)


def _default_state() -> dict:
    return {
        "state": "closed",
        "cooldown_until": 0.0,
        "consecutive_errors": 0,
        "last_error_code": None,
        "last_request_at": 0.0,
        "recent_requests": [],
    }


class SiteThrottle:
    """File-locked per-(profile, site) circuit breaker and request spacer."""

    def __init__(self, profile: str, site: str, state_dir: Optional[str | Path] = None):
        self.profile = profile
        self.site = site
        base = Path(state_dir) if state_dir is not None else Path(os.environ.get("BOX_STATE_DIR") or session.STATE_DIR)
        self.state_dir = base / "state"
        self.state_path = self.state_dir / f"{_safe_name(profile)}_{_safe_name(site)}.json"

    @contextmanager
    def _locked_state(self, write: bool = True) -> Iterator[dict]:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR
        fd = os.open(self.state_path, flags, 0o600)
        try:
            try:
                os.chmod(self.state_path, 0o600)
            except OSError:
                pass
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 1_048_576).decode("utf-8", errors="replace").strip()
                data = json.loads(raw) if raw else _default_state()
                if not isinstance(data, dict):
                    data = _default_state()
            except Exception:
                data = _default_state()
            state = _default_state()
            state.update(data)
            if not isinstance(state.get("recent_requests"), list):
                state["recent_requests"] = []

            yield state

            if write:
                payload = json.dumps(state, indent=2).encode("utf-8")
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.write(fd, payload)
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def before_request(
        self,
        max_rpm: int = 0,
        min_delay_ms: int = 0,
        wait: bool = True,
        max_auto_wait: float = 10.0,
    ) -> None:
        while True:
            sleep_for = 0.0
            reserved = False
            with self._locked_state(write=True) as st:
                now = time.time()
                cooldown_remaining = max(0.0, float(st.get("cooldown_until", 0.0)) - now)
                if cooldown_remaining > 0.0:
                    if not wait or cooldown_remaining > max_auto_wait:
                        raise RateLimited(
                            f"circuit open for {self.profile}/{self.site}; retry after {cooldown_remaining:.2f}s",
                            retry_after=round(cooldown_remaining, 3),
                            source="circuit",
                        )
                    sleep_for = cooldown_remaining
                else:
                    if st.get("state") == "open":
                        st["state"] = "half_open"

                    target = now
                    if min_delay_ms > 0 and float(st.get("last_request_at", 0.0)) > 0.0:
                        target = max(target, float(st["last_request_at"]) + min_delay_ms / 1000.0)

                    recent = [float(t) for t in st.get("recent_requests", []) if float(t) > now - 60.0]
                    if max_rpm > 0 and len(recent) >= max_rpm:
                        target = max(target, recent[0] + 60.0)

                    wait_s = max(0.0, target - now)
                    if wait_s > 0.0 and (not wait or wait_s > max_auto_wait):
                        raise RateLimited(
                            f"throttle limit for {self.profile}/{self.site}; retry after {wait_s:.2f}s",
                            retry_after=round(wait_s, 3),
                            source="circuit",
                        )

                    st["last_request_at"] = target
                    recent.append(target)
                    st["recent_requests"] = recent[-1000:]
                    sleep_for = wait_s
                    reserved = True

            if sleep_for > 0.0:
                time.sleep(sleep_for)
            if reserved:
                return

    def record_success(self) -> None:
        with self._locked_state(write=True) as st:
            st["state"] = "closed"
            st["cooldown_until"] = 0.0
            st["consecutive_errors"] = 0
            st["last_error_code"] = None

    def record_error(self, err: Exception) -> None:
        with self._locked_state(write=True) as st:
            now = time.time()
            errs = int(st.get("consecutive_errors", 0)) + 1
            st["consecutive_errors"] = errs
            st["last_error_code"] = getattr(err, "code", None) or type(err).__name__
            retry_after = getattr(err, "retry_after", None)
            if retry_after is not None:
                cooldown = max(0.0, float(retry_after))
            else:
                cooldown = min(300.0, float(2 ** min(8, errs)))
            st["cooldown_until"] = max(float(st.get("cooldown_until", 0.0)), now + cooldown)
            st["state"] = "open"

    def status(self) -> dict:
        with self._locked_state(write=False) as st:
            now = time.time()
            cooldown_remaining = max(0.0, float(st.get("cooldown_until", 0.0)) - now)
            recent = [float(t) for t in st.get("recent_requests", []) if float(t) > now - 60.0]
            state_name = st.get("state", "closed")
            if state_name == "open" and cooldown_remaining == 0.0:
                state_name = "half_open"
            return {
                "state": state_name,
                "cooldown_remaining": round(cooldown_remaining, 3),
                "consecutive_errors": int(st.get("consecutive_errors", 0)),
                "last_error_code": st.get("last_error_code"),
                "recent_requests": len(recent),
            }
