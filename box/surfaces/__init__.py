"""Agent and user surfaces for /pixos/box (CLI, HTTP/UDS daemon, MCP server)."""
from __future__ import annotations

from .cli import build_parser, main
from .mcp import handle_request, serve_stdio
from .server import make_handler, serve

__all__ = ["build_parser", "main", "handle_request", "serve_stdio", "make_handler", "serve"]
