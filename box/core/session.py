"""Profile -> CDP-port registry and browser launch (delegates to chrome-box)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Dict, Optional

from .cdp import CdpConnection, browser_version, wait_for_cdp
from .errors import BoxError, SessionNotFound

REAL_HOME = Path(os.environ.get("REAL_HOME") or ("/home/super" if os.path.exists("/home/super") else Path.home()))
STATE_DIR = Path(os.environ.get("BOX_STATE_DIR") or REAL_HOME / ".local/share/box")
SESSIONS_FILE = STATE_DIR / "sessions.json"
CHROMEBOX_BIN = os.environ.get("BOX_CHROMEBOX") or "/home/super/pixos/desktop/chrome-box/chrome-box"
PORT_BASE, PORT_SPAN = 9300, 100


def port_for(profile: str) -> int:
    return PORT_BASE + int(hashlib.sha1(profile.encode()).hexdigest(), 16) % PORT_SPAN


def _load() -> Dict[str, dict]:
    try:
        return json.loads(SESSIONS_FILE.read_text())
    except Exception:
        return {}


def _save(data: Dict[str, dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_FILE.write_text(json.dumps(data, indent=2))


def is_alive(port: int) -> bool:
    try:
        browser_version(port)
        return True
    except BoxError:
        return False


def status(profile: Optional[str] = None) -> dict:
    data = _load()
    rows = {
        p: {**s, "alive": is_alive(s["port"])}
        for p, s in data.items()
        if profile in (None, p)
    }
    return rows if profile is None else rows.get(profile) or {"alive": False, "port": port_for(profile)}


def start(
    profile: str,
    url: Optional[str] = None,
    headless: bool = False,
    port: Optional[int] = None,
    wait: float = 25.0,
) -> dict:
    """Launch (or reuse) a sandboxed chrome-box profile with CDP exposed."""
    port = port or port_for(profile)
    if is_alive(port):
        return {"profile": profile, "port": port, "reused": True}
    if not Path(CHROMEBOX_BIN).exists() and not shutil.which("chrome-box"):
        raise BoxError("chrome-box launcher not found", path=CHROMEBOX_BIN)
    cmd = [
        CHROMEBOX_BIN if Path(CHROMEBOX_BIN).exists() else "chrome-box",
        "launch",
        profile,
        "--cdp-port",
        str(port),
    ]
    if headless:
        cmd.append("--headless")
    if url:
        cmd += ["--url", url]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    wait_for_cdp(port, timeout=wait)
    data = _load()
    data[profile] = {"port": port, "pid": proc.pid, "headless": headless, "started": time.time()}
    _save(data)
    return {"profile": profile, "port": port, "pid": proc.pid, "reused": False}


def stop(profile: str) -> dict:
    data = _load()
    s = data.pop(profile, None)
    if not s:
        raise SessionNotFound(f"no box session for profile {profile!r}", profile=profile)
    try:
        with CdpConnection.to_browser(s["port"], timeout=5) as c:
            c.call("Browser.close")
    except BoxError:
        pass
    _save(data)
    return {"profile": profile, "stopped": True}


def resolve(profile: Optional[str] = None, port: Optional[int] = None) -> dict:
    """Find the CDP port to talk to: explicit port > registry > deterministic port."""
    if port:
        return {"profile": profile or f"port:{port}", "port": port}
    if profile:
        s = _load().get(profile)
        p = s["port"] if s else port_for(profile)
        if not is_alive(p):
            raise SessionNotFound(
                f"profile {profile!r} not running (try: pbox start {profile})",
                profile=profile,
                port=p,
            )
        return {"profile": profile, "port": p}
    live = [(k, v) for k, v in _load().items() if is_alive(v["port"])]
    if len(live) == 1:
        return {"profile": live[0][0], "port": live[0][1]["port"]}
    raise SessionNotFound("specify --profile (0 or multiple live sessions)", live=[k for k, _ in live])
