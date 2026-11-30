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
PIXOS_GTK_CSS = b"""
window { background: #0b1120; color: #f1f5f9; }
headerbar { background: #0f172a; border-bottom: 1px solid rgba(148,163,184,0.18); }
.pix-card { background: #0f172a; border: 1px solid rgba(148,163,184,0.2); border-radius: 10px; padding: 10px; }
.pix-accent { background: rgba(56,189,248,0.18); color: #38bdf8; border: 1px solid rgba(56,189,248,0.45); }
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
        "title": f"{name} ({app_id})" if name != app_id else app_id,
        "subtitle": " · ".join(detail_parts) + (f" [{caps_str}]" if caps_str else ""),
        "url": url,
        "is_primary": app_id == "nod" or role == "primary_hub",
    }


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
    from gi.repository import Gtk, Gdk, Gio  # noqa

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

    split = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    split.set_start_child(sidebar)
    split.set_end_child(stack)
    split.set_position(220)
    win.set_child(split)

    pages = {"overview": _page_overview(Gtk, Gio),
             "graph": _page_graph(Gtk),
             "scorer": _page_scorer(Gtk),
             "apps": _page_apps(Gtk),
             "notebooks": _page_notebooks(Gtk)}
    for name, widget in pages.items():
        stack.add_titled(widget, name, name.capitalize())
    stack.set_visible_child_name(initial_tab if initial_tab in pages
                                 else "overview")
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


def _page_overview(Gtk, Gio):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_margin_top(12)
    box.set_margin_start(12)
    box.set_margin_end(12)
    cap = read_capsule()
    summary = (f"CU burn/hr: {cap.get('burn_per_hr', '—')} · "
               f"GPUs: {cap.get('active_gpus', cap.get('gpus', '—'))} · "
               f"gates: {cap.get('pending_gates', cap.get('gates', '—'))}")
    box.append(Gtk.Label(label=f"Mission Control — {summary}", xalign=0))
    box.append(Gtk.Label(label=f"capsule: {capsule_path()}", xalign=0))

    snap = load_portal_snapshot()
    fleet_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
    fleet_box.add_css_class("pix-card")
    fleet_box.append(Gtk.Label(label="Decentralized Fleet & Primary Hub", xalign=0))
    nodes = snap.get("nodes") or []
    if nodes:
        for n in nodes[:6]:
            status = "ONLINE" if n.get("online") else "SLEEPING"
            tag = " · ALWAYS-ON" if n.get("always_on") else ""
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            row.append(Gtk.Label(label=f"{n.get('host')} ({status}{tag}) — {n.get('dns')}", xalign=0))
            pwa_u = (n.get("urls") or {}).get("pwa")
            if pwa_u:
                btn = Gtk.Button(label="Open /pwa ↗")
                btn.connect("clicked", lambda _b, u=pwa_u: _open_url(u))
                row.append(btn)
            fleet_box.append(row)
    else:
        fleet_box.append(Gtk.Label(label=f"Primary Hub: {DEFAULT_HUB_BASE}/api/portal/open/nod", xalign=0))
    box.append(fleet_box)
    for label, tab in (("Warm Services", "overview"),
                       ("Cold Batch Queues", "overview"),
                       ("Approval Gates", "overview")):
        box.append(Gtk.Label(label=f"• {label} (see TUI for actions)"))
    _ = Gio  # FileMonitor hookup point for live updates
    return box


def _page_graph(Gtk):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    try:
        from gtk.views.hf_model_graph_view import HFModelGraphWidget
        box.append(HFModelGraphWidget())
    except Exception:
        box.append(Gtk.Label(
            label="Model graph unavailable "
                  "(hf_model_graph.json not synced yet)"))
    return box


def _page_scorer(Gtk):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_margin_top(12)
    box.set_margin_start(12)
    box.set_margin_end(12)
    criteria, excl = load_scoring_criteria()
    flow = Gtk.FlowBox()
    flow.set_selection_mode(Gtk.SelectionMode.NONE)
    flow.set_max_children_per_line(4)
    chips = {}
    state = {"selected": [], "syncing": False}

    def _on_toggle(btn, key):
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
    box.append(Gtk.Label(label=f"Scorer — {len(criteria)} criteria"))
    box.append(flow)
    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    spin = Gtk.SpinButton.new_with_range(1, 5, 1)
    notes = Gtk.Entry()
    notes.set_placeholder_text("notes (optional)")
    save = Gtk.Button(label="Save Score")
    save.connect("clicked", lambda _b: _save_score(
        spin.get_value_as_int(), notes.get_text()))
    for wdg in (Gtk.Label(label="Rating:"), spin, notes, save):
        row.append(wdg)
    box.append(row)
    gallery = Gtk.Label(label="Media gallery: ~/pixos/media/* "
                              "(thumbnails via Gtk.Picture at runtime)")
    box.append(gallery)
    return box


def _save_score(rating, notes):
    try:
        from compute.eval_tracker import record_eval_outcome
    except ImportError:
        try:
            from eval_tracker import record_eval_outcome  # noqa
        except ImportError:
            return
    import sqlite3
    con = sqlite3.connect(os.environ.get("PIXOS_CATALOG_DB", ":memory:"))
    try:
        record_eval_outcome(con, "manual", "hub-scorer", "pass",
                            user_rating=int(rating), user_notes=notes)
        con.commit()
    except Exception:
        pass
    finally:
        con.close()


def _page_apps(Gtk):
    scroller = Gtk.ScrolledWindow()
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_margin_top(12)
    box.set_margin_start(12)
    box.set_margin_end(12)
    snap = load_portal_snapshot()
    apps = snap.get("apps") or load_app_manifests()
    for app in apps:
        info = format_app_row(app)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        row.add_css_class("pix-card")
        text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_col.set_hexpand(True)
        text_col.append(Gtk.Label(label=info["title"], xalign=0))
        text_col.append(Gtk.Label(label=info["subtitle"], xalign=0))
        row.append(text_col)
        if info["url"] or info["is_primary"]:
            target = f"{DEFAULT_HUB_BASE}/api/portal/open/{info['id']}"
            btn = Gtk.Button(label="Open ↗")
            if info["is_primary"]:
                btn.add_css_class("pix-accent")
            btn.connect("clicked", lambda _b, u=target: _open_url(u))
            row.append(btn)
        box.append(row)
    for flow in list_flow_templates():
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.append(Gtk.Label(label=f"flow: {flow}", xalign=0))
        btn = Gtk.Button(label="Validate (0 CU)")
        btn.connect("clicked", lambda _b, f=flow: _validate_flow(f))
        row.append(btn)
        box.append(row)
    scroller.set_child(box)
    return scroller


def _validate_flow(flow):
    try:
        from colab.scaffold import validate_workflow
    except ImportError:
        return
    try:
        validate_workflow(flow)
    except Exception:
        pass


def _page_notebooks(Gtk):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.append(Gtk.Label(label="Scaffold on-demand or batch .ipynb"))
    for mode in ("on-demand", "batch"):
        btn = Gtk.Button(label=f"Scaffold {mode} notebook")
        btn.connect("clicked", lambda _b, m=mode: _scaffold_nb(m))
        box.append(btn)
    return box


def _scaffold_nb(mode):
    try:
        from compute.notebook_kit import scaffold_notebook
    except ImportError:
        try:
            from notebook_kit import scaffold_notebook  # noqa
        except ImportError:
            return
    try:
        scaffold_notebook("manual", mode=mode)
    except Exception:
        pass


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
