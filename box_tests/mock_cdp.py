"""Lightweight in-process HTTP + WebSocket mock CDP server for hermetic tests."""

from __future__ import annotations

import base64
import json
import re
import threading
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from websockets.http11 import Headers, Response
from websockets.sync.server import ServerConnection, serve


def _eval_result(value: Any) -> dict[str, Any]:
    """Wrap a Python value into a CDP Runtime.evaluate result payload."""
    if value is None:
        return {"result": {"type": "undefined"}}
    if isinstance(value, bool):
        return {"result": {"type": "boolean", "value": value}}
    if isinstance(value, (int, float)):
        return {"result": {"type": "number", "value": value}}
    if isinstance(value, str):
        return {"result": {"type": "string", "value": value}}
    return {"result": {"type": "object", "value": value}}


def load_fixture(path: str | Path) -> dict[str, Any]:
    """Load a recorded session JSON fixture from disk."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


@dataclass
class GeminiSimState:
    """Mutable state for simulating Gemini SPA DOM transitions."""

    url: str = "https://gemini.google.com/app"
    title: str = "Google Gemini"
    body_text: str = "Gemini workspace"
    prompt_text: str = ""
    uploaded_chips: list[str] = field(default_factory=list)
    turns: list[dict[str, str]] = field(default_factory=list)
    stream_steps: list[str] = field(
        default_factory=lambda: ["Hello", "Hello from", "Hello from mock Gemini."]
    )
    _stream_idx: int = 0
    is_generating: bool = False
    next_chat_id: str = "chat-mock-123"
    chats: list[dict[str, str]] = field(
        default_factory=lambda: [
            {"id": "chat-1", "title": "First chat"},
            {"id": "chat-2", "title": "Second chat"},
        ]
    )
    clipboard_text: str = ""
    local_storage: dict[str, str] = field(
        default_factory=lambda: {"theme": "dark", "auth_token": "secret123456"}
    )
    session_storage: dict[str, str] = field(default_factory=lambda: {"tab_id": "t1"})
    missing_selectors: set[str] = field(default_factory=set)
    active_model: str = "2.5 Flash"
    available_models: list[str] = field(
        default_factory=lambda: ["2.5 Flash", "2.5 Pro", "Thinking"]
    )


class MockCdpServer:
    """In-process HTTP (/json/*) + WebSocket (/devtools/*) fake CDP server."""

    def __init__(self) -> None:
        self.port: int = 0
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self._conns: list[ServerConnection] = []
        self._lock = threading.Lock()
        self.targets: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.cookies: list[dict[str, Any]] = [
            {
                "name": "SID",
                "value": "mock-sid-secret-9876",
                "domain": ".google.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
            }
        ]
        self.error_methods: dict[str, tuple[int, str]] = {}
        self.eval_handlers: list[tuple[Callable[[str], bool], Callable[[str], Any]]] = []
        self.fetch_handlers: list[tuple[Callable[[str], bool], Callable[[str], Any]]] = []
        self.method_handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self.response_bodies: dict[str, dict[str, Any]] = {}
        self.ax_nodes: list[dict[str, Any]] = [
            {
                "nodeId": "ax-1",
                "ignored": False,
                "role": {"type": "role", "value": "RootWebArea"},
                "name": {"type": "computedString", "value": "Mock Workspace"},
                "childIds": ["ax-2", "ax-3", "ax-4"],
                "backendDOMNodeId": 1,
            },
            {
                "nodeId": "ax-2",
                "ignored": False,
                "role": {"type": "role", "value": "heading"},
                "name": {"type": "computedString", "value": "Dashboard"},
                "childIds": [],
                "backendDOMNodeId": 2,
            },
            {
                "nodeId": "ax-3",
                "ignored": False,
                "role": {"type": "role", "value": "textbox"},
                "name": {"type": "computedString", "value": "Search"},
                "childIds": [],
                "backendDOMNodeId": 3,
            },
            {
                "nodeId": "ax-4",
                "ignored": False,
                "role": {"type": "role", "value": "button"},
                "name": {"type": "computedString", "value": "Submit"},
                "childIds": [],
                "backendDOMNodeId": 4,
            },
        ]
        self.loaded_fixture: dict[str, Any] | None = None
        self.intercept_chooser: bool = False
        self.gemini = GeminiSimState()
        self._target_seq = 1

    def start(self) -> "MockCdpServer":
        """Start the server on an ephemeral 127.0.0.1 port."""
        self._server = serve(
            self._ws_handler,
            host="127.0.0.1",
            port=0,
            process_request=self._http_handler,
        )
        self.port = self._server.socket.getsockname()[1]
        self.add_target(url=self.gemini.url, title=self.gemini.title, target_id="page-1")
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """Shut down the server and close open connections."""
        if self._server is not None:
            self._server.shutdown()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def __enter__(self) -> "MockCdpServer":
        return self.start()

    def __exit__(self, *_: Any) -> None:
        self.stop()

    def add_target(
        self,
        url: str = "about:blank",
        title: str = "Tab",
        target_id: str | None = None,
        target_type: str = "page",
    ) -> dict[str, Any]:
        """Register a browser target."""
        if target_id is None:
            self._target_seq += 1
            target_id = f"page-{self._target_seq}"
        t = {
            "id": target_id,
            "type": target_type,
            "title": title,
            "url": url,
            "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/{target_id}",
        }
        with self._lock:
            self.targets.append(t)
        return t

    def emit_event(self, method: str, params: dict[str, Any] | None = None) -> None:
        """Push a CDP event to all connected WebSocket clients."""
        payload = json.dumps({"method": method, "params": params or {}})
        with self._lock:
            conns = list(self._conns)
        for conn in conns:
            try:
                conn.send(payload)
            except Exception:
                pass

    def on_eval(self, matcher: str | Callable[[str], bool], handler: Callable[[str], Any]) -> None:
        """Register a programmable Runtime.evaluate handler."""
        if isinstance(matcher, str):
            pred = lambda expr, m=matcher: m in expr
        else:
            pred = matcher
        self.eval_handlers.insert(0, (pred, handler))

    def on_fetch(
        self,
        matcher: str | Callable[[str], bool],
        handler: Callable[[str], Any] | dict[str, Any],
    ) -> None:
        """Register a programmable response for in-page fetch() calls via Runtime.evaluate."""
        if isinstance(matcher, str):
            pred = lambda expr, m=matcher: m in expr
        else:
            pred = matcher
        if isinstance(handler, dict):
            payload = dict(handler)
            fn: Callable[[str], Any] = lambda _expr, p=payload: dict(p)
        else:
            fn = handler
        self.fetch_handlers.insert(0, (pred, fn))

    def set_response_body(
        self, request_id: str, body: str, base64_encoded: bool = False
    ) -> None:
        """Register a response body for Network.getResponseBody."""
        self.response_bodies[request_id] = {
            "body": body,
            "base64Encoded": base64_encoded,
        }

    def emit_network_exchange(
        self,
        request_id: str,
        url: str,
        method: str = "GET",
        request_headers: dict[str, str] | None = None,
        post_data: str | None = None,
        status: int = 200,
        response_headers: dict[str, str] | None = None,
        body: str | None = None,
        resource_type: str = "XHR",
        mime_type: str = "application/json",
    ) -> None:
        """Emit Network.requestWillBeSent, responseReceived, and loadingFinished events."""
        req: dict[str, Any] = {
            "url": url,
            "method": method,
            "headers": dict(request_headers or {}),
        }
        if post_data is not None:
            req["postData"] = post_data
        self.emit_event(
            "Network.requestWillBeSent",
            {"requestId": request_id, "request": req, "type": resource_type},
        )
        if body is not None:
            self.set_response_body(request_id, body)
        self.emit_event(
            "Network.responseReceived",
            {
                "requestId": request_id,
                "type": resource_type,
                "response": {
                    "url": url,
                    "status": status,
                    "headers": dict(response_headers or {"content-type": mime_type}),
                    "mimeType": mime_type,
                },
            },
        )
        self.emit_event("Network.loadingFinished", {"requestId": request_id})

    def load_fixture(self, path: str | Path) -> dict[str, Any]:
        """Load a recorded session JSON fixture into mock server state."""
        data = load_fixture(path)
        self.loaded_fixture = data
        if data.get("url"):
            self.gemini.url = data["url"]
        if data.get("title"):
            self.gemini.title = data["title"]
        if data.get("body_text"):
            self.gemini.body_text = data["body_text"]
        for idx, resp in enumerate(data.get("responses", [])):
            req_id = str(resp.get("requestId") or f"fixture-req-{idx}")
            if "body" in resp and resp["body"] is not None:
                body = resp["body"]
                if not isinstance(body, str):
                    body = json.dumps(body)
                self.set_response_body(req_id, body)
        return data

    def _json_response(self, status: int, data: Any) -> Response:
        body = json.dumps(data).encode("utf-8")
        return Response(status, "OK", Headers([("Content-Type", "application/json")]), body)

    def _http_handler(self, connection: ServerConnection, request: Any) -> Response | None:
        path = request.path
        parsed = urllib.parse.urlparse(path)
        if parsed.path == "/json/version":
            return self._json_response(
                200,
                {
                    "Browser": "Chrome/130.0.0.0",
                    "Protocol-Version": "1.3",
                    "User-Agent": "MockChrome/130",
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/browser/mock",
                },
            )
        if parsed.path in ("/json/list", "/json"):
            with self._lock:
                return self._json_response(200, list(self.targets))
        if parsed.path == "/json/new":
            url = urllib.parse.unquote(parsed.query) if parsed.query else "about:blank"
            if url.startswith("url="):
                url = url[4:]
            t = self.add_target(url=url or "about:blank", title="New Tab")
            return self._json_response(200, t)
        if parsed.path.startswith("/json/activate/"):
            return Response(200, "OK", Headers([("Content-Type", "text/plain")]), b"Target activated")
        if parsed.path.startswith("/json/close/"):
            tid = parsed.path.split("/")[-1]
            with self._lock:
                self.targets = [t for t in self.targets if t["id"] != tid]
            return Response(200, "OK", Headers([("Content-Type", "text/plain")]), b"Target is closing")
        if parsed.path.startswith("/devtools/"):
            return None
        return Response(404, "Not Found", Headers(), b"Not Found")

    def _ws_handler(self, conn: ServerConnection) -> None:
        with self._lock:
            self._conns.append(conn)
        try:
            for raw in conn:
                msg = json.loads(raw)
                req_id = msg.get("id")
                method = msg.get("method", "")
                params = msg.get("params") or {}
                session_id = msg.get("sessionId")
                self.calls.append((method, params))

                if method in self.error_methods:
                    code, err_msg = self.error_methods[method]
                    resp: dict[str, Any] = {"id": req_id, "error": {"code": code, "message": err_msg}}
                else:
                    try:
                        result = self._dispatch(method, params)
                        resp = {"id": req_id, "result": result}
                    except Exception as exc:
                        resp = {"id": req_id, "error": {"code": -32000, "message": str(exc)}}
                if session_id:
                    resp["sessionId"] = session_id
                conn.send(json.dumps(resp))
        finally:
            with self._lock:
                if conn in self._conns:
                    self._conns.remove(conn)

    def _dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method in self.method_handlers:
            return self.method_handlers[method](params)

        if method in (
            "Page.enable",
            "Runtime.enable",
            "DOM.enable",
            "Network.enable",
            "Accessibility.enable",
            "Page.bringToFront",
            "Browser.grantPermissions",
            "Emulation.setDeviceMetricsOverride",
            "Emulation.setUserAgentOverride",
        ):
            return {}

        if method == "Accessibility.getFullAXTree":
            return {"nodes": list(self.ax_nodes)}

        if method == "Network.getResponseBody":
            req_id = params.get("requestId", "")
            if req_id in self.response_bodies:
                return dict(self.response_bodies[req_id])
            return {"body": "", "base64Encoded": False}

        if method == "Target.getTargets":
            with self._lock:
                return {
                    "targetInfos": [
                        {"targetId": t["id"], "type": t["type"], "title": t["title"], "url": t["url"]}
                        for t in self.targets
                    ]
                }

        if method == "Target.createTarget":
            t = self.add_target(url=params.get("url", "about:blank"))
            return {"targetId": t["id"]}

        if method == "Page.navigate":
            url = params.get("url", "about:blank")
            self.gemini.url = url
            with self._lock:
                if self.targets:
                    self.targets[0]["url"] = url
            return {"frameId": "frame-1", "loaderId": "loader-1"}

        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(b"\x89PNG\r\n\x1a\nMOCKPNG").decode("ascii")}

        if method == "Page.setInterceptFileChooserDialog":
            self.intercept_chooser = bool(params.get("enabled", False))
            return {}

        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1, "backendNodeId": 1}}

        if method == "DOM.querySelector":
            selector = params.get("selector", "")
            if selector in self.gemini.missing_selectors:
                return {"nodeId": 0}
            return {"nodeId": 42}

        if method == "DOM.setFileInputFiles":
            files = params.get("files", [])
            self.gemini.uploaded_chips.extend(files)
            return {}

        if method == "Input.insertText":
            self.gemini.prompt_text += params.get("text", "")
            return {}

        if method == "Input.dispatchKeyEvent":
            if params.get("key") == "Enter" and self.gemini.prompt_text.strip():
                self._start_gemini_generation()
            return {}

        if method in ("Storage.getCookies", "Network.getCookies"):
            return {"cookies": list(self.cookies)}

        if method == "Storage.setCookies":
            self.cookies.extend(dict(c) for c in params.get("cookies", []))
            return {}

        if method == "Network.setCookie":
            self.cookies.append(dict(params))
            return {"success": True}

        if method == "Network.clearBrowserCookies":
            self.cookies.clear()
            return {}

        if method == "Runtime.evaluate":
            return self._handle_evaluate(params.get("expression", ""))

        return {}

    def _start_gemini_generation(self) -> None:
        self.gemini.turns.append({"role": "user", "text": self.gemini.prompt_text})
        self.gemini.prompt_text = ""
        self.gemini.is_generating = True
        self.gemini._stream_idx = 0
        self.gemini.turns.append({"role": "model", "text": ""})

    def _handle_evaluate(self, expr: str) -> dict[str, Any]:
        for pred, handler in self.eval_handlers:
            if pred(expr):
                return _eval_result(handler(expr))

        if "fetch(" in expr:
            for pred, handler in self.fetch_handlers:
                if pred(expr):
                    return _eval_result(handler(expr))

        g = self.gemini

        # Gate check: ({u: location.href, t: ...})
        if "{u: location.href" in expr:
            return _eval_result({"u": g.url, "t": g.body_text})

        # BrowserCaps.info(): ({url: location.href, title: document.title, ...})
        if "location.href" in expr and "document.title" in expr:
            return _eval_result({"url": g.url, "title": g.title})

        if expr.strip() in ("location.href", "window.location.href"):
            return _eval_result(g.url)
        if expr.strip() == "location.pathname":
            return _eval_result(urllib.parse.urlparse(g.url).path)
        if expr.strip() == "document.title":
            return _eval_result(g.title)
        if "document.readyState" in expr:
            return _eval_result(True)

        # Clipboard simulation
        if "navigator.clipboard.writeText" in expr:
            return _eval_result(True)
        if "navigator.clipboard.readText" in expr:
            return _eval_result(g.clipboard_text)

        # Web storage simulation
        if "localStorage" in expr and "Object.entries" in expr:
            return _eval_result(dict(g.local_storage))
        if "sessionStorage" in expr and "Object.entries" in expr:
            return _eval_result(dict(g.session_storage))

        # File chooser trigger simulation (GeminiDriver.attach & generic)
        if "upload button not found" in expr or "open_upload" in expr or "showOpenFilePicker" in expr:
            if self.intercept_chooser:
                threading.Timer(
                    0.02,
                    lambda: self.emit_event(
                        "Page.fileChooserOpened",
                        {"frameId": "frame-1", "mode": "selectMultiple", "backendNodeId": 99},
                    ),
                ).start()
            return _eval_result(True)

        # InputCaps.fill / RichEditorPattern.insert_prompt
        if "return {matched, kind}" in expr or "isContentEditable" in expr:
            g.prompt_text = "filled"
            return _eval_result({"matched": "rich-textarea", "kind": "contenteditable"})

        # LocatorCaps.probe
        if "found: true, matched: sel, count: n" in expr:
            return _eval_result({"found": True, "matched": "mock-sel", "count": 1})

        # LocatorCaps.query_all: chat_links
        if "a.getAttribute('href')" in expr:
            return _eval_result(list(g.chats))

        # LocatorCaps.query_all: chat_turns (_READ_TURN_JS)
        if "userSel" in expr and "modelTextSel" in expr:
            if g.is_generating:
                if g._stream_idx < len(g.stream_steps):
                    g.turns[-1]["text"] = g.stream_steps[g._stream_idx]
                    g._stream_idx += 1
                else:
                    g.is_generating = False
                    g.url = f"https://gemini.google.com/app/{g.next_chat_id}"
            return _eval_result(list(g.turns))

        # GeminiDriver._active_model_label()
        if "el.getAttribute('aria-label')" in expr and "bard-mode-switcher" in expr:
            return _eval_result([g.active_model])

        # GeminiDriver._open_model_menu() query_all
        if "aria-checked" in expr and "bard-mode-list-button" in expr:
            return _eval_result([
                {"label": m, "selected": (m == g.active_model), "disabled": False}
                for m in g.available_models
            ])

        # GeminiDriver.select_model() click by exact label
        if "const want =" in expr and "bard-mode-list-button" in expr:
            m = re.search(r"const want = (\"[^\"]*\");", expr)
            if m:
                want = json.loads(m.group(1))
                if want in g.available_models:
                    g.active_model = want
                    return _eval_result(True)
            return _eval_result(False)

        # LocatorCaps.click
        if "el.click()" in expr:
            if "Send" in expr or "send" in expr:
                self._start_gemini_generation()
            return _eval_result("send-btn")

        # LocatorCaps.exists -> returns matched selector string or null
        if "return sel;" in expr and "__boxOne" in expr:
            if "Stop" in expr or "stop" in expr:
                return _eval_result("stop-btn" if g.is_generating else None)
            if "file-chip" in expr or "attachment" in expr or "upload_chip" in expr:
                return _eval_result("file-chip" if g.uploaded_chips else None)
            return _eval_result("mock-sel")

        return _eval_result(None)
