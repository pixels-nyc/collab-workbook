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
    gi.require_version("Gio", "2.0")
    from gi.repository import Gtk, Gio  # noqa

    css = Gtk.CssProvider()
    css.load_from_data(b"window { background: #1a1d24; color: #e6e9ef; }")
    display = Gio.Application.get_default
    _ = display  # display-bound provider applied at runtime when available

    win = Gtk.ApplicationWindow(application_id=APP_ID)
    win.set_title(TITLE)
    win.set_default_size(1280, 800)

    header = Gtk.HeaderBar()
    header.set_title_widget(Gtk.Label(label=TITLE))
    open_tui = Gtk.Button(label="Open TUI")
    open_tui.connect("clicked", lambda _b: _open_tui())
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


def _page_overview(Gtk, Gio):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    box.set_margin_top(12)
    box.set_margin_start(12)
    cap = read_capsule()
    summary = (f"CU burn/hr: {cap.get('burn_per_hr', '—')} · "
               f"GPUs: {cap.get('active_gpus', cap.get('gpus', '—'))} · "
               f"gates: {cap.get('pending_gates', cap.get('gates', '—'))}")
    box.append(Gtk.Label(label=f"Mission Control — {summary}"))
    box.append(Gtk.Label(label=f"capsule: {capsule_path()}"))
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
    criteria, _excl = load_scoring_criteria()
    flow = Gtk.FlowBox()
    flow.set_selection_mode(Gtk.SelectionMode.NONE)
    flow.set_max_children_per_line(4)
    for crit in criteria:
        chip = Gtk.ToggleButton(label=f"[{crit}]")
        chip.set_data = getattr(chip, "set_data", None)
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
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    for app in load_app_manifests():
        bins = ", ".join(app.get("binaries", []))
        box.append(Gtk.Label(
            label=f"{app.get('id')}: {bins} "
                  f"[{','.join(app.get('operations', [])[:4])}]"))
    for flow in list_flow_templates():
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.append(Gtk.Label(label=f"flow: {flow}"))
        btn = Gtk.Button(label="Validate (0 CU)")
        btn.connect("clicked", lambda _b, f=flow: _validate_flow(f))
        row.append(btn)
        box.append(row)
    return box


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
