"""GTK task view: drag-and-drop image handling for magic spawns.

Framework-free helpers: translate GTK drop URIs into resolver inputs.
Wire `handle_drop` to the drop signal of task/note/calendar cards.
"""
from __future__ import annotations

from urllib.parse import unquote, urlparse

from cli.magic.spawn_handler import Attachment, AttachmentResolver


def uris_to_inputs(uris: list[str]) -> list[str]:
    """Convert GTK drop URIs to resolver inputs.

    file:// URIs become local paths; http(s) URIs pass through for
    URL fetching; anything else is passed through untouched so the
    resolver can raise a proper AttachmentError.
    """
    out: list[str] = []
    for uri in uris:
        parsed = urlparse(uri)
        if parsed.scheme == "file":
            out.append(unquote(parsed.path))
        else:
            out.append(uri)
    return out


def handle_drop(uris: list[str], resolver: AttachmentResolver | None = None) -> list[Attachment]:
    """Resolve dropped URIs into Attachments for a magic spawn."""
    if not uris:
        return []
    return (resolver or AttachmentResolver()).resolve(uris_to_inputs(uris))
