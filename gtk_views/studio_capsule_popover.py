#!/usr/bin/env python3
"""Native GTK4 quick-action drawer for the pixelbar studio capsule (no WebKit)."""
import json
import os
import shutil
import subprocess
import sys

SNAPSHOT_ENV = "STUDIO_CAPSULE_SNAPSHOT"
DEFAULT_HUB_BASE = os.environ.get("PIXOS_HUB_URL", "https://bl.tailfb5960.ts.net")

POPOVER_CSS = """
window.studio-popover { background: #0b1120; color: #f1f5f9; }
.section-title { font-size: 11px; font-weight: 700; color: #94a3b8; letter-spacing: 0.6px; }
.muted-empty { font-size: 12px; color: #64748b; font-style: italic; }
.card-box { background: #0f172a; border: 1px solid rgba(148,163,184,0.2); border-radius: 10px; padding: 10px; }
.pix-accent { background: rgba(56,189,248,0.18); color: #38bdf8; border: 1px solid rgba(56,189,248,0.45); border-radius: 8px; }
.pill { border-radius: 999px; padding: 2px 10px; font-size: 11px; font-weight: 700; }
.pill-gate { background: #78350f; color: #fde68a; }
.pill-warm { background: #064e3b; color: #6ee7b7; }
.pill-queued { background: #312e81; color: #c7d2fe; }
.pill-idle { background: #1e293b; color: #94a3b8; }
.warn-banner { background: #451a03; color: #fcd34d; border: 1px solid #92400e; border-radius: 6px; padding: 6px 8px; font-size: 11px; }
.toast-bar { background: #1e293b; color: #38bdf8; border-radius: 6px; padding: 5px 8px; font-size: 11px; }
"""


def snapshot_default_path():
    if SNAPSHOT_ENV in os.environ:
        return os.environ[SNAPSHOT_ENV]
    base = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return os.path.join(base, "pixos", "studio-capsule.json")


def load_snapshot(path=None):
    try:
        with open(path or snapshot_default_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _tui_send(payload):
    try:
        from colab.colab_tui import tui_ctl_send
        return tui_ctl_send(payload, timeout=0.4)
    except Exception:
        return None


def _tui_feedback(msg, kind="ok"):
    return _tui_send({"cmd": "feedback", "msg": msg, "kind": kind})


def _tui_inject(text):
    return _tui_send({"cmd": "inject", "text": text})


def resolve_terminal_cmd():
    """Pick native Wayland/Arch terminal: $TERMINAL -> foot -> kitty -> alacritty -> fallback."""
    candidates = [os.environ.get("TERMINAL"), "foot", "kitty", "alacritty", "x-terminal-emulator"]
    for exe in candidates:
        if exe and shutil.which(exe):
            return [exe, "-e"] if os.path.basename(exe) != "foot" else [exe]
    return ["foot"]


def approve_gate(job_id):
    from colab.flow import approve_job
    job = approve_job(job_id)
    _tui_feedback(f"Approved gate: {job_id}", kind="ok")
    _refresh_snapshot_disk()
    return job


def inspect_artifact(artifact, waypipe_host=None):
    from colab.comfy import comfy_inspect
    return comfy_inspect(artifact, waypipe_host=waypipe_host or None)


def unpin_service(name):
    from compute.queue_ctl import unpin_service as _unpin
    res = _unpin(name)
    _tui_feedback(f"Unpinned {name}", kind="dim")
    _refresh_snapshot_disk()
    return res


def reap_expired():
    from compute.queue_ctl import reap_expired_services
    res = reap_expired_services(dry_run=False)
    _refresh_snapshot_disk()
    return res


def flush_plan(file_type=None):
    from compute.queue_ctl import flush_queue
    return flush_queue(file_type=file_type, dry_run=True)


def open_service_webui(port, account="default"):
    url = f"http://localhost:{port}"
    cb = os.path.expanduser("~/pixos/desktop/chrome-box/chrome-box")
    if os.path.isfile(cb) and os.access(cb, os.X_OK):
        subprocess.Popen([cb, "open", f"colab_{account}", url])
    elif shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url])
    return url


def open_tui():
    subprocess.Popen(resolve_terminal_cmd() + ["pixos-studio", "tui"])
    return True


def open_model_graph():
    here = os.path.dirname(os.path.abspath(__file__))
    subprocess.Popen([sys.executable, os.path.join(here, "hf_model_graph_view.py")])
    return True


def open_hub_url(path="/api/portal/open/nod"):
    url = f"{DEFAULT_HUB_BASE.rstrip('/')}{path}"
    cb = os.path.expanduser("~/pixos/desktop/chrome-box/chrome-box")
    if os.path.isfile(cb) and os.access(cb, os.X_OK):
        subprocess.Popen([cb, "open", "pixos_hub", url])
    elif shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url])
    return url


def open_asset_hub():
    if shutil.which("pixos-asset-pipeline-hub"):
        subprocess.Popen(["pixos-asset-pipeline-hub"])
        return True
    return False


def resolve_fleet_hosts():
    """Return dynamic Tailscale hosts for Waypipe dropdown, falling back safely."""
    hosts = ["local"]
    try:
        from compute.portal_registry import list_fleet_nodes
        for n in (list_fleet_nodes().get("nodes") or []):
            h = str(n.get("host") or "").strip()
            if h and h not in hosts:
                hosts.append(h)
    except Exception:
        pass
    for fallback in ("bl", "zb", "dell"):
        if fallback not in hosts:
            hosts.append(fallback)
    return hosts


def inject_url(url):
    url = (url or "").strip()
    if not url:
        return False
    _tui_inject(url)
    return True


def _refresh_snapshot_disk():
    try:
        from compute.capsule_state import write_capsule_snapshot
        write_capsule_snapshot()
    except Exception:
        pass


def _manifests():
    try:
        from colab.schema import load_app_manifests
        return load_app_manifests()
    except Exception:
        return {}


def app_available(app_name, _manifests_cache=None):
    manifests = _manifests_cache if _manifests_cache is not None else _manifests()
    m = manifests.get(app_name)
    if not m:
        return True
    bins = [b for b in ([m.get("gui_binary")] + list(m.get("binaries", []))) if b]
    return not bins or any(shutil.which(b) for b in bins)


def launch_strip_app(app_name, waypipe_host=None):
    from colab.scaffold import launch_app
    host = None if (not waypipe_host or waypipe_host == "local") else waypipe_host
    return launch_app(app_name, waypipe_host=host)


class CapsulePopover:
    """Native GTK4 popover with live Gio.FileMonitor auto-refresh & Esc dismiss."""

    def __init__(self, snapshot=None, snapshot_path=None):
        self.snapshot_path = snapshot_path or snapshot_default_path()
        self.state = snapshot if snapshot is not None else load_snapshot(self.snapshot_path)
        self.win = None
        self._body = None
        self._burn_lbl = None
        self._badge_lbl = None
        self._toast_lbl = None
        self._host_dd = None
        self._monitor = None

    def _badge(self):
        counts = self.state.get("counts", {})
        if counts.get("gates"):
            return "GATE", "pill-gate"
        if counts.get("active_gpus"):
            return "WARM", "pill-warm"
        if counts.get("queued"):
            return "QUEUED", "pill-queued"
        return "IDLE", "pill-idle"

    def _set_toast(self, msg):
        if self._toast_lbl is not None:
            self._toast_lbl.set_text(msg)
            self._toast_lbl.set_visible(bool(msg))

    def _selected_host(self):
        if self._host_dd is None:
            return None
        item = self._host_dd.get_selected_item()
        val = item.get_string() if item else "local"
        return None if val == "local" else val

    def _clear_box(self, box):
        child = box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt

    def _rebuild_body(self):
        if self._body is None:
            return
        from gi.repository import Gtk
        self._clear_box(self._body)
        st = self.state
        counts = st.get("counts", {})

        if self._burn_lbl:
            self._burn_lbl.set_text(f"{st.get('burn_cu_hr', 0.0):.1f} CU/h")
        if self._badge_lbl:
            lbl, cls = self._badge()
            self._badge_lbl.set_text(lbl)
            self._badge_lbl.set_css_classes(["pill", cls])

        if st.get("boot_overhead_warn"):
            warn = Gtk.Label(
                label="Small batch queued — pin a warm service or add items to amortize boot.",
                xalign=0, wrap=True)
            warn.add_css_class("warn-banner")
            self._body.append(warn)

        hub_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        hub_card.add_css_class("card-box")
        hl = Gtk.Label(label="PRIMARY HUB & PORTALS", xalign=0)
        hl.add_css_class("section-title")
        hub_card.append(hl)
        hrow = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        nod_b = Gtk.Button(label="Nod Hub ↗", hexpand=True)
        nod_b.add_css_class("pix-accent")
        nod_b.connect("clicked", lambda _b: (open_hub_url("/api/portal/open/nod"), self._set_toast("Opening Nod Hub ↗")))
        pwa_b = Gtk.Button(label="Web /pwa ↗", hexpand=True)
        pwa_b.connect("clicked", lambda _b: (open_hub_url("/"), self._set_toast("Opening /pwa ↗")))
        ahub_b = Gtk.Button(label="Asset Hub")
        ahub_b.connect("clicked", lambda _b: (open_asset_hub(), self._set_toast("Launched Asset Hub")))
        hrow.append(nod_b)
        hrow.append(pwa_b)
        hrow.append(ahub_b)
        hub_card.append(hrow)
        self._body.append(hub_card)

        manifests = _manifests()
        gui_apps = sorted(n for n, m in manifests.items() if m.get("waypipe_gui"))
        if gui_apps:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            card.add_css_class("card-box")
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            t_lbl = Gtk.Label(label="CREATIVE APPS", xalign=0, hexpand=True)
            t_lbl.add_css_class("section-title")
            top.append(t_lbl)
            self._host_dd = Gtk.DropDown.new_from_strings(resolve_fleet_hosts())
            top.append(self._host_dd)
            card.append(top)

            flow = Gtk.FlowBox()
            flow.set_max_children_per_line(3)
            flow.set_selection_mode(Gtk.SelectionMode.NONE)
            flow.set_row_spacing(4)
            flow.set_column_spacing(4)
            for app_name in gui_apps:
                btn = Gtk.Button(label=app_name.replace("_", " ").title())
                btn.set_sensitive(bool(app_available(app_name, manifests)))
                btn.connect("clicked", lambda _b, n=app_name: (
                    launch_strip_app(n, self._selected_host()),
                    self._set_toast(f"Launched {n} ({self._selected_host() or 'local'})"),
                ))
                flow.append(btn)
            card.append(flow)
            self._body.append(card)

        g_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        g_card.add_css_class("card-box")
        gl = Gtk.Label(label=f"APPROVAL GATES ({len(st.get('gates', []))})", xalign=0)
        gl.add_css_class("section-title")
        g_card.append(gl)
        gates = st.get("gates", [])
        if not gates:
            em = Gtk.Label(label="No pending gates", xalign=0)
            em.add_css_class("muted-empty")
            g_card.append(em)
        for g in gates:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.append(Gtk.Label(label=f"{g.get('job_id')} · {g.get('stage_id')}", xalign=0, hexpand=True))
            ap = Gtk.Button(label="Approve")
            ap.add_css_class("suggested-action")
            ap.connect("clicked", lambda _b, j=g.get("job_id"): (
                approve_gate(j), self.refresh(), self._set_toast(f"Approved {j} ✓"),
            ))
            ins = Gtk.Button(label="Inspect")
            ins.connect("clicked", lambda _b, a=g.get("artifact"): (
                inspect_artifact(a, self._selected_host()) if a else None,
            ))
            row.append(ap)
            row.append(ins)
            g_card.append(row)
        self._body.append(g_card)

        s_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        s_card.add_css_class("card-box")
        sl = Gtk.Label(label=f"WARM SERVICES ({len(st.get('services', []))})", xalign=0)
        sl.add_css_class("section-title")
        s_card.append(sl)
        svcs = st.get("services", [])
        if not svcs:
            em = Gtk.Label(label="No pinned warm services (0 CU)", xalign=0)
            em.add_css_class("muted-empty")
            s_card.append(em)
        for s in svcs:
            nm = s.get("session") or s.get("name", "?")
            mode = s.get("mode", "warm")
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.append(Gtk.Label(label=f"{nm} [{mode}]", xalign=0, hexpand=True))
            if s.get("port"):
                op = Gtk.Button(label="Open")
                op.connect("clicked", lambda _b, p=s["port"]: open_service_webui(p))
                row.append(op)
            un = Gtk.Button(label="Unpin")
            un.connect("clicked", lambda _b, n=nm: (
                unpin_service(n), self.refresh(), self._set_toast(f"Unpinned {n}"),
            ))
            row.append(un)
            s_card.append(row)
        reap = Gtk.Button(label="Reap Expired Leases")
        reap.add_css_class("destructive-action")
        reap.connect("clicked", lambda _b: (
            reap_expired(), self.refresh(), self._set_toast("Reaped expired leases"),
        ))
        s_card.append(reap)
        self._body.append(s_card)

        q_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        q_card.add_css_class("card-box")
        ql = Gtk.Label(label=f"COLD BATCH QUEUES ({counts.get('queued', 0)} · ~{st.get('est_batch_cu', 0.0):.1f} CU)", xalign=0)
        ql.add_css_class("section-title")
        q_card.append(ql)
        queues = st.get("queues", {}) or {}
        if not queues:
            em = Gtk.Label(label="Queues empty", xalign=0)
            em.add_css_class("muted-empty")
            q_card.append(em)
        for ft, n in sorted(queues.items()):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.append(Gtk.Label(label=f"{ft} ×{n}", xalign=0, hexpand=True))
            fl = Gtk.Button(label="Flush Plan")
            fl.connect("clicked", lambda _b, t=ft: self._on_flush_plan(t))
            row.append(fl)
            q_card.append(row)
        if counts.get("candidates", 0) > 0:
            cb = Gtk.Button(label=f"🧪 {counts['candidates']} Deep-Test Candidates -> Model Graph")
            cb.connect("clicked", lambda _b: open_model_graph())
            q_card.append(cb)
        self._body.append(q_card)

    def _on_flush_plan(self, file_type):
        try:
            plan = flush_plan(file_type)
            n = plan.get("total_items", len(plan.get("groups", []))) if isinstance(plan, dict) else 0
            self._set_toast(f"Flush plan ({file_type}): {n} item(s) ready")
        except Exception as e:
            self._set_toast(f"Flush plan error: {e}")

    def build(self, app=None):
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, Gio, GLib, Gtk

        css = Gtk.CssProvider()
        css.load_from_data(POPOVER_CSS.encode())
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        win = Gtk.ApplicationWindow(application=app, title="Studio Capsule") if app else Gtk.Window(title="Studio Capsule")
        win.add_css_class("studio-popover")
        win.set_default_size(420, 580)

        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", lambda _c, kv, _kc, _st: (
            win.close() or True) if kv == Gdk.KEY_Escape else False)
        win.add_controller(key_ctrl)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_margin_top(12); root.set_margin_bottom(12)
        root.set_margin_start(12); root.set_margin_end(12)
        win.set_child(root)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._burn_lbl = Gtk.Label(xalign=0, hexpand=True)
        self._badge_lbl = Gtk.Label()
        refresh_b = Gtk.Button(label="Refresh")
        refresh_b.connect("clicked", lambda _b: (_refresh_snapshot_disk(), self.refresh()))
        header.append(self._burn_lbl)
        header.append(self._badge_lbl)
        header.append(refresh_b)
        root.append(header)

        sw = Gtk.ScrolledWindow(vexpand=True)
        sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sw.set_child(self._body)
        root.append(sw)

        self._toast_lbl = Gtk.Label(xalign=0, wrap=True)
        self._toast_lbl.add_css_class("toast-bar")
        self._toast_lbl.set_visible(False)
        root.append(self._toast_lbl)

        foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tui_b = Gtk.Button(label="Open TUI", hexpand=True)
        tui_b.connect("clicked", lambda _b: open_tui())
        graph_b = Gtk.Button(label="Model Graph", hexpand=True)
        graph_b.connect("clicked", lambda _b: open_model_graph())
        foot.append(tui_b)
        foot.append(graph_b)
        root.append(foot)

        entry = Gtk.Entry()
        entry.set_placeholder_text("Paste HF / Civitai URL + Enter to inject into TUI")
        entry.connect("activate", lambda e: (
            inject_url(e.get_text()),
            self._set_toast("Injected URL into TUI ✓" if e.get_text().strip() else ""),
            e.set_text(""),
        ))
        root.append(entry)

        self._rebuild_body()

        try:
            gfile = Gio.File.new_for_path(self.snapshot_path)
            self._monitor = gfile.monitor_file(Gio.FileMonitorFlags.NONE, None)
            self._monitor.connect("changed", lambda *_: GLib.idle_add(self._on_file_changed))
        except Exception:
            pass

        self.win = win
        return win

    def _on_file_changed(self):
        self.refresh()
        return False

    def refresh(self, box=None):
        self.state = load_snapshot(self.snapshot_path)
        self._rebuild_body()
        return self.state

    def run(self):
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk

        app = Gtk.Application(application_id="org.pixos.StudioCapsule")
        app.connect("activate", lambda a: self.build(a).present())
        return app.run(None)


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(prog="studio-capsule-popover")
    p.add_argument("--snapshot", default=None)
    a = p.parse_args(argv)
    pop = CapsulePopover(load_snapshot(a.snapshot) if a.snapshot else None)
    return pop.run()


if __name__ == "__main__":
    raise SystemExit(main())
