"""Native GTK4 oversight window for PixOS box threads + :8400 compute (headless-safe).

`collect_oversight_snapshot()` is pure stdlib and fully unit-tested without a
display. The GTK4 `BoxOversightWindow` shell imports `gi` lazily inside
`build_window()` so `import box_oversight_view` never requires GTK.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_HUB_BASE = os.environ.get("PIXOS_HUB_URL", "https://bl.tailfb5960.ts.net")

OVERSIGHT_CSS = b"""
window.pix-oversight { background: #0b1120; color: #f1f5f9; font-family: Inter, sans-serif; }
headerbar { background: #0f172a; border-bottom: 1px solid rgba(148,163,184,0.18); }
.pix-card { background: #0f172a; border: 1px solid rgba(148,163,184,0.2); border-radius: 10px; padding: 12px; }
.pix-kpi-val { font-size: 20px; font-weight: 700; color: #f8fafc; }
.pix-muted { font-size: 11px; color: #94a3b8; }
.pix-accent { background: rgba(56,189,248,0.18); color: #38bdf8; border: 1px solid rgba(56,189,248,0.45); border-radius: 8px; }
"""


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


def summarize_oversight_cards(snap: dict[str, Any]) -> dict[str, Any]:
    """Pure UI summary helper for KPI cards and thread rows (headless-testable)."""
    comp = snap.get("compute") or {}
    comp_ok = bool(comp.get("ok") or comp.get("healthy") or comp.get("status") == "ok")
    threads = (snap.get("box") or {}).get("threads") or []
    return {
        "kpis": [
            {"id": "surfaces", "label": "Surfaces", "value": str(snap.get("surface_count", 0))},
            {"id": "threads", "label": "Box Threads", "value": str(snap.get("thread_count", len(threads)))},
            {"id": "compute", "label": ":8400 Compute", "value": "ONLINE" if comp_ok else str(comp.get("status", "UNKNOWN")).upper()},
        ],
        "threads": [
            {
                "id": str(t.get("id") or t.get("thread_id") or "?"),
                "title": str(t.get("title") or t.get("name") or t.get("id") or "thread"),
                "status": str(t.get("status") or "active"),
            }
            for t in threads[:25]
            if isinstance(t, dict)
        ],
    }


def _open_url(url: str) -> None:
    try:
        subprocess.Popen(["xdg-open", url])
    except Exception:
        pass


def build_window(snapshot: Optional[dict[str, Any]] = None):
    """Lazily construct the native GTK4 window (requires display + PyGObject)."""
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, GLib, Gtk

    css = Gtk.CssProvider()
    css.load_from_data(OVERSIGHT_CSS)
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(
            display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    win = Gtk.ApplicationWindow(title="PixOS Box Oversight")
    win.add_css_class("pix-oversight")
    win.set_default_size(1100, 700)

    hbar = Gtk.HeaderBar()
    hbar.set_title_widget(Gtk.Label(label="PixOS Box Oversight"))
    nod_btn = Gtk.Button(label="Nod Hub ↗")
    nod_btn.add_css_class("pix-accent")
    nod_btn.connect("clicked", lambda _b: _open_url(f"{DEFAULT_HUB_BASE}/api/portal/open/nod"))
    pwa_btn = Gtk.Button(label="Web /pwa ↗")
    pwa_btn.connect("clicked", lambda _b: _open_url(f"{DEFAULT_HUB_BASE}/"))
    refresh_btn = Gtk.Button(label="Refresh (Ctrl+R)")
    hbar.pack_start(nod_btn)
    hbar.pack_start(pwa_btn)
    hbar.pack_end(refresh_btn)
    win.set_titlebar(hbar)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    root.set_margin_top(14)
    root.set_margin_bottom(14)
    root.set_margin_start(14)
    root.set_margin_end(14)

    switcher = Gtk.StackSwitcher()
    stack = Gtk.Stack()
    switcher.set_stack(stack)
    root.append(switcher)
    root.append(stack)

    summary_scroll = Gtk.ScrolledWindow(vexpand=True)
    summary_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    summary_scroll.set_child(summary_box)

    raw_view = Gtk.TextView(editable=False, monospace=True)
    raw_scroll = Gtk.ScrolledWindow(vexpand=True)
    raw_scroll.set_child(raw_view)

    stack.add_titled(summary_scroll, "summary", "Summary")
    stack.add_titled(raw_scroll, "raw", "Raw JSON")

    def _clear(box):
        ch = box.get_first_child()
        while ch is not None:
            nxt = ch.get_next_sibling()
            box.remove(ch)
            ch = nxt

    def _render(cur_snap: dict[str, Any]):
        _clear(summary_box)
        cards = summarize_oversight_cards(cur_snap)
        kpi_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        kpi_row.set_homogeneous(True)
        for k in cards["kpis"]:
            c = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            c.add_css_class("pix-card")
            l1 = Gtk.Label(label=k["label"], xalign=0)
            l1.add_css_class("pix-muted")
            l2 = Gtk.Label(label=k["value"], xalign=0)
            l2.add_css_class("pix-kpi-val")
            c.append(l1)
            c.append(l2)
            kpi_row.append(c)
        summary_box.append(kpi_row)

        threads = cards["threads"]
        if not threads:
            em = Gtk.Label(label="No active box threads.", xalign=0)
            em.add_css_class("pix-muted")
            summary_box.append(em)
        for t in threads:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.add_css_class("pix-card")
            tl = Gtk.Label(label=f"{t['title']} ({t['id']})", xalign=0, hexpand=True)
            sl = Gtk.Label(label=t["status"], xalign=1)
            sl.add_css_class("pix-muted")
            row.append(tl)
            row.append(sl)
            summary_box.append(row)

        raw_view.get_buffer().set_text(json.dumps(
            {"compute": cur_snap.get("compute", {}), "box": cur_snap.get("box", {})},
            indent=2)[:12000])
        return True

    def _refresh():
        try:
            _render(collect_oversight_snapshot())
        except Exception:
            pass
        return True

    refresh_btn.connect("clicked", lambda _b: _refresh())
    _render(snapshot or collect_oversight_snapshot())
    GLib.timeout_add_seconds(10, _refresh)

    key_ctl = Gtk.EventControllerKey()
    key_ctl.connect("key-pressed", lambda _c, kv, _kc, st: (
        (win.close() or True) if kv == Gdk.KEY_Escape
        else (_refresh() and True) if ((st & Gdk.ModifierType.CONTROL_MASK) and (Gdk.keyval_name(kv) or "").lower() == "r")
        else False
    ))
    win.add_controller(key_ctl)

    win.set_child(root)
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
