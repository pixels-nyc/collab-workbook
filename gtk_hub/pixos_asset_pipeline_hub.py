#!/usr/bin/env python3
"""pixos_asset_pipeline_hub.py — Native GTK4 PixOS Asset Pipeline Management.

org.pixos.AssetPipeline. 1280x800 dark Gtk.ApplicationWindow with
Gtk.Stack + Gtk.StackSidebar, 5 views: overview, graph, scorer, apps,
notebooks. All gi/GTK4 imports are lazy inside build()/run() so the
module imports cleanly on headless machines. Zero hardcoded app lists
or scoring criteria: dynamic from apps/*/manifest.json +
config/schemas/scoring_rubrics.json.
"""
import argparse
import json
import os
import sys

APP_ID = "org.pixos.AssetPipeline"
TITLE = "PixOS Asset Pipeline Management"
DEFAULT_HUB_BASE = os.environ.get("PIXOS_HUB_URL", "https://bl.tailfb5960.ts.net")
SHORTCUT_TABS = {
    "1": "overview",
    "2": "graph",
    "3": "scorer",
    "4": "apps",
    "5": "notebooks",
}
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
PIXOS_GTK_CSS = b"""
window { background: #0b1120; color: #f1f5f9; font-family: Inter, sans-serif; }
headerbar { background: #0f172a; border-bottom: 1px solid rgba(148,163,184,0.18); }
.pix-card { background: #0f172a; border: 1px solid rgba(148,163,184,0.2); border-radius: 10px; padding: 12px; }
.pix-kpi-card { background: #0f172a; border: 1px solid rgba(148,163,184,0.22); border-radius: 12px; padding: 12px 14px; }
.pix-kpi-val { font-size: 20px; font-weight: 700; color: #f8fafc; }
.pix-kpi-label { font-size: 11px; color: #94a3b8; }
.pix-muted { font-size: 11px; color: #94a3b8; }
.pix-accent { background: rgba(56,189,248,0.18); color: #38bdf8; border: 1px solid rgba(56,189,248,0.45); border-radius: 8px; }
.pix-ok { color: #22c55e; font-weight: 600; }
.pix-warn { color: #f59e0b; font-weight: 600; }
.pix-err { color: #ef4444; font-weight: 600; }
.pix-toast { background: #1e293b; border: 1px solid rgba(56,189,248,0.45); border-radius: 999px; padding: 6px 14px; color: #f8fafc; }
"""

FALLBACK_CRITERIA = ["explicit", "realistic", "kinetically-correct",
                     "anatomically-correct", "correct-style",
                     "correct-subject", "IP-present", "IP-not-present",
                     "text-legible"]
FALLBACK_EXCLUSIVE = [["IP-present", "IP-not-present"],
                      ["explicit", "sfw"]]

TABS = ("overview", "graph", "scorer", "apps", "notebooks")


def _repo_root():
    here = os.path.abspath(__file__)
    for _ in range(6):
        here = os.path.dirname(here)
        if os.path.isdir(os.path.join(here, "config", "schemas")):
            return here
        if os.path.basename(here) in ("", "/"):
            break
    return os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))


def load_scoring_criteria():
    """(criteria, exclusive_pairs): dynamic rubrics with safe fallback."""
    path = os.path.join(_repo_root(), "config", "schemas",
                        "scoring_rubrics.json")
    try:
        with open(path) as f:
            data = json.load(f)
        crit = list(data.get("visual_criteria") or FALLBACK_CRITERIA)
        excl = [tuple(p) for p in
                data.get("mutually_exclusive", FALLBACK_EXCLUSIVE)]
        return crit, excl
    except Exception:
        return list(FALLBACK_CRITERIA), [tuple(p) for p in FALLBACK_EXCLUSIVE]


def toggle_criteria(selected, key, exclusive_pairs=None):
    """Toggle with mutual exclusion; returns new sorted list (pure helper)."""
    if exclusive_pairs is None:
        _, exclusive_pairs = load_scoring_criteria()
    sel = set(selected)
    if key in sel:
        sel.discard(key)
    else:
        sel.add(key)
        for pair in exclusive_pairs:
            if key in pair:
                sel.difference_update(set(pair) - {key})
    return sorted(sel)


def load_app_manifests():
    """All apps/*/manifest.json (dynamic, no hardcoding)."""
    out = []
    apps_dir = os.path.join(_repo_root(), "apps")
    if not os.path.isdir(apps_dir):
        return out
    for app in sorted(os.listdir(apps_dir)):
        mp = os.path.join(apps_dir, app, "manifest.json")
        if os.path.isfile(mp):
            try:
                with open(mp) as f:
                    out.append({"id": app, **json.load(f)})
            except Exception:
                pass
    return out


def load_portal_snapshot():
    """Load unified portal apps + fleet nodes from compute.portal_registry (headless-safe)."""
    cli_src = os.path.join(_repo_root(), "cli", "src")
    if os.path.isdir(cli_src) and cli_src not in sys.path:
        sys.path.insert(0, cli_src)
    apps, nodes = [], []
    try:
        from compute import portal_registry
        raw_apps = portal_registry.list_portal_apps()
        apps = raw_apps.get("apps", []) if isinstance(raw_apps, dict) else list(raw_apps)
        if hasattr(portal_registry, "list_fleet_nodes"):
            raw_fleet = portal_registry.list_fleet_nodes()
            nodes = raw_fleet.get("nodes", []) if isinstance(raw_fleet, dict) else list(raw_fleet)
    except Exception:
        apps = load_app_manifests()
    return {"apps": apps, "nodes": nodes}


def format_app_row(app):
    """Format both legacy binary manifests and new agentic portal manifests cleanly."""
    app_id = app.get("id", "unknown")
    name = app.get("name") or app_id
    portal = app.get("portal") if isinstance(app.get("portal"), dict) else {}
    role = app.get("role") or portal.get("role") or app.get("ai_type") or "app"
    surface = app.get("launch_mode") or portal.get("launch_mode") or app.get("surface") or ""
    caps = app.get("capabilities") or app.get("operations") or []
    bins = app.get("binaries") or []
    detail_parts = [p for p in (role, surface, ", ".join(bins[:3])) if p]
    caps_str = ", ".join(str(c) for c in caps[:4])
    url = app.get("url") or ""
    return {
        "id": app_id,
        "role": str(role).lower(),
        "title": f"{name} ({app_id})" if name != app_id else app_id,
        "subtitle": " · ".join(detail_parts) + (f" [{caps_str}]" if caps_str else ""),
        "url": url,
        "is_primary": app_id == "nod" or str(role).lower() == "primary_hub",
    }


def build_kpi_metrics(capsule=None, portal_snap=None):
    """Pure KPI card data for Overview (headless-testable)."""
    cap = capsule if capsule is not None else read_capsule()
    snap = portal_snap if portal_snap is not None else load_portal_snapshot()
    nodes = snap.get("nodes") or []
    online_nodes = sum(1 for n in nodes if n.get("online"))
    gates = cap.get("pending_gates", cap.get("gates", 0))
    return [
        {"id": "burn", "label": "CU Burn / hr", "value": str(cap.get("burn_per_hr", "—")), "tone": "accent"},
        {"id": "gpus", "label": "Active GPUs", "value": str(cap.get("active_gpus", cap.get("gpus", "—"))), "tone": "ok"},
        {"id": "gates", "label": "Approval Gates", "value": str(gates), "tone": "warn" if gates else "ok"},
        {"id": "fleet", "label": "Online Fleet", "value": f"{online_nodes}/{len(nodes)}" if nodes else "bl (live)", "tone": "ok"},
    ]


def filter_apps(apps, query="", role_filter="all"):
    """Filter raw or formatted app manifests by search query and role (pure helper)."""
    q = (query or "").strip().lower()
    rf = (role_filter or "all").strip().lower()
    out = []
    for raw in apps:
        row = raw if "subtitle" in raw else format_app_row(raw)
        role_val = row.get("role") or ("primary_hub" if row.get("is_primary") else "app")
        if rf != "all" and role_val != rf:
            continue
        hay = f"{row['id']} {row['title']} {row['subtitle']}".lower()
        if q and q not in hay:
            continue
        out.append(row)
    return out


def scan_media_inbox(media_dir=None, limit=12):
    """Return newest image paths from ~/pixos/media/ (headless-safe)."""
    root = media_dir or os.path.join(_repo_root(), "media")
    if not os.path.isdir(root):
        return []
    found = []
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            if fn.lower().endswith(IMAGE_EXTS):
                full = os.path.join(dirpath, fn)
                try:
                    found.append((os.path.getmtime(full), full))
                except OSError:
                    pass
    found.sort(reverse=True)
    return [p for _, p in found[:limit]]


def load_oversight_summary():
    """Optional live box threads + :8400 summary from gtk_views/box_oversight_view.py."""
    try:
        from gtk_views.box_oversight_view import collect_oversight_snapshot
        return collect_oversight_snapshot()
    except Exception:
        return {}


def list_flow_templates():
    """pipelines/flows/*.json names (dynamic)."""
    d = os.path.join(_repo_root(), "pipelines", "flows")
    if not os.path.isdir(d):
        return []
    return sorted(fn[:-5] for fn in os.listdir(d) if fn.endswith(".json"))


def capsule_path():
    base = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
    return os.path.join(base, "pixos", "studio-capsule.json")


def read_capsule():
    try:
        with open(capsule_path()) as f:
            return json.load(f)
    except Exception:
        return {}


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="pixos-asset-pipeline-hub")
    p.add_argument("--tab", default="overview", choices=TABS)
    return p.parse_args(argv)


def build(initial_tab="overview"):
    """Build the GTK4 window (lazy gi import; needs a display)."""
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gio", "2.0")
    from gi.repository import Gtk, Gdk, Gio, GLib  # noqa

    css = Gtk.CssProvider()
    css.load_from_data(PIXOS_GTK_CSS)
    display = Gdk.Display.get_default()
    if display is not None:
        Gtk.StyleContext.add_provider_for_display(
            display, css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    win = Gtk.ApplicationWindow()
    win.set_title(TITLE)
    win.set_default_size(1280, 800)

    header = Gtk.HeaderBar()
    header.set_title_widget(Gtk.Label(label=TITLE))
    open_nod = Gtk.Button(label="Nod Hub ↗")
    open_nod.add_css_class("pix-accent")
    open_nod.connect("clicked", lambda _b: _open_url(f"{DEFAULT_HUB_BASE}/api/portal/open/nod"))
    open_pwa = Gtk.Button(label="Web /pwa ↗")
    open_pwa.connect("clicked", lambda _b: _open_url(f"{DEFAULT_HUB_BASE}/"))
    open_tui = Gtk.Button(label="Open TUI")
    open_tui.connect("clicked", lambda _b: _open_tui())
    header.pack_start(open_nod)
    header.pack_start(open_pwa)
    header.pack_end(open_tui)
    win.set_titlebar(header)

    stack = Gtk.Stack()
    stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
    sidebar = Gtk.StackSidebar()
    sidebar.set_stack(stack)

    overlay = Gtk.Overlay()
    toast_rev = Gtk.Revealer()
    toast_rev.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
    toast_rev.set_halign(Gtk.Align.CENTER)
    toast_rev.set_valign(Gtk.Align.END)
    toast_rev.set_margin_bottom(16)
    toast_lbl = Gtk.Label(label="")
    toast_lbl.add_css_class("pix-toast")
    toast_rev.set_child(toast_lbl)
    toast_state = {"timer": 0}

    def show_toast(msg):
        toast_lbl.set_label(str(msg))
        toast_rev.set_reveal_child(True)
        if toast_state["timer"]:
            GLib.source_remove(toast_state["timer"])
        toast_state["timer"] = GLib.timeout_add_seconds(
            3, lambda: (toast_rev.set_reveal_child(False), toast_state.__setitem__("timer", 0), False)[-1]
        )

    split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    split.set_start_child(sidebar)
    split.set_end_child(stack)
    split.set_position(220)
    overlay.set_child(split)
    overlay.add_overlay(toast_rev)
    win.set_child(overlay)

    overview_page, refresh_overview = _page_overview(Gtk, Gio, GLib, show_toast)
    apps_page, focus_apps_search = _page_apps(Gtk, show_toast)
    pages = {
        "overview": overview_page,
        "graph": _page_graph(Gtk),
        "scorer": _page_scorer(Gtk, show_toast),
        "apps": apps_page,
        "notebooks": _page_notebooks(Gtk, show_toast),
    }
    for name, widget in pages.items():
        stack.add_titled(widget, name, name.capitalize())
    stack.set_visible_child_name(initial_tab if initial_tab in pages
                                 else "overview")

    key_ctl = Gtk.EventControllerKey()

    def _on_key(_ctl, keyval, _keycode, state):
        if not (state & Gdk.ModifierType.CONTROL_MASK):
            return False
        ch = Gdk.keyval_name(keyval) or ""
        low = ch.lower()
        if low in SHORTCUT_TABS:
            stack.set_visible_child_name(SHORTCUT_TABS[low])
            return True
        if low == "k":
            stack.set_visible_child_name("apps")
            focus_apps_search()
            return True
        if low == "r":
            refresh_overview()
            show_toast("Telemetry refreshed")
            return True
        if low == "n":
            _open_url(f"{DEFAULT_HUB_BASE}/api/portal/open/nod")
            return True
        return False

    key_ctl.connect("key-pressed", _on_key)
    win.add_controller(key_ctl)
    return win


def _open_tui():
    import subprocess
    try:
        subprocess.Popen(["pixos-studio", "tui"])
    except Exception:
        pass


def _open_url(url):
    import subprocess
    try:
        subprocess.Popen(["xdg-open", url])
    except Exception:
        pass


def _page_overview(Gtk, Gio, GLib, show_toast):
    scroller = Gtk.ScrolledWindow()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.set_margin_top(16)
    box.set_margin_start(16)
    box.set_margin_end(16)
    box.set_margin_bottom(16)

    top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    title_lbl = Gtk.Label(label="Mission Control", xalign=0)
    title_lbl.set_hexpand(True)
    refresh_btn = Gtk.Button(label="Refresh (Ctrl+R)")
    top_row.append(title_lbl)
    top_row.append(refresh_btn)
    box.append(top_row)

    kpi_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    kpi_row.set_homogeneous(True)
    kpi_labels = {}
    for k in build_kpi_metrics():
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class("pix-kpi-card")
        lbl = Gtk.Label(label=k["label"], xalign=0)
        lbl.add_css_class("pix-kpi-label")
        val = Gtk.Label(label=k["value"], xalign=0)
        val.add_css_class("pix-kpi-val")
        card.append(lbl)
        card.append(val)
        kpi_row.append(card)
        kpi_labels[k["id"]] = val
    box.append(kpi_row)

    oversight_lbl = Gtk.Label(label="", xalign=0)
    oversight_lbl.add_css_class("pix-muted")
    box.append(oversight_lbl)

    fleet_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    fleet_box.add_css_class("pix-card")
    box.append(fleet_box)

    cap_lbl = Gtk.Label(label=f"capsule: {capsule_path()}", xalign=0)
    cap_lbl.add_css_class("pix-muted")
    box.append(cap_lbl)

    def _clear_box(container):
        child = container.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            container.remove(child)
            child = nxt

    def _refresh():
        snap = load_portal_snapshot()
        for k in build_kpi_metrics(portal_snap=snap):
            if k["id"] in kpi_labels:
                kpi_labels[k["id"]].set_label(k["value"])
        ov = load_oversight_summary()
        if ov:
            oversight_lbl.set_label(
                f"Oversight: {ov.get('thread_count', 0)} box threads · "
                f"{ov.get('surface_count', 0)} surfaces"
            )
        else:
            oversight_lbl.set_label("Oversight: standalone mode")

        _clear_box(fleet_box)
        fleet_box.append(Gtk.Label(label="Decentralized Fleet & Primary Hub", xalign=0))
        nodes = snap.get("nodes") or []
        if nodes:
            for n in nodes[:6]:
                status = "ONLINE" if n.get("online") else "SLEEPING"
                tag = " · ALWAYS-ON" if n.get("always_on") else ""
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                nlbl = Gtk.Label(label=f"{n.get('host')} ({status}{tag}) — {n.get('dns')}", xalign=0)
                nlbl.set_hexpand(True)
                row.append(nlbl)
                pwa_u = (n.get("urls") or {}).get("pwa")
                if pwa_u:
                    btn = Gtk.Button(label="Open /pwa ↗")
                    btn.connect("clicked", lambda _b, u=pwa_u: _open_url(u))
                    row.append(btn)
                fleet_box.append(row)
        else:
            fleet_box.append(Gtk.Label(label=f"Primary Hub: {DEFAULT_HUB_BASE}/api/portal/open/nod", xalign=0))
        return True

    refresh_btn.connect("clicked", lambda _b: (_refresh(), show_toast("Telemetry refreshed")))
    _refresh()

    try:
        mon = Gio.File.new_for_path(capsule_path()).monitor_file(Gio.FileMonitorFlags.NONE, None)
        mon.connect("changed", lambda *_a: _refresh())
        box._capsule_monitor = mon  # prevent GC
    except Exception:
        pass
    GLib.timeout_add_seconds(15, _refresh)

    scroller.set_child(box)
    return scroller, _refresh


def _page_graph(Gtk):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_margin_top(16)
    box.set_margin_start(16)
    box.set_margin_end(16)
    try:
        from gtk.views.hf_model_graph_view import HFModelGraphWidget
        box.append(HFModelGraphWidget())
    except Exception:
        box.append(Gtk.Label(
            label="Model graph unavailable "
                  "(hf_model_graph.json not synced yet)", xalign=0))
    return box


def _page_scorer(Gtk, show_toast):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.set_margin_top(16)
    box.set_margin_start(16)
    box.set_margin_end(16)
    criteria, excl = load_scoring_criteria()
    flow = Gtk.FlowBox()
    flow.set_selection_mode(Gtk.SelectionMode.NONE)
    flow.set_max_children_per_line(4)
    chips = {}
    state = {"selected": [], "syncing": False, "asset": "manual"}

    def _on_toggle(_btn, key):
        if state["syncing"]:
            return
        state["syncing"] = True
        try:
            nxt = toggle_criteria(state["selected"], key, excl)
            state["selected"] = nxt
            for k, w in chips.items():
                w.set_active(k in nxt)
        finally:
            state["syncing"] = False

    for crit in criteria:
        chip = Gtk.ToggleButton(label=f"[{crit}]")
        chip.connect("toggled", _on_toggle, crit)
        chips[crit] = chip
        flow.append(chip)
    box.append(Gtk.Label(label=f"Scorer — {len(criteria)} criteria", xalign=0))
    box.append(flow)

    asset_lbl = Gtk.Label(label="Selected asset: manual", xalign=0)
    asset_lbl.add_css_class("pix-muted")
    box.append(asset_lbl)

    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    spin = Gtk.SpinButton.new_with_range(1, 5, 1)
    notes = Gtk.Entry()
    notes.set_hexpand(True)
    notes.set_placeholder_text("notes (optional)")
    save = Gtk.Button(label="Save Score")
    save.add_css_class("pix-accent")

    def _do_save(_b):
        rating = spin.get_value_as_int()
        ok, msg = _save_score(rating, notes.get_text(), state["selected"], state["asset"])
        show_toast(msg if ok else f"Score save failed: {msg}")

    save.connect("clicked", _do_save)
    for wdg in (Gtk.Label(label="Rating:"), spin, notes, save):
        row.append(wdg)
    box.append(row)

    media_paths = scan_media_inbox()
    if media_paths:
        strip_scroll = Gtk.ScrolledWindow()
        strip_scroll.set_min_content_height(145)
        strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        for mp in media_paths:
            pic = Gtk.Picture.new_for_filename(mp)
            pic.set_size_request(160, 120)
            btn = Gtk.Button()
            btn.set_child(pic)
            btn.set_tooltip_text(os.path.basename(mp))
            btn.connect("clicked", lambda _b, p=mp: (
                state.__setitem__("asset", os.path.basename(p)),
                asset_lbl.set_label(f"Selected asset: {os.path.basename(p)}"),
            ))
            strip.append(btn)
        strip_scroll.set_child(strip)
        box.append(strip_scroll)
    else:
        empty = Gtk.Label(label="No images found in ~/pixos/media/ yet.", xalign=0)
        empty.add_css_class("pix-muted")
        box.append(empty)
    return box


def _save_score(rating, notes, selected=None, asset="manual"):
    try:
        from compute.eval_tracker import record_eval_outcome
    except ImportError:
        try:
            from eval_tracker import record_eval_outcome  # noqa
        except ImportError:
            return False, "eval_tracker unavailable"
    import sqlite3
    con = sqlite3.connect(os.environ.get("PIXOS_CATALOG_DB", ":memory:"))
    tag_note = f"{notes} tags={','.join(selected or [])}".strip()
    try:
        record_eval_outcome(con, asset or "manual", "hub-scorer", "pass",
                            user_rating=int(rating), user_notes=tag_note)
        con.commit()
        return True, f"Saved {int(rating)}★ for {asset} ({len(selected or [])} tags)"
    except Exception as exc:
        return False, str(exc)
    finally:
        con.close()


def _page_apps(Gtk, show_toast):
    scroller = Gtk.ScrolledWindow()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.set_margin_top(16)
    box.set_margin_start(16)
    box.set_margin_end(16)
    box.set_margin_bottom(16)

    filter_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    search = Gtk.SearchEntry()
    search.set_hexpand(True)
    search.set_placeholder_text("Filter Nod, helpers, capabilities… (Ctrl+K)")
    filter_bar.append(search)

    state = {"role": "all"}
    role_btns = {}
    for rf, label in (("all", "All"), ("primary_hub", "Hub"), ("agent_ui", "Agent UI"), ("runtime", "Runtime")):
        tb = Gtk.ToggleButton(label=label)
        tb.set_active(rf == "all")
        role_btns[rf] = tb
        filter_bar.append(tb)
    box.append(filter_bar)

    apps_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.append(apps_container)

    snap = load_portal_snapshot()
    raw_apps = snap.get("apps") or load_app_manifests()

    def _render_apps():
        child = apps_container.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            apps_container.remove(child)
            child = nxt
        for info in filter_apps(raw_apps, search.get_text(), state["role"]):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row.add_css_class("pix-card")
            text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text_col.set_hexpand(True)
            text_col.append(Gtk.Label(label=info["title"], xalign=0))
            sub = Gtk.Label(label=info["subtitle"], xalign=0)
            sub.add_css_class("pix-muted")
            text_col.append(sub)
            row.append(text_col)
            if info["url"] or info["is_primary"]:
                target = f"{DEFAULT_HUB_BASE}/api/portal/open/{info['id']}"
                btn = Gtk.Button(label="Open ↗")
                if info["is_primary"]:
                    btn.add_css_class("pix-accent")
                btn.connect("clicked", lambda _b, u=target: _open_url(u))
                row.append(btn)
            apps_container.append(row)

    def _set_role(_btn, rf):
        if not role_btns[rf].get_active():
            return
        state["role"] = rf
        for k, b in role_btns.items():
            if k != rf:
                b.set_active(False)
        _render_apps()

    for rf, tb in role_btns.items():
        tb.connect("toggled", _set_role, rf)
    search.connect("search-changed", lambda _e: _render_apps())
    _render_apps()

    for flow in list_flow_templates():
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.add_css_class("pix-card")
        flbl = Gtk.Label(label=f"flow: {flow}", xalign=0)
        flbl.set_hexpand(True)
        status_lbl = Gtk.Label(label="", xalign=0)
        btn = Gtk.Button(label="Validate (0 CU)")

        def _do_val(_b, f=flow, sl=status_lbl):
            ok, msg = _validate_flow(f)
            sl.set_label("✓ Valid" if ok else f"✗ {msg}")
            sl.remove_css_class("pix-ok")
            sl.remove_css_class("pix-err")
            sl.add_css_class("pix-ok" if ok else "pix-err")
            show_toast(f"{f}: {'valid ✓' if ok else msg}")

        btn.connect("clicked", _do_val)
        row.append(flbl)
        row.append(status_lbl)
        row.append(btn)
        box.append(row)

    scroller.set_child(box)
    return scroller, lambda: search.grab_focus()


def _validate_flow(flow):
    try:
        from colab.scaffold import validate_workflow
    except ImportError:
        return False, "scaffold unavailable"
    try:
        validate_workflow(flow)
        return True, "valid"
    except Exception as exc:
        return False, str(exc)


def _page_notebooks(Gtk, show_toast):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    box.set_margin_top(16)
    box.set_margin_start(16)
    box.set_margin_end(16)
    box.append(Gtk.Label(label="Scaffold on-demand or batch .ipynb", xalign=0))
    for mode in ("on-demand", "batch"):
        btn = Gtk.Button(label=f"Scaffold {mode} notebook")
        btn.connect("clicked", lambda _b, m=mode: show_toast(_scaffold_nb(m)[1]))
        box.append(btn)
    return box


def _scaffold_nb(mode):
    try:
        from compute.notebook_kit import scaffold_notebook
    except ImportError:
        try:
            from notebook_kit import scaffold_notebook  # noqa
        except ImportError:
            return False, "notebook_kit unavailable"
    try:
        scaffold_notebook("manual", mode=mode)
        return True, f"Scaffolded {mode} notebook ✓"
    except Exception as exc:
        return False, f"Scaffold failed: {exc}"


def run(argv=None):
    args = parse_args(argv)
    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk
    app = Gtk.Application(application_id=APP_ID)

    def _activate(a):
        win = build(args.tab)
        win.set_application(a)
        win.present()

    app.connect("activate", _activate)
    return app.run([])


def main(argv=None):
    return run(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
