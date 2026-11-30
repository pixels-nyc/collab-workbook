"""Native GTK4 oversight window for PixOS box threads + :8400 compute (headless-safe).

`collect_oversight_snapshot()` is pure stdlib and fully unit-tested without a
display. The GTK4 `BoxOversightWindow` shell imports `gi` lazily inside
`build_window()` so `import box_oversight_view` never requires GTK.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Optional

_REPO_ROOT = Path(__file__).resolve().parents[3]


def collect_oversight_snapshot(
    *,
    repo_root: Path = _REPO_ROOT,
    thread_db: Optional[Path] = None,
    compute_health: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Headless snapshot: surfaces + box threads + compute, no display needed."""
    from compute.oversight_hub import build_oversight_snapshot
    snap = build_oversight_snapshot(
        repo_root=repo_root, thread_db=thread_db,
        locks_dir=repo_root / "box" / ".nolocks",
        compute_health=compute_health,
    )
    return {
        "schema_version": 1,
        "updated_at": round(time.time(), 1),
        "surface_count": len(snap.get("surfaces", [])),
        "thread_count": len((snap.get("box") or {}).get("threads", [])),
        "compute": snap.get("compute", {}),
        "surfaces": snap.get("surfaces", []),
        "box": snap.get("box", {}),
    }


def build_window(snapshot: Optional[dict[str, Any]] = None):
    """Lazily construct the native GTK4 window (requires display + PyGObject)."""
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk

    snap = snapshot or collect_oversight_snapshot()
    win = Gtk.ApplicationWindow(title="PixOS Box Oversight")
    win.set_default_size(1100, 700)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_margin_top(12)
    box.set_margin_start(12)
    box.set_margin_end(12)
    header = Gtk.Label(label=f"Surfaces: {snap['surface_count']}  ·  Threads: {snap['thread_count']}")
    header.set_xalign(0.0)
    box.append(header)
    view = Gtk.TextView(editable=False, monospace=True)
    view.get_buffer().set_text(json.dumps(
        {"compute": snap.get("compute", {}), "box": snap.get("box", {})},
        indent=2)[:12000])
    scroll = Gtk.ScrolledWindow(vexpand=True)
    scroll.set_child(view)
    box.append(scroll)
    win.set_child(box)
    return win


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    p = argparse.ArgumentParser(description="PixOS native GTK4 box oversight window.")
    p.add_argument("--json", action="store_true", help="Print headless snapshot instead of opening GTK")
    args = p.parse_args(argv)
    if args.json:
        print(json.dumps(collect_oversight_snapshot(), indent=2))
        return 0
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    app = Gtk.Application(application_id="org.pixos.BoxOversight")

    def _on_activate(a):
        w = build_window()
        a.add_window(w)
        w.present()

    app.connect("activate", _on_activate)
    return int(app.run([]) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
