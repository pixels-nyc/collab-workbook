"""Per-tab fcntl.flock lease manager for concurrent multi-agent safety."""
from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path
from typing import Optional

from .cdp import create_target, list_targets
from .errors import LeaseBusy
from .session import STATE_DIR


def _locks_dir() -> Path:
    base = Path(os.environ.get("BOX_STATE_DIR") or STATE_DIR)
    d = base / "locks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _safe_name(s: str) -> str:
    return "".join(c if c.isalnum() or c in "-_." else "_" for c in s)


class TabLease:
    """Exclusive advisory file lock bound to a browser tab ``target_id``."""

    def __init__(self, profile: str, port: int, target_id: str, lock_path: Path, fd: int):
        self.profile = profile
        self.port = port
        self.target_id = target_id
        self.lock_path = lock_path
        self.fd: Optional[int] = fd

    def release(self) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def __enter__(self) -> "TabLease":
        return self

    def __exit__(self, *a) -> None:
        self.release()


def _try_lock(lock_path: Path) -> Optional[int]:
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None
    except Exception:
        os.close(fd)
        raise


def acquire_tab(
    profile: str,
    port: int,
    url_prefix: Optional[str] = None,
    key: Optional[str] = None,
    open_url: Optional[str] = None,
    timeout: float = 5.0,
) -> TabLease:
    """Reuse an unlocked matching tab or create a new tab; raise LeaseBusy on contention."""
    locks_dir = _locks_dir()
    deadline = time.monotonic() + timeout

    def _candidates() -> list:
        pages = [
            t for t in list_targets(port)
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
        ]
        if url_prefix:
            pages = [t for t in pages if t.get("url", "").startswith(url_prefix)]
        if key:
            pages = [t for t in pages if key in t.get("url", "")]
        return pages

    while True:
        candidates = _candidates()
        if not candidates:
            target = create_target(port, url=open_url or url_prefix or "about:blank")
            tid = target.get("targetId") or target.get("id") or ""
            lp = locks_dir / f"{_safe_name(profile)}-{_safe_name(tid)}.lock"
            fd = _try_lock(lp)
            if fd is not None:
                return TabLease(profile, port, tid, lp, fd)
        else:
            for t in candidates:
                tid = t["id"]
                lp = locks_dir / f"{_safe_name(profile)}-{_safe_name(tid)}.lock"
                fd = _try_lock(lp)
                if fd is not None:
                    return TabLease(profile, port, tid, lp, fd)

        if time.monotonic() >= deadline:
            raise LeaseBusy(
                f"all matching tabs busy for profile {profile!r}",
                profile=profile,
                port=port,
                url_prefix=url_prefix,
                key=key,
            )
        time.sleep(0.1)
