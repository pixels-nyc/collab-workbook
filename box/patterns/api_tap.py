"""ApiTapPattern: passive token capture, resilient page/direct fetch, and hybrid API->DOM fallback."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from ..core.errors import (
    CdpError,
    RateLimited,
    SchemaDrift,
    Unsupported,
    UpstreamError,
)
from ..core.errors_detect import ErrorClassifier


def _maybe_parse_json(raw: str, headers: dict[str, str], expect_json: bool) -> Any:
    ct = {str(k).lower(): str(v).lower() for k, v in headers.items()}.get("content-type", "")
    if "application/json" in ct or expect_json:
        try:
            return json.loads(raw)
        except ValueError:
            pass
    return raw


class ApiTapPattern:
    """Mixin expecting ``self.network`` and ``self.conn`` (and optionally ``self.storage``, ``self.throttle``)."""

    def capture_tokens(
        self,
        url_filter: str = "",
        seconds: float = 5.0,
        header_names: Optional[tuple[str, ...]] = None,
    ) -> list[dict[str, Any]]:
        if header_names is not None:
            return self.network.capture_headers(
                url_filter=url_filter,
                seconds=seconds,
                header_names=header_names,
            )
        return self.network.capture_headers(url_filter=url_filter, seconds=seconds)

    def _run_with_resilience(
        self,
        do_request: Callable[[], dict[str, Any]],
        expect_json: bool = False,
        raise_on_error: bool = True,
        max_retries: int = 2,
        max_auto_wait: float = 10.0,
    ) -> dict[str, Any]:
        throttle = getattr(self, "throttle", None)
        for attempt in range(max(0, int(max_retries)) + 1):
            if throttle is not None and hasattr(throttle, "before_request"):
                throttle.before_request(max_auto_wait=max_auto_wait)

            try:
                res = do_request()
            except UpstreamError as exc:
                err = exc
                res = {"ok": False, "status": 0, "headers": {}, "body": ""}
            else:
                status = int(res.get("status") or 0)
                hdrs = res.get("headers") or {}
                body = res.get("body")
                err = ErrorClassifier.classify_http(status, hdrs, body, expect_json=expect_json)
                if err is None:
                    err = ErrorClassifier.classify_payload(body)

            if err is None:
                if throttle is not None and hasattr(throttle, "record_success"):
                    throttle.record_success()
                return res

            if throttle is not None and hasattr(throttle, "record_error"):
                throttle.record_error(err)

            retryable = isinstance(err, (RateLimited, UpstreamError)) and attempt < max_retries
            if retryable:
                ra = getattr(err, "retry_after", None)
                if isinstance(err, RateLimited) and ra is not None and ra > max_auto_wait:
                    retryable = False
                else:
                    wait_s = float(ra) if ra is not None else min(max_auto_wait, float(2 ** attempt))
                    if wait_s <= max_auto_wait:
                        if wait_s > 0:
                            time.sleep(wait_s)
                        continue

            if raise_on_error:
                raise err
            return {**res, "ok": False, "error": err.to_dict()["error"]}

        raise UpstreamError("request failed after retries")  # pragma: no cover

    def page_fetch(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Optional[dict[str, str]] = None,
        expect_json: bool = False,
        raise_on_error: bool = True,
        max_retries: int = 2,
        max_auto_wait: float = 10.0,
    ) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "method": method.upper(),
            "credentials": "include",
        }
        if headers:
            opts["headers"] = headers
        if body is not None:
            opts["body"] = body if isinstance(body, str) else json.dumps(body)

        js = f"""(async () => {{
          const r = await fetch({json.dumps(url)}, {json.dumps(opts)});
          const ct = r.headers.get('content-type') || '';
          const raw = await r.text();
          let data = raw;
          if (ct.includes('application/json')) {{
            try {{ data = JSON.parse(raw); }} catch (_) {{}}
          }}
          const hdrs = {{}};
          r.headers.forEach((v, k) => {{ hdrs[k] = v; }});
          return {{ok: r.ok, status: r.status, headers: hdrs, body: data}};
        }})()"""

        return self._run_with_resilience(
            lambda: self.conn.evaluate(js, await_promise=True) or {},
            expect_json=expect_json,
            raise_on_error=raise_on_error,
            max_retries=max_retries,
            max_auto_wait=max_auto_wait,
        )

    def direct_fetch(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Optional[dict[str, str]] = None,
        expect_json: bool = False,
        raise_on_error: bool = True,
        max_retries: int = 2,
        max_auto_wait: float = 10.0,
    ) -> dict[str, Any]:
        req_headers = dict(headers or {})
        has_cookie = any(k.lower() == "cookie" for k in req_headers)
        storage = getattr(self, "storage", None)
        if not has_cookie and storage is not None:
            try:
                cookies = storage.cookies([url], reveal=True)
                if cookies:
                    req_headers["Cookie"] = "; ".join(
                        f"{c['name']}={c['value']}" for c in cookies if c.get("name")
                    )
            except Exception:
                pass

        data_bytes: Optional[bytes] = None
        if body is not None:
            if isinstance(body, bytes):
                data_bytes = body
            elif isinstance(body, str):
                data_bytes = body.encode("utf-8")
            else:
                data_bytes = json.dumps(body).encode("utf-8")
                if not any(k.lower() == "content-type" for k in req_headers):
                    req_headers["Content-Type"] = "application/json"

        def _do() -> dict[str, Any]:
            req = urllib.request.Request(
                url, data=data_bytes, headers=req_headers, method=method.upper()
            )
            try:
                with urllib.request.urlopen(req, timeout=30.0) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    hdrs = dict(resp.headers.items())
                    return {
                        "ok": 200 <= resp.status < 300,
                        "status": resp.status,
                        "headers": hdrs,
                        "body": _maybe_parse_json(raw, hdrs, expect_json),
                    }
            except urllib.error.HTTPError as e:
                raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
                hdrs = dict(e.headers.items()) if e.headers else {}
                return {
                    "ok": False,
                    "status": e.code,
                    "headers": hdrs,
                    "body": _maybe_parse_json(raw, hdrs, expect_json),
                }
            except urllib.error.URLError as e:
                raise UpstreamError(f"direct_fetch failed: {e.reason}")

        return self._run_with_resilience(
            _do,
            expect_json=expect_json,
            raise_on_error=raise_on_error,
            max_retries=max_retries,
            max_auto_wait=max_auto_wait,
        )

    def hybrid_call(
        self,
        api_fn: Callable[[], Any],
        dom_fn: Callable[[], Any],
        transport: str = "hybrid",
    ) -> Any:
        if transport == "dom":
            return dom_fn()
        if transport == "api":
            return api_fn()
        try:
            return api_fn()
        except (Unsupported, SchemaDrift, CdpError):
            return dom_fn()
