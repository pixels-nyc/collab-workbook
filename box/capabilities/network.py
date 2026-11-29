"""Passive CDP Network observation: header sniffing, API discovery, and HAR-lite recording."""
from __future__ import annotations

import json
import os
import re
import time
import urllib.parse
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..core.cdp import CdpConnection
from ..core.errors import CdpError, Timeout
from ..core.errors_detect import ErrorClassifier
from ..core.safety import redact_cookie, redact_headers

_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_NUM_SEG_RE = re.compile(r"(?<=/)\d+(?=/|$)")


def _normalize_path(path: str) -> str:
    p = _UUID_RE.sub(":id", path or "/")
    p = _NUM_SEG_RE.sub(":id", p)
    return p


def _try_json(raw: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not isinstance(raw, str):
        return None
    s = raw.lstrip()
    if not s.startswith(("{", "[")):
        return None
    try:
        return json.loads(s)
    except ValueError:
        return None


def _top_level_keys(parsed: Any) -> List[str]:
    if isinstance(parsed, dict):
        return sorted(str(k) for k in parsed.keys())
    if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
        return sorted(str(k) for k in parsed[0].keys())
    return []


def _classify_endpoint(
    scheme: str,
    path: str,
    mime: str,
    req_headers: dict,
    resp_headers: dict,
    post_data: Any,
    is_ws: bool = False,
) -> str:
    if is_ws or scheme in ("ws", "wss"):
        return "websocket"
    resp_ct = str({k.lower(): v for k, v in resp_headers.items()}.get("content-type", "")).lower()
    req_ct = str({k.lower(): v for k, v in req_headers.items()}.get("content-type", "")).lower()
    m = (mime or "").lower()
    if "text/event-stream" in m or "text/event-stream" in resp_ct:
        return "sse"
    pl = path.lower()
    parsed_req = _try_json(post_data)
    if "graphql" in pl or (isinstance(parsed_req, dict) and ("query" in parsed_req or "operationName" in parsed_req)):
        return "graphql"
    if (
        "/rpc" in pl
        or "batchexecute" in pl
        or "application/grpc" in req_ct
        or "application/grpc" in resp_ct
        or (isinstance(parsed_req, dict) and "jsonrpc" in parsed_req)
    ):
        return "rpc"
    if "json" in m or "json" in resp_ct or "json" in req_ct:
        return "rest_json"
    return "http"


class NetworkCaps:
    def __init__(self, conn: CdpConnection):
        self.c = conn

    def capture_headers(
        self,
        url_filter: str = "",
        seconds: float = 5.0,
        header_names: Iterable[str] = ("authorization", "x-goog-authuser", "x-same-domain"),
    ) -> List[dict]:
        self.c.call("Network.enable")
        names = tuple(n.lower() for n in header_names)
        found: List[dict] = []
        req_urls: dict = {}
        deadline = time.monotonic() + seconds

        def _on_req(params: dict) -> None:
            rid = params.get("requestId")
            url = params.get("request", {}).get("url", "")
            if rid and url:
                req_urls[rid] = url

        self.c.on("Network.requestWillBeSent", _on_req)
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                ev = self.c.wait_event("Network.requestWillBeSentExtraInfo", timeout=remaining)
            except Timeout:
                break
            url = ev.get("url") or req_urls.get(ev.get("requestId", ""), "")
            if url_filter and url and url_filter not in url:
                continue
            hdrs = {k.lower(): v for k, v in ev.get("headers", {}).items()}
            hit = {k: hdrs[k] for k in names if k in hdrs}
            if hit:
                if url:
                    hit["_url"] = url
                found.append(hit)
        return found

    def tap_responses(self, url_filter: str = "", seconds: float = 5.0) -> List[dict]:
        self.c.call("Network.enable")
        tapped: List[dict] = []
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                ev = self.c.wait_event("Network.responseReceived", timeout=remaining)
            except Timeout:
                break
            resp = ev.get("response", {})
            url = resp.get("url", "")
            if url_filter and url_filter not in url:
                continue
            rid = ev.get("requestId")
            body_info = {}
            if rid:
                try:
                    body_info = self.c.call("Network.getResponseBody", {"requestId": rid})
                except CdpError:
                    pass
            tapped.append({
                "requestId": rid,
                "url": url,
                "status": resp.get("status"),
                "mimeType": resp.get("mimeType"),
                "body": body_info.get("body", ""),
                "base64Encoded": body_info.get("base64Encoded", False),
            })
        return tapped

    def discover_apis(
        self,
        url_filter: str = "",
        seconds: float = 10.0,
        include_samples: bool = True,
    ) -> Dict[str, Any]:
        self.c.call("Network.enable")
        reqs: Dict[str, Dict[str, Any]] = {}
        extra_hdrs: Dict[str, Dict[str, Any]] = {}
        resps: List[Dict[str, Any]] = []
        ws_map: Dict[str, Dict[str, Any]] = {}

        def _on_req(params: dict) -> None:
            rid = params.get("requestId", "")
            req = params.get("request", {})
            if rid:
                reqs[rid] = {
                    "url": req.get("url", ""),
                    "method": (req.get("method") or "GET").upper(),
                    "headers": dict(req.get("headers") or {}),
                    "postData": req.get("postData"),
                }

        def _on_extra(params: dict) -> None:
            rid = params.get("requestId", "")
            if rid:
                extra_hdrs.setdefault(rid, {}).update(params.get("headers") or {})
                if params.get("url") and rid not in reqs:
                    reqs[rid] = {"url": params["url"], "method": "GET", "headers": {}, "postData": None}

        def _on_resp(params: dict) -> None:
            resps.append(params)

        def _on_ws_created(params: dict) -> None:
            rid = params.get("requestId", "")
            if rid:
                ws_map[rid] = {"url": params.get("url", ""), "frames": []}

        def _on_ws_frame(params: dict) -> None:
            rid = params.get("requestId", "")
            payload = (params.get("response") or {}).get("payloadData", "")
            if rid in ws_map and len(ws_map[rid]["frames"]) < 5:
                ws_map[rid]["frames"].append(payload)

        self.c.on("Network.requestWillBeSent", _on_req)
        self.c.on("Network.requestWillBeSentExtraInfo", _on_extra)
        self.c.on("Network.responseReceived", _on_resp)
        self.c.on("Network.webSocketCreated", _on_ws_created)
        self.c.on("Network.webSocketFrameReceived", _on_ws_frame)

        deadline = time.monotonic() + max(0.05, seconds)
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                self.c.wait_event("Network.responseReceived", timeout=remaining)
            except Timeout:
                break

        groups: Dict[Tuple[str, str, str], Dict[str, Any]] = {}

        def _get_group(method: str, host: str, norm_path: str, kind: str) -> Dict[str, Any]:
            key = (method, host, norm_path)
            if key not in groups:
                groups[key] = {
                    "method": method,
                    "host": host,
                    "path": norm_path,
                    "kind": kind,
                    "count": 0,
                    "statuses": [],
                    "schema_keys": [],
                    "errors": [],
                }
            return groups[key]

        for ev in resps:
            rid = ev.get("requestId", "")
            resp = ev.get("response", {})
            req = reqs.get(rid, {})
            url = resp.get("url") or req.get("url", "")
            if not url or (url_filter and url_filter not in url):
                continue

            parts = urllib.parse.urlsplit(url)
            method = req.get("method", "GET")
            host = parts.netloc
            norm_path = _normalize_path(parts.path)
            req_h = {**req.get("headers", {}), **extra_hdrs.get(rid, {})}
            resp_h = dict(resp.get("headers") or {})
            mime = resp.get("mimeType", "")
            post_data = req.get("postData")
            kind = _classify_endpoint(parts.scheme, parts.path, mime, req_h, resp_h, post_data)

            body_text = ""
            if rid and kind not in ("sse", "websocket"):
                try:
                    binfo = self.c.call("Network.getResponseBody", {"requestId": rid})
                    body_text = binfo.get("body", "") or ""
                except CdpError:
                    pass

            grp = _get_group(method, host, norm_path, kind)
            grp["count"] += 1
            status = resp.get("status")
            if status is not None and status not in grp["statuses"]:
                grp["statuses"].append(status)

            parsed_resp = _try_json(body_text)
            for k in _top_level_keys(parsed_resp):
                if k not in grp["schema_keys"]:
                    grp["schema_keys"].append(k)

            err = None
            if status is not None:
                err = ErrorClassifier.classify_http(
                    int(status), resp_h, body_text, expect_json=(kind == "rest_json")
                )
            if err is None and body_text:
                err = ErrorClassifier.classify_payload(body_text)
            if err is not None:
                finding = {"code": err.code, "message": str(err), **err.details}
                if finding not in grp["errors"]:
                    grp["errors"].append(finding)

            if include_samples and "sample" not in grp:
                grp["sample"] = {
                    "url": url,
                    "status": status,
                    "request_headers": redact_headers(req_h),
                    "response_headers": redact_headers(resp_h),
                    "body_preview": body_text[:500],
                }

        for ws in ws_map.values():
            url = ws.get("url", "")
            if not url or (url_filter and url_filter not in url):
                continue
            parts = urllib.parse.urlsplit(url)
            grp = _get_group("WS", parts.netloc, _normalize_path(parts.path), "websocket")
            grp["count"] += 1
            for frame in ws.get("frames", []):
                for k in _top_level_keys(_try_json(frame)):
                    if k not in grp["schema_keys"]:
                        grp["schema_keys"].append(k)
            if include_samples and "sample" not in grp:
                grp["sample"] = {"url": url, "frames": ws.get("frames", [])[:2]}

        endpoints = list(groups.values())
        return {
            "ok": True,
            "url_filter": url_filter,
            "seconds": seconds,
            "count": len(endpoints),
            "endpoints": endpoints,
        }

    def record_session(
        self,
        seconds: float = 10.0,
        url_filter: str = "",
        out_path: Optional[str] = None,
        max_body_kb: int = 64,
    ) -> Dict[str, Any]:
        max_bytes = max(1, int(max_body_kb)) * 1024
        try:
            meta = (
                self.c.evaluate(
                    "({url: location.href, title: document.title, "
                    "body_text: (document.body && document.body.innerText || '')})"
                )
                or {}
            )
        except CdpError:
            meta = {}

        try:
            raw_cookies = self.c.call("Storage.getCookies").get("cookies", [])
        except CdpError:
            raw_cookies = []
        cookies_meta = [redact_cookie(c) for c in raw_cookies]

        self.c.call("Network.enable")
        reqs: Dict[str, Dict[str, Any]] = {}
        extra_hdrs: Dict[str, Dict[str, Any]] = {}
        resps: List[Dict[str, Any]] = []

        def _on_req(params: dict) -> None:
            rid = params.get("requestId", "")
            req = params.get("request", {})
            if rid:
                reqs[rid] = {
                    "requestId": rid,
                    "url": req.get("url", ""),
                    "method": (req.get("method") or "GET").upper(),
                    "headers": dict(req.get("headers") or {}),
                    "postData": req.get("postData") or "",
                }

        def _on_extra(params: dict) -> None:
            rid = params.get("requestId", "")
            if rid:
                extra_hdrs.setdefault(rid, {}).update(params.get("headers") or {})

        def _on_resp(params: dict) -> None:
            resps.append(params)

        self.c.on("Network.requestWillBeSent", _on_req)
        self.c.on("Network.requestWillBeSentExtraInfo", _on_extra)
        self.c.on("Network.responseReceived", _on_resp)

        deadline = time.monotonic() + max(0.05, seconds)
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            try:
                self.c.wait_event("Network.responseReceived", timeout=remaining)
            except Timeout:
                break

        requests_out: List[Dict[str, Any]] = []
        for rid, req in reqs.items():
            url = req.get("url", "")
            if url_filter and url_filter not in url:
                continue
            hdrs = {**req.get("headers", {}), **extra_hdrs.get(rid, {})}
            post_data = str(req.get("postData") or "")
            requests_out.append({
                "requestId": rid,
                "url": url,
                "method": req.get("method", "GET"),
                "headers": redact_headers(hdrs),
                "postData": post_data[:max_bytes],
                "truncated": len(post_data) > max_bytes,
            })

        responses_out: List[Dict[str, Any]] = []
        for ev in resps:
            rid = ev.get("requestId", "")
            resp = ev.get("response", {})
            url = resp.get("url") or reqs.get(rid, {}).get("url", "")
            if url_filter and url_filter not in url:
                continue
            body_info: Dict[str, Any] = {}
            if rid:
                try:
                    body_info = self.c.call("Network.getResponseBody", {"requestId": rid})
                except CdpError:
                    pass
            body = str(body_info.get("body") or "")
            responses_out.append({
                "requestId": rid,
                "url": url,
                "status": resp.get("status"),
                "mimeType": resp.get("mimeType"),
                "headers": redact_headers(resp.get("headers") or {}),
                "body": body[:max_bytes],
                "base64Encoded": bool(body_info.get("base64Encoded", False)),
                "truncated": len(body) > max_bytes,
            })

        body_text = str(meta.get("body_text") or "")
        bundle: Dict[str, Any] = {
            "recorded_at": time.time(),
            "url": meta.get("url", ""),
            "title": meta.get("title", ""),
            "body_text": body_text[:max_bytes],
            "cookies_meta": cookies_meta,
            "requests": requests_out,
            "responses": responses_out,
        }
        if out_path:
            fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(bundle, f, indent=2)
            os.chmod(out_path, 0o600)
        return bundle
