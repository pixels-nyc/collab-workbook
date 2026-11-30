"""Minimal stdio JSON-RPC 2.0 MCP server for /pixos/box."""
from __future__ import annotations

import json
import sys
from typing import Any, Dict, Optional, TextIO

from .. import __version__
from ..api import Box
from ..core.errors import BoxError

PROTOCOL_VERSION = "2024-11-05"

_COMMON_PROPS = {
    "profile": {"type": "string", "description": "chrome-box profile name"},
    "port": {"type": "integer", "description": "explicit CDP port"},
}

TOOLS = [
    {
        "name": "box_status",
        "description": "List active chrome-box CDP sessions and registered site plugins.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "box_info",
        "description": "Get active browser/page target info.",
        "inputSchema": {"type": "object", "properties": dict(_COMMON_PROPS)},
    },
    {
        "name": "box_cookies",
        "description": "List browser cookies (masked unless reveal=true).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "reveal": {"type": "boolean", "default": False},
                "urls": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "box_upload",
        "description": "Attach local files to a file input selector.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "selector": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["selector", "files"],
        },
    },
    {
        "name": "box_clipboard",
        "description": "Read or write the page or PiX OS system clipboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "op": {"type": "string", "enum": ["get", "set"]},
                "text": {"type": "string", "default": ""},
                "system": {"type": "boolean", "default": False},
            },
            "required": ["op"],
        },
    },
    {
        "name": "box_gemini_ask",
        "description": "Send a prompt to gemini.google.com and return the response.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "prompt": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "chat": {"type": "string"},
                "new_chat": {"type": "boolean", "default": False},
                "model": {"type": "string", "description": "Optional Gemini model name/alias to select before sending"},
                "wait": {"type": "boolean", "default": True},
                "timeout": {"type": "number", "default": 120.0},
                "thread_key": {"type": "string", "description": "Stable harness thread key (e.g. pixos:main) for conversation isolation"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "box_gemini_chats",
        "description": "List recent Gemini sidebar chats.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "box_gemini_read",
        "description": "Read turns from the current or specified Gemini chat.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "chat": {"type": "string"},
                "last": {"type": "integer"},
            },
        },
    },
    {
        "name": "box_gemini_probe",
        "description": "Probe live Gemini DOM selectors for drift.",
        "inputSchema": {"type": "object", "properties": dict(_COMMON_PROPS)},
    },
    {
        "name": "box_openrouter_budget",
        "description": "Show OpenRouter key spend vs $ cap (metadata only, never returns secrets).",
        "inputSchema": {"type": "object", "properties": dict(_COMMON_PROPS)},
    },
    {
        "name": "box_gemini_models",
        "description": "List available Gemini models and the currently active model.",
        "inputSchema": {"type": "object", "properties": dict(_COMMON_PROPS)},
    },
    {
        "name": "box_gemini_model",
        "description": "Select a Gemini model by name, substring, or alias (or list models if name is omitted).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "name": {"type": "string"},
            },
        },
    },
    {
        "name": "box_inspect",
        "description": "Inspect live page accessibility tree and suggest ranked SelectorSpecs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "max_nodes": {"type": "integer", "default": 120},
                "max_elements": {"type": "integer", "default": 60},
            },
        },
    },
    {
        "name": "box_discover",
        "description": "Passively discover API endpoints from live browser network traffic.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "url_filter": {"type": "string", "default": ""},
                "seconds": {"type": "number", "default": 10.0},
                "save": {"type": "string"},
            },
        },
    },
    {
        "name": "box_fetch",
        "description": "Fetch a URL via in-page fetch() or direct HTTP with browser cookies.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "url": {"type": "string"},
                "method": {"type": "string", "default": "GET"},
                "body": {},
                "headers": {"type": "object"},
                "mode": {"type": "string", "enum": ["page", "direct"], "default": "page"},
                "expect_json": {"type": "boolean", "default": False},
            },
            "required": ["url"],
        },
    },
    {
        "name": "box_extract",
        "description": "Extract structured items from DOM or JSON using a declarative spec.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "spec": {"type": "object"},
            },
            "required": ["spec"],
        },
    },
    {
        "name": "box_record",
        "description": "Record a sanitized HAR-lite session bundle for offline replay/tests.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "seconds": {"type": "number", "default": 10.0},
                "url_filter": {"type": "string", "default": ""},
                "out": {"type": "string"},
                "max_body_kb": {"type": "integer", "default": 64},
            },
        },
    },
    {
        "name": "box_scaffold",
        "description": "Scaffold a new site plugin (manifest, selectors, driver, hermetic test).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "name": {"type": "string"},
                "url": {"type": "string"},
                "preset": {
                    "type": "string",
                    "enum": ["scraper", "chat", "form", "api-first"],
                    "default": "scraper",
                },
                "builtin": {"type": "boolean", "default": False},
                "force": {"type": "boolean", "default": False},
                "from_live": {"type": "boolean", "default": False},
            },
            "required": ["name", "url"],
        },
    },
    {
        "name": "box_doctor",
        "description": "Run health diagnostics (gate, DOM errors, selector probe, throttle).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_COMMON_PROPS,
                "site": {"type": "string"},
            },
        },
    },
]

_TOOL_MAP = {
    "box_status": "status",
    "box_info": "info",
    "box_cookies": "cookies",
    "box_upload": "upload",
    "box_clipboard": "clipboard",
    "box_gemini_ask": "gemini_ask",
    "box_gemini_chats": "gemini_chats",
    "box_gemini_read": "gemini_read",
    "box_gemini_probe": "gemini_probe",
    "box_openrouter_budget": "openrouter_budget",
    "box_gemini_models": "gemini_models",
    "box_gemini_model": "gemini_model",
    "box_inspect": "inspect",
    "box_discover": "discover",
    "box_fetch": "fetch",
    "box_extract": "extract",
    "box_record": "record",
    "box_scaffold": "scaffold",
    "box_doctor": "doctor",
}


def _call_tool(name: str, args: Dict[str, Any]) -> dict:
    method = _TOOL_MAP.get(name)
    if not method:
        raise BoxError(f"unknown tool: {name}", code="unknown_tool", exit_code=1)
    kwargs = dict(args or {})
    box = Box(
        profile=kwargs.pop("profile", None),
        port=kwargs.pop("port", None),
    )
    return getattr(box, method)(**kwargs)


def handle_request(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Process a single JSON-RPC 2.0 request; returns None for notifications."""
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "box", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tool_name = params.get("name", "")
        arguments = params.get("arguments") or {}
        if tool_name not in _TOOL_MAP:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
            }
        try:
            res = _call_tool(tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res)}],
                    "isError": False,
                },
            }
        except BoxError as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(e.to_dict())}],
                    "isError": True,
                },
            }
        except (TypeError, ValueError) as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": str(e)},
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(stdin: Optional[TextIO] = None, stdout: Optional[TextIO] = None) -> None:
    inp = stdin or sys.stdin
    out = stdout or sys.stdout
    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            resp: Optional[Dict[str, Any]] = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {e}"},
            }
        else:
            resp = handle_request(req)
        if resp is not None:
            out.write(json.dumps(resp) + "\n")
            out.flush()
