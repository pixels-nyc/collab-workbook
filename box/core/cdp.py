"""Minimal synchronous CDP client (``websockets.sync``; zero Playwright/Selenium).

Supports target discovery, ``sessionId``-multiplexed calls, an event bus
(``on`` / ``wait_event`` with optional predicate), and ``Runtime.evaluate``.
"""
from __future__ import annotations

import json
import time
import urllib.request
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional

from .errors import CdpError, Timeout

try:  # pragma: no cover - import guard
    from websockets.sync.client import connect as _ws_connect
except ImportError:  # pragma: no cover
    _ws_connect = None


def _http_json(host: str, port: int, path: str, timeout: float = 5.0) -> Any:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}{path}", timeout=timeout) as r:
            return json.load(r)
    except Exception as e:
        raise CdpError(f"CDP http {path} unreachable on {host}:{port}: {e}")


def browser_version(port: int, host: str = "127.0.0.1") -> Dict[str, Any]:
    return _http_json(host, port, "/json/version")


def list_targets(port: int, host: str = "127.0.0.1") -> List[Dict[str, Any]]:
    return _http_json(host, port, "/json/list")


def create_target(port: int, url: str = "about:blank", host: str = "127.0.0.1") -> Dict[str, Any]:
    with CdpConnection.to_browser(port, host=host) as conn:
        return conn.call("Target.createTarget", {"url": url})


def wait_for_cdp(port: int, host: str = "127.0.0.1", timeout: float = 20.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            return browser_version(port, host)
        except CdpError as e:
            last = e
            time.sleep(0.4)
    raise Timeout(f"CDP not ready on {host}:{port} after {timeout}s", last=str(last))


class CdpConnection:
    def __init__(self, ws_url: str, timeout: float = 30.0):
        if _ws_connect is None:
            raise CdpError("python 'websockets' package missing")
        self.ws_url = ws_url
        self.default_timeout = timeout
        self._ws = _ws_connect(ws_url, max_size=64 * 1024 * 1024, open_timeout=timeout)
        self._id = 0
        self._events: Deque[Dict[str, Any]] = deque(maxlen=2000)
        self._handlers: Dict[str, List[Callable[[dict], Any]]] = {}
        self.target: Optional[Dict[str, Any]] = None

    @classmethod
    def to_browser(cls, port: int, host: str = "127.0.0.1", **kw) -> "CdpConnection":
        return cls(browser_version(port, host)["webSocketDebuggerUrl"], **kw)

    @classmethod
    def to_page(
        cls,
        port: int,
        host: str = "127.0.0.1",
        url_prefix: Optional[str] = None,
        target_id: Optional[str] = None,
        **kw,
    ) -> "CdpConnection":
        pages = [
            t for t in list_targets(port, host)
            if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
        ]
        if target_id:
            pages = [t for t in pages if t.get("id") == target_id]
        if url_prefix:
            pages = [t for t in pages if t.get("url", "").startswith(url_prefix)]
        if not pages:
            raise CdpError("no matching page target", port=port, url_prefix=url_prefix, target_id=target_id)
        conn = cls(pages[0]["webSocketDebuggerUrl"], **kw)
        conn.target = pages[0]
        return conn

    def on(self, method: str, callback: Callable[[dict], Any]) -> None:
        self._handlers.setdefault(method, []).append(callback)

    def _record_event(self, msg: dict) -> None:
        self._events.append(msg)
        method = msg.get("method", "")
        params = msg.get("params", {})
        for cb in list(self._handlers.get(method, ())):
            cb(params)

    def call(
        self,
        method: str,
        params: Optional[dict] = None,
        timeout: Optional[float] = None,
        session_id: Optional[str] = None,
    ) -> dict:
        self._id += 1
        mid = self._id
        payload: Dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session_id is not None:
            payload["sessionId"] = session_id
        self._ws.send(json.dumps(payload))
        timeout = self.default_timeout if timeout is None else timeout
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout(f"CDP {method}: no reply within {timeout}s")
            try:
                msg = json.loads(self._ws.recv(timeout=remaining))
            except TimeoutError:
                raise Timeout(f"CDP {method}: no reply within {timeout}s")
            except Exception as e:
                raise CdpError(f"CDP recv failed during {method}: {e}")
            if msg.get("id") == mid:
                if "error" in msg:
                    raise CdpError(f"CDP {method}: {msg['error']}", method=method)
                return msg.get("result", {})
            if "method" in msg:
                self._record_event(msg)

    def wait_event(
        self,
        method: str,
        predicate: Optional[Callable[[dict], bool]] = None,
        timeout: float = 10.0,
    ) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            for i, ev in enumerate(self._events):
                if ev.get("method") == method:
                    params = ev.get("params", {})
                    if predicate is None or predicate(params):
                        del self._events[i]
                        return params
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Timeout(f"event {method} not seen within {timeout}s")
            try:
                msg = json.loads(self._ws.recv(timeout=remaining))
            except TimeoutError:
                raise Timeout(f"event {method} not seen within {timeout}s")
            except Exception as e:
                raise CdpError(f"CDP recv failed waiting for {method}: {e}")
            if "method" in msg:
                self._record_event(msg)

    def evaluate(
        self,
        expression: str,
        await_promise: bool = True,
        timeout: Optional[float] = None,
        user_gesture: bool = False,
        session_id: Optional[str] = None,
    ) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": user_gesture,
            },
            timeout=timeout,
            session_id=session_id,
        )
        if "exceptionDetails" in res:
            d = res["exceptionDetails"]
            desc = d.get("exception", {}).get("description") or d.get("text", "")
            raise CdpError("JS error: " + desc[:300])
        return res.get("result", {}).get("value")

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass

    def __enter__(self) -> "CdpConnection":
        return self

    def __exit__(self, *a) -> None:
        self.close()
