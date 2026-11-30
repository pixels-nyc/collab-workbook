"""Resilient local OpenAI-compatible gateway for Pi, Pi Durable, and OpenCode.

Listens permanently on 127.0.0.1:8000 and proxies /v1/models and
/v1/chat/completions across an ordered upstream list (active Colab ControlMaster
tunnel(s) + optional Free API fallback). If the active upstream drops or returns
5xx/429, it fails over transparently and updates pixelbar Dynamic Island.
100% Python stdlib.
"""
from __future__ import annotations

import argparse
import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from colab.account_scope import doctor_accounts
from colab.service_runner import no_proxy_opener
from compute.island_telemetry import IslandEvent, IslandPublisher
from compute.tps_pool import UpstreamPool, UpstreamSlot, extract_completion_tokens

# Backwards compat: Upstream is UpstreamSlot.
Upstream = UpstreamSlot


@dataclass
class Upstream:
    name: str
    base_url: str  # e.g. "http://127.0.0.1:18000" or "https://api.groq.com/openai"
    api_key: str = ""
    model_override: str = ""
    healthy: bool = True
    last_error: str = ""


class LocalComputeGateway:
    """Sticky-endpoint reverse proxy with automatic upstream failover."""

    def __init__(
        self,
        upstreams: list[Upstream],
        *,
        host: str = "127.0.0.1",
        port: int = 8000,
        pix_dir: Optional[Path] = None,
        publisher: Optional[IslandPublisher] = None,
        on_failover: Optional[Callable[[Upstream, str], None]] = None,
        on_success: Optional[Callable[[], None]] = None,
        feeder: Optional[Any] = None,
        auto_boot_default: bool = False,
        ledger: Optional[Any] = None,
        strategy: str = "failover",
        req_timeout_s: float = 120.0,
    ):
        if not upstreams:
            raise ValueError("LocalComputeGateway requires at least one Upstream")
        self.pool = UpstreamPool(
            [u if isinstance(u, UpstreamSlot) else UpstreamSlot(u.name, u.base_url) for u in upstreams],
            strategy=strategy,
        )
        # Single source of truth: pool owns the slots.
        self.upstreams = self.pool.slots
        self.host = host
        self.port = port
        self._pix_dir = pix_dir or (Path.home() / ".config" / "pix")
        self._publisher = publisher
        self._on_failover = on_failover
        self._on_success = on_success
        self._feeder = feeder
        self._auto_boot_default = auto_boot_default
        self._ledger = ledger
        self._last_prompt_t = 0.0
        self._user_signal: Optional[dict[str, Any]] = None
        self._auth_token_env: Optional[str] = None
        self._req_timeout_s = req_timeout_s
        self._opener = no_proxy_opener()
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def _emit_island(self, phase: str, detail: str) -> None:
        if self._publisher is None:
            return
        cur = self.pool.slots[self.pool._active_idx]
        self._publisher.publish(
            IslandEvent(job_id="gateway", ai_type="llm", phase=phase, model=cur.name, detail=detail),
            force=True,
        )

    def health_snapshot(self) -> dict[str, Any]:
        from compute.presence_signal import evaluate_fleet_policy
        colab_doc = doctor_accounts(pix_dir=self._pix_dir, hydrate=False)
        snap = self.pool.snapshot()
        snap.update({
            "ok": True,
            "colab_accounts_total": len(colab_doc["accounts"]),
            "colab_accounts_eligible": colab_doc["eligible_count"],
            "pending_approvals": self._ledger.pending_count() if self._ledger else 0,
            "queued_jobs": len(self._ledger.list_jobs(status="queued")) if self._ledger else 0,
            "user_signal": self._user_signal,
            "fleet_policy": evaluate_fleet_policy(self._user_signal),
        })
        return snap

    @property
    def failover_count(self) -> int:
        return self.pool.failover_count

    def forward(self, method: str, path: str, body: Optional[bytes], content_type: str = "application/json",
                req_headers: Optional[dict[str, str]] = None) -> tuple[int, str, bytes]:
        import time as _t
        from compute.model_aliases import load_model_aliases, resolve_model_for_upstream, sort_indices_for_alias
        try:
            aliases = load_model_aliases(pix_dir=self._pix_dir)
        except Exception:
            aliases = {}
        # User-defined alias: reorder candidates by intent + gate Colab boot.
        # Otherwise the caller's exact model string passes through untouched
        # (pix-cli ModelStepDownPolicy drives real IDs mid-run).
        requested_model = ""
        if body and path.endswith("/chat/completions"):
            try:
                requested_model = str(json.loads(body.decode("utf-8")).get("model", ""))
            except Exception:
                requested_model = ""
        order = self.pool.candidate_order()
        if requested_model and aliases.get(requested_model):
            full = sort_indices_for_alias(list(range(len(self.pool.slots))),
                                          [s.name for s in self.pool.slots], requested_model, aliases)
            want = [i for i in full if i in set(order)]
            order = want or order
            entry = aliases.get(requested_model) or {}
            if entry.get("allow_colab_boot") is False:
                order = [i for i in order if not self.pool.slots[i].name.startswith("colab")]

        errors: list[str] = []
        for idx in order:
            up = self.pool.begin_request(idx)
            url = f"{up.base_url.rstrip('/')}{path}"
            payload = body
            if payload and path.endswith("/chat/completions"):
                try:
                    obj = json.loads(payload.decode("utf-8"))
                    if up.model_override:
                        obj["model"] = up.model_override
                    elif requested_model and aliases.get(requested_model):
                        obj["model"] = resolve_model_for_upstream(requested_model, up.name, aliases)
                    payload = json.dumps(obj).encode("utf-8")
                except Exception:
                    pass
            headers = {"Content-Type": content_type}
            if up.api_key:
                headers["Authorization"] = f"Bearer {up.api_key}"
            req = urllib.request.Request(url, data=payload, headers=headers, method=method)
            t0 = _t.monotonic()
            try:
                with self._opener.open(req, timeout=self._req_timeout_s) as resp:
                    resp_body = resp.read()
                    resp_ct = resp.headers.get("Content-Type", "application/json")
                    toks = extract_completion_tokens(resp_body)
                    switched, was_unhealthy = self.pool.record_success(
                        idx, elapsed_s=_t.monotonic() - t0, completion_tokens=toks)
                    if switched or was_unhealthy:
                        self._emit_island("ready", f"active: {up.name}")
                    if self._on_success:
                        self._on_success()
                    return resp.status, resp_ct, resp_body
            except urllib.error.HTTPError as exc:
                err_msg = f"HTTP {exc.code}"
                if exc.code < 500 and exc.code != 429:
                    self.pool.record_error(idx, f"HTTP {exc.code} (client)")
                    return exc.code, "application/json", exc.read()
                self.pool.record_error(idx, err_msg)
                errors.append(f"{up.name}: {err_msg}")
                if self._on_failover:
                    self._on_failover(up, err_msg)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                self.pool.record_error(idx, err_msg)
                errors.append(f"{up.name}: {err_msg}")
                if self._on_failover:
                    self._on_failover(up, err_msg)

        hdrs = {k.lower(): v for k, v in (req_headers or {}).items()}
        alias_entry = aliases.get(requested_model) if requested_model else None
        allow_auto = (self._auto_boot_default or hdrs.get("x-pixos-auto-boot", "").lower() in ("1", "true", "yes"))
        if alias_entry is not None and alias_entry.get("allow_colab_boot") is False:
            allow_auto = False
        caller = hdrs.get("x-pixos-caller", "interactive")
        if allow_auto and self._feeder is not None:
            started = self._feeder.trigger_boot(f"opt-in:{caller}")
            msg = "Auto-boot triggered; retry shortly" if started else "Compute boot already in progress"
        else:
            # Notify-only: never spend CU silently; log to ledger + prompt human
            now = time.monotonic()
            if now - self._last_prompt_t >= 30.0:
                self._last_prompt_t = now
                if self._ledger is not None:
                    try:
                        self._ledger.request_action(action="boot_colab", runtime="colab",
                                                    caller=caller, tier="T4", pre_approved=False)
                    except Exception:
                        pass
                self._emit_island("needs_boot", f"{caller}: POST /control/boot to start")
            msg = "All compute upstreams unavailable (interactive notify sent; POST /control/boot or pass X-PixOS-Auto-Boot: 1)"
        err_payload = json.dumps({"error": {"message": msg, "details": errors}}).encode("utf-8")
        return 503, "application/json", err_payload

    def _make_handler(self):
        gw = self

        class _Handler(BaseHTTPRequestHandler):
            def _send(self, code: int, ct: str, data: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self) -> bool:
                import os as _os
                if not gw._auth_token_env:
                    return True
                expected = _os.environ.get(gw._auth_token_env, "")
                if not expected:
                    return True
                got = self.headers.get("Authorization", "")
                return got == f"Bearer {expected}"

            def do_GET(self):
                if self.path == "/healthz":
                    self._send(200, "application/json", json.dumps(gw.health_snapshot(), indent=2).encode("utf-8"))
                    return
                if not self._authorized():
                    self._send(401, "application/json", json.dumps({"error": "missing or invalid Authorization bearer"}).encode())
                    return
                if self.path == "/control/ledger":
                    items = gw._ledger.list_recent(limit=20) if gw._ledger else []
                    self._send(200, "application/json", json.dumps({"ok": True, "actions": items}).encode())
                    return
                if self.path == "/control/queue":
                    jobs = gw._ledger.list_jobs(limit=30) if gw._ledger else []
                    self._send(200, "application/json", json.dumps({"ok": True, "jobs": jobs}).encode())
                    return
                if self.path == "/control/beacons":
                    beacons = gw._ledger.list_beacons() if gw._ledger else []
                    self._send(200, "application/json", json.dumps({"ok": True, "beacons": beacons}).encode())
                    return
                if self.path == "/control/store":
                    try:
                        from compute.ux_store import build_store_catalog
                        cat = build_store_catalog()
                    except Exception as exc:
                        cat = {"ok": False, "error": str(exc)}
                    self._send(200, "application/json", json.dumps(cat, indent=2).encode())
                    return
                if self.path == "/control/oversight":
                    try:
                        from compute.oversight_hub import build_oversight_snapshot
                        snap = build_oversight_snapshot(compute_health=gw.health_snapshot())
                    except Exception as exc:
                        snap = {"ok": False, "error": str(exc)}
                    self._send(200, "application/json", json.dumps(snap, indent=2).encode())
                    return
                if self.path == "/ui":
                    try:
                        from compute.oversight_hub import render_minimal_ui_html
                        html = render_minimal_ui_html().encode()
                    except Exception:
                        html = b"<html><body>oversight unavailable</body></html>"
                    self._send(200, "text/html; charset=utf-8", html)
                    return
                if self.path in ("/v1/models", "/models"):
                    try:
                        from compute.model_aliases import load_model_aliases
                        aliases = load_model_aliases(pix_dir=gw._pix_dir)
                    except Exception:
                        aliases = {}
                    # Live model IDs from healthy upstreams + user aliases.
                    seen: dict[str, dict[str, Any]] = {}
                    for akey, aval in sorted(aliases.items()):
                        seen[akey] = {"id": akey, "pixos_alias": True,
                                      "description": str((aval or {}).get("description", ""))}
                    for slot in gw.pool.slots:
                        if not slot.healthy:
                            continue
                        try:
                            req = urllib.request.Request(
                                f"{slot.base_url.rstrip('/')}/v1/models",
                                headers={"Authorization": f"Bearer {slot.api_key}"} if slot.api_key else {},
                                method="GET")
                            with gw._opener.open(req, timeout=2.0) as resp:
                                data = json.loads(resp.read().decode("utf-8"))
                            for m in (data.get("data") or []):
                                mid = str(m.get("id", "")) if isinstance(m, dict) else str(m)
                                if mid and mid not in seen:
                                    seen[mid] = {"id": mid, "owned_by": slot.name}
                        except Exception:
                            continue
                    self._send(200, "application/json", json.dumps({
                        "object": "list",
                        "data": [seen[k] for k in sorted(seen)],
                    }).encode())
                    return
                code, ct, data = gw.forward("GET", self.path, None, req_headers=dict(self.headers))
                self._send(code, ct, data)

            def do_POST(self):
                if self.path not in ("/control/boot", "/control/down", "/control/store/sync-mcp") and not self._authorized():
                    self._send(401, "application/json", json.dumps({"error": "missing or invalid Authorization bearer"}).encode())
                    return
                if self.path == "/control/store/sync-mcp":
                    try:
                        from compute.ux_store import sync_mcp_registry
                        res = sync_mcp_registry(apply=True)
                    except Exception as exc:
                        res = {"ok": False, "error": str(exc)}
                    self._send(200, "application/json", json.dumps(res).encode())
                    return
                if self.path == "/control/boot":
                    if gw._feeder is None:
                        self._send(501, "application/json", json.dumps({"ok": False, "error": "feeder_not_attached"}).encode())
                        return
                    started = gw._feeder.trigger_boot("user-action")
                    self._send(202, "application/json", json.dumps({"ok": True, "started": started, "session": gw._feeder.session_name, "tier": gw._feeder.tier}).encode())
                    return
                if self.path == "/control/down":
                    stopped = bool(gw._feeder and gw._feeder.maybe_idle_teardown(now=float("inf")))
                    self._send(200, "application/json", json.dumps({"ok": True, "stopped": stopped}).encode())
                    return
                if self.path == "/control/ledger":
                    items = gw._ledger.list_recent(limit=20) if gw._ledger else []
                    self._send(200, "application/json", json.dumps({"ok": True, "actions": items}).encode())
                    return
                if self.path == "/control/queue/enqueue":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    try:
                        body = json.loads(raw.decode("utf-8"))
                        job = gw._ledger.enqueue_job(kind=str(body.get("kind", "task")),
                                                     workload=str(body.get("workload", "llm")),
                                                     payload=body.get("payload") or {}) if gw._ledger else None
                        self._send(201 if job else 503, "application/json",
                                    json.dumps({"ok": job is not None, "job": job}).encode())
                    except Exception as exc:
                        self._send(400, "application/json", json.dumps({"ok": False, "error": str(exc)}).encode())
                    return
                if self.path == "/control/queue/claim":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    try:
                        body = json.loads(raw.decode("utf-8"))
                        job = gw._ledger.claim_job(worker_node=str(body.get("worker_node", "")),
                                                   workloads=body.get("workloads"),
                                                   lease_ttl_s=float(body.get("lease_ttl_s", 300.0))) if gw._ledger else None
                        self._send(200, "application/json", json.dumps({"ok": True, "job": job}).encode())
                    except Exception as exc:
                        self._send(400, "application/json", json.dumps({"ok": False, "error": str(exc)}).encode())
                    return
                if self.path == "/control/queue/complete":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    try:
                        body = json.loads(raw.decode("utf-8"))
                        rec = gw._ledger.complete_job(str(body.get("job_id", "")), ok=bool(body.get("ok", True)),
                                                      result=body.get("result") or {}) if gw._ledger else None
                        ok = rec is not None
                        self._send(200 if ok else 404, "application/json",
                                    json.dumps({"ok": ok, "job": rec}).encode())
                    except Exception as exc:
                        self._send(400, "application/json", json.dumps({"ok": False, "error": str(exc)}).encode())
                    return
                if self.path == "/control/beacon":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    try:
                        data = json.loads(raw.decode("utf-8"))
                        rec = gw._ledger.record_beacon(data) if gw._ledger else None
                        self._send(200, "application/json",
                                    json.dumps({"ok": True, "beacon": rec}).encode())
                    except Exception as exc:
                        self._send(400, "application/json",
                                    json.dumps({"ok": False, "error": str(exc)}).encode())
                    return
                if self.path == "/control/signal":
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    try:
                        from compute.presence_signal import evaluate_fleet_policy
                        data = json.loads(raw.decode("utf-8"))
                        gw._user_signal = data
                        policy = evaluate_fleet_policy(data)
                        if gw._feeder is not None:
                            gw._feeder.idle_down_s = float(policy["effective_idle_down_s"])
                        self._send(200, "application/json",
                                    json.dumps({"ok": True, "signal": data, "policy": policy}).encode())
                    except Exception as exc:
                        self._send(400, "application/json",
                                    json.dumps({"ok": False, "error": str(exc)}).encode())
                    return
                if self.path.startswith("/control/approve/"):
                    aid = self.path.rsplit("/", 1)[-1]
                    rec = gw._ledger.decide(aid, approve=True, actor="human") if gw._ledger else None
                    if rec is not None and rec.get("status") == "approved" and gw._feeder is not None:
                        gw._feeder.trigger_boot(f"approved:{aid}")
                    ok = rec is not None and rec.get("status") == "approved"
                    self._send(200 if ok else 404, "application/json",
                                json.dumps({"ok": ok, "action": rec}).encode())
                    return
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                ct = self.headers.get("Content-Type", "application/json")
                code, resp_ct, data = gw.forward("POST", self.path, body, content_type=ct, req_headers=dict(self.headers))
                self._send(code, resp_ct, data)

            def log_message(self, format, *args):
                return

        return _Handler

    def start_background(self) -> tuple[str, int]:
        self._server = ThreadingHTTPServer((self.host, self.port), self._make_handler())
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._emit_island("ready", f"127.0.0.1:{self.port}")
        return self.host, self.port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


def discover_free_api_upstreams(pix_dir: Optional[Path] = None) -> list[Upstream]:
    """Return configured 0-CU OpenAI-compatible free_api upstreams (empty if keyless)."""
    import os
    from compute.free_api_driver import FreeApiServiceDriver, load_services_config, _read_json
    pdir = pix_dir or (Path.home() / ".config" / "pix")
    cfg = load_services_config(pix_dir=pdir)
    keys = _read_json(pdir / "keys.json")
    out: list[Upstream] = []
    for name, pcfg in (cfg.get("free_api_providers") or {}).items():
        key = os.environ.get(pcfg.get("key_env", ""), "")
        if not key and pcfg.get("pix_key"):
            top = keys.get(pcfg["pix_key"]) or (keys.get("providers") or {}).get(pcfg["pix_key"])
            key = (top.get("key") or top.get("token") or "") if isinstance(top, dict) else (str(top) if top else "")
        if key:
            out.append(Upstream(
                name=f"free:{name}",
                base_url=str(pcfg["base_url"]).rstrip("/"),
                api_key=str(key),
                model_override=str(pcfg.get("default_model", "")),
            ))
    return out


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="PixOS local OpenAI-compatible compute gateway.")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--upstream", action="append", default=[], help="name=url (repeatable in priority order)")
    p.add_argument("--auto-boot", action="store_true", help="auto-boot Colab on failover (spends CU!)")
    p.add_argument("--idle-down-s", type=float, default=900.0, help="idle seconds before auto-teardown")
    p.add_argument("--tier", default="T4", help="Colab GPU tier for auto-boot")
    p.add_argument("--no-free-fallback", action="store_true", help="disable auto-attaching configured free_api upstreams")
    p.add_argument("--strategy", default="failover", choices=("failover", "least_inflight"),
                   help="upstream selection: failover (save CU) or least_inflight (share TPS)")
    p.add_argument("--auth-token-env", default=None,
                   help="env var holding a bearer token; when set, non-/healthz routes require Authorization: Bearer <token>")
    args = p.parse_args(argv)

    ups: list[Upstream] = []
    for item in (args.upstream or ["colab-primary=http://127.0.0.1:18000"]):
        name, url = item.split("=", 1) if "=" in item else ("upstream", item)
        ups.append(Upstream(name=name.strip(), base_url=url.strip()))
    if not args.no_free_fallback:
        ups.extend(discover_free_api_upstreams())

    pub = IslandPublisher()
    from compute.auto_feeder import ColabAutoFeeder
    from compute.approval_ledger import ComputeLedger
    feeder = ColabAutoFeeder(tier=args.tier, idle_down_s=args.idle_down_s, publisher=pub)
    ledger = ComputeLedger()

    def _on_failover(up, err: str) -> None:
        feeder.trigger_boot(f"{up.name}:{err}")

    gw = LocalComputeGateway(ups, host=args.host, port=args.port, publisher=pub,
                             feeder=feeder, auto_boot_default=args.auto_boot, ledger=ledger,
                             strategy=args.strategy,
                             on_failover=_on_failover, on_success=feeder.touch)
    if args.auth_token_env:
        gw._auth_token_env = args.auth_token_env
    _, bound_port = gw.start_background()
    mode = "auto-boot ON" if args.auto_boot else "notify-only (POST /control/boot or X-PixOS-Auto-Boot: 1 to boot)"
    print(f"PixOS LocalComputeGateway listening on http://{args.host}:{bound_port} ({len(ups)} upstreams) [{mode}]", flush=True)
    try:
        from compute.presence_signal import evaluate_fleet_policy
        while True:
            time.sleep(30)
            # Lid-closed safety: recompute fleet policy so an expired heartbeat
            # automatically shortens teardown to 180s before the next sweep.
            try:
                feeder.idle_down_s = float(
                    evaluate_fleet_policy(gw._user_signal)["effective_idle_down_s"])
            except Exception:
                pass
            feeder.maybe_idle_teardown()
    except KeyboardInterrupt:
        gw.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
