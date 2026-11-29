"""``box`` CLI: JSON on stdout by default, ``--text`` for primary payload, ``--stream`` for NDJSON."""
from __future__ import annotations

import argparse
import json
import sys
from typing import List, Optional

from ..api import Box
from ..core.errors import BoxError


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("-p", "--profile", help="chrome-box profile (default: the only live session)")
    p.add_argument("--port", type=int, help="explicit CDP port")
    p.add_argument("--text", action="store_true", help="print only the primary text payload")
    p.add_argument("--timeout", type=float, default=30.0, help="CDP call timeout (s)")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="box", description="PiX OS site automation over Chrome DevTools Protocol")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        _common(p)
        return p

    p = add("start", "launch/reuse a sandboxed profile with CDP")
    p.add_argument("profile_name")
    p.add_argument("--url")
    p.add_argument("--headless", action="store_true")

    p = add("stop", "close a profile's browser")
    p.add_argument("profile_name")

    add("status", "list sessions + known sites")
    add("info", "browser/page/target info")
    add("tabs", "list open browser tabs")

    p = add("goto", "navigate current tab to URL")
    p.add_argument("url")

    p = add("shot", "screenshot")
    p.add_argument("out")
    p.add_argument("--full", action="store_true")

    p = add("cookies", "list cookies (masked by default)")
    p.add_argument("--reveal", action="store_true")
    p.add_argument("--url", action="append", dest="urls", help="filter by URL (repeatable)")

    p = add("storage", "local/session storage")
    p.add_argument("kind", nargs="?", default="local", choices=["local", "session"])
    p.add_argument("--reveal", action="store_true")

    p = add("tokens", "passively capture auth headers/tokens from network traffic")
    p.add_argument("--filter", dest="url_filter", default="", help="URL substring filter")
    p.add_argument("--seconds", type=float, default=5.0, help="capture window (s)")

    auth_p = sub.add_parser("auth", help="export/import 0600 auth state")
    auth_sub = auth_p.add_subparsers(dest="auth_op", required=True)
    for op in ("export", "import"):
        ap_op = auth_sub.add_parser(op, help=f"{op} auth state JSON")
        _common(ap_op)
        ap_op.add_argument("path")

    p = add("upload", "set files on an <input type=file>")
    p.add_argument("selector")
    p.add_argument("files", nargs="+")

    p = add("clip", "clipboard get|set (browser or --system)")
    p.add_argument("op", choices=["get", "set"])
    p.add_argument("value", nargs="?", default="")
    p.add_argument("--system", action="store_true")

    add("sites", "list registered site plugins")

    p = add("serve", "run loopback HTTP / Unix-socket API daemon")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--listen", type=int, default=8765)
    p.add_argument("--socket", help="optional Unix domain socket path (0600)")

    add("mcp", "run stdio JSON-RPC 2.0 MCP server")

    g = sub.add_parser("gemini", help="gemini.google.com chats + inference")
    gs = g.add_subparsers(dest="sub", required=True)

    def gadd(name: str, help_: str) -> argparse.ArgumentParser:
        gp = gs.add_parser(name, help=help_)
        _common(gp)
        return gp

    p = gadd("ask", "send a prompt, print the reply")
    p.add_argument("prompt", nargs="?", help="prompt (or stdin)")
    p.add_argument("-f", "--file", action="append", default=[])
    p.add_argument("--chat", help="existing chat id")
    p.add_argument("--new", action="store_true")
    p.add_argument("--model", help="select Gemini model before sending")
    p.add_argument("--no-wait", action="store_true")
    p.add_argument("--wait-timeout", type=float, default=120.0)
    p.add_argument("--stream", action="store_true", help="emit NDJSON delta/done events")

    p = gadd("chats", "list sidebar chats")
    p.add_argument("-n", "--limit", type=int, default=50)

    p = gadd("read", "read turns of a chat")
    p.add_argument("chat", nargs="?")
    p.add_argument("--last", type=int)

    gadd("new", "open a fresh chat")
    gadd("probe", "check selector health against live UI")
    gadd("models", "list available Gemini models and active model")
    p = gadd("model", "select a Gemini model (or show current if omitted)")
    p.add_argument("name", nargs="?", help="model name, substring, or alias (e.g. flash, pro, thinking)")

    p = add("inspect", "inspect live page a11y tree and suggest selectors")
    p.add_argument("--max-nodes", type=int, default=120)
    p.add_argument("--max-elements", type=int, default=60)

    p = add("discover", "discover API endpoints from live network traffic")
    p.add_argument("--filter", dest="url_filter", default="", help="URL substring filter")
    p.add_argument("--seconds", type=float, default=10.0, help="capture window (s)")
    p.add_argument("--save", help="merge discovered endpoints into site plugin")

    p = add("fetch", "fetch a URL via page or direct HTTP")
    p.add_argument("url")
    p.add_argument("-X", "--method", default="GET")
    p.add_argument("-d", "--data", dest="body", default=None)
    p.add_argument("-H", "--header", action="append", default=[], dest="headers")
    p.add_argument("--mode", choices=["page", "direct"], default="page")
    p.add_argument("--json", action="store_true", dest="expect_json")

    p = add("extract", "extract structured data using a JSON spec")
    p.add_argument("--spec", required=True, help="JSON spec string or path to JSON file")

    p = add("record", "record sanitized HAR-lite session bundle")
    p.add_argument("--seconds", type=float, default=10.0)
    p.add_argument("--filter", dest="url_filter", default="")
    p.add_argument("-o", "--out", help="output JSON file path")
    p.add_argument("--max-body-kb", type=int, default=64)

    p = add("scaffold", "generate a new site plugin")
    p.add_argument("name")
    p.add_argument("url")
    p.add_argument("--preset", default="scraper", choices=["scraper", "chat", "form", "api-first"])
    p.add_argument("--builtin", action="store_true")
    p.add_argument("--from-live", action="store_true")
    p.add_argument("--force", action="store_true")

    p = add("doctor", "run health diagnostics on active session or site")
    p.add_argument("site", nargs="?")
    return ap


def _emit(res: dict, as_text: bool) -> None:
    if as_text:
        if "response" in res and res["response"] is not None:
            print(res["response"])
        elif "text" in res and res["text"] is not None:
            print(res["text"])
        else:
            print(json.dumps(res))
    else:
        print(json.dumps(res, indent=2))


def _stream_delta(val: str, prev: str = "") -> None:
    delta = val[len(prev):] if isinstance(val, str) and isinstance(prev, str) and val.startswith(prev) else val
    if delta:
        print(json.dumps({"event": "delta", "text": delta}), flush=True)


def main(argv: Optional[List[str]] = None) -> int:
    a = build_parser().parse_args(argv)
    try:
        if a.cmd == "serve":
            from .server import serve

            serve(a.host, a.listen, socket_path=a.socket)
            return 0
        if a.cmd == "mcp":
            from .mcp import serve_stdio

            serve_stdio()
            return 0

        box = Box(a.profile, a.port, a.timeout)
        if a.cmd == "gemini":
            if a.sub == "ask":
                prompt = a.prompt if a.prompt is not None else sys.stdin.read()
                res = box.gemini_ask(
                    prompt,
                    files=a.file or None,
                    chat=a.chat,
                    new_chat=a.new,
                    model=a.model,
                    wait=not a.no_wait,
                    timeout=a.wait_timeout,
                    on_delta=_stream_delta if a.stream else None,
                )
                if a.stream:
                    print(json.dumps({"event": "done", **res}), flush=True)
                    return 0
            elif a.sub == "chats":
                res = box.gemini_chats(a.limit)
            elif a.sub == "read":
                res = box.gemini_read(a.chat, a.last)
            elif a.sub == "new":
                res = box.gemini_new()
            elif a.sub == "models":
                res = box.gemini_models()
            elif a.sub == "model":
                res = box.gemini_model(a.name)
            else:
                res = box.gemini_probe()
        elif a.cmd == "auth":
            res = box.export_auth(a.path) if a.auth_op == "export" else box.import_auth(a.path)
        elif a.cmd == "fetch":
            hdrs: dict[str, str] = {}
            for raw_h in a.headers:
                if ":" in raw_h:
                    k, v = raw_h.split(":", 1)
                    hdrs[k.strip()] = v.strip()
            res = box.fetch(
                a.url,
                method=a.method,
                body=a.body,
                headers=hdrs or None,
                mode=a.mode,
                expect_json=a.expect_json,
            )
        elif a.cmd == "extract":
            from pathlib import Path

            spec_raw = a.spec.strip()
            if not spec_raw.startswith("{") and Path(spec_raw).is_file():
                spec_raw = Path(spec_raw).read_text(encoding="utf-8")
            try:
                spec_obj = json.loads(spec_raw)
            except json.JSONDecodeError as e:
                raise BoxError(f"invalid extract spec JSON: {e}", code="invalid_argument", exit_code=1)
            if not isinstance(spec_obj, dict):
                raise BoxError("extract spec must be a JSON object", code="invalid_argument", exit_code=1)
            res = box.extract(spec_obj)
        else:
            res = {
                "start": lambda: box.start(a.profile_name, a.url, a.headless),
                "stop": lambda: box.stop(a.profile_name),
                "status": box.status,
                "info": box.info,
                "tabs": box.tabs,
                "goto": lambda: box.goto(a.url),
                "cookies": lambda: box.cookies(a.reveal, a.urls),
                "storage": lambda: box.storage(a.kind, a.reveal),
                "tokens": lambda: box.tokens(a.url_filter, a.seconds),
                "shot": lambda: box.screenshot(a.out, a.full),
                "upload": lambda: box.upload(a.selector, a.files),
                "clip": lambda: box.clipboard(a.op, a.value, a.system),
                "sites": box.sites,
                "inspect": lambda: box.inspect(a.max_nodes, a.max_elements),
                "discover": lambda: box.discover(a.url_filter, a.seconds, a.save),
                "record": lambda: box.record(a.seconds, a.url_filter, a.out, a.max_body_kb),
                "scaffold": lambda: box.scaffold(
                    a.name,
                    a.url,
                    preset=a.preset,
                    builtin=a.builtin,
                    force=a.force,
                    from_live=a.from_live,
                ),
                "doctor": lambda: box.doctor(a.site),
            }[a.cmd]()
        _emit(res, a.text)
        return 0
    except BoxError as e:
        print(json.dumps(e.to_dict()), file=sys.stderr)
        return e.exit_code
