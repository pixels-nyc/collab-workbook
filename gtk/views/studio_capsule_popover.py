#!/usr/bin/env python3
"""Native GTK4 quick-action drawer for the studio capsule (no WebKit).

Triggered by clicking the pixelbar studio capsule. Reads the capsule JSON
snapshot ($XDG_RUNTIME_DIR/pixos/studio-capsule.json, written atomically by
cli/src/compute/capsule_state.py) and offers one-click actions:

  Header ......... live CU burn/hr + status badge + Refresh
  Gates .......... Approve (colab.flow.approve_job + tui socket nudge) / Inspect
  Warm services .. Unpin / Reap Expired (queue_ctl.reap_expired_services)
  Cold queues .... per-file-type buckets + Flush Plan (queue_ctl.flush_queue dry-run)
  Footer ......... Open TUI / Model Graph buttons + Inject URL entry box

All heavy imports (Gtk, colab, compute) are lazy inside callbacks so the
module stays import-safe on headless machines and in unit tests.
"""
import json
import os
import subprocess
import sys

SNAPSHOT_ENV = "STUDIO_CAPSULE_SNAPSHOT"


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


def _tui_nudge(text):
    try:
        from colab.colab_tui import tui_ctl_send
    except ImportError:
        return
    try:
        tui_ctl_send({"cmd": "inject", "text": text})
    except Exception:
        pass


def approve_gate(job_id):
    from colab.flow import approve_job
    job = approve_job(job_id)
    _tui_nudge(f"approved {job_id}")
    return job


def inspect_artifact(artifact, waypipe_host=None):
    from colab.comfy import comfy_inspect
    return comfy_inspect(artifact, waypipe_host=waypipe_host)


def unpin_service(name):
    from compute.queue_ctl import unpin_service as _unpin
    return _unpin(name)


def reap_expired():
    from compute.queue_ctl import reap_expired_services
    return reap_expired_services(dry_run=False)


def flush_plan(file_type=None):
    from compute.queue_ctl import flush_queue
    return flush_queue(file_type=file_type, dry_run=True)


def open_tui():
    subprocess.Popen(["x-terminal-emulator", "-e", "pixos-studio", "tui"])
    return True


def open_model_graph():
    here = os.path.dirname(os.path.abspath(__file__))
    subprocess.Popen([sys.executable,
                      os.path.join(here, "hf_model_graph_view.py")])
    return True


def inject_url(url):
    _tui_nudge(url)
    return True


def _manifests():
    try:
        from colab.schema import load_app_manifests
    except ImportError:
        try:
            from cli.src.colab.schema import load_app_manifests
        except ImportError:
            return {}
    try:
        return load_app_manifests()
    except Exception:
        return {}


def app_available(app_name, _manifests_cache=None):
    """True if the app's binary is on PATH (or unknown — leave enabled)."""
    import shutil as _sh
    manifests = _manifests_cache if _manifests_cache is not None else _manifests()
    m = manifests.get(app_name)
    if not m:
        return True
    bins = [m.get("gui_binary")] + list(m.get("binaries", []))
    bins = [b for b in bins if b]
    if not bins:
        return True
    return any(_sh.which(b) for b in bins)


def launch_strip_app(app_name):
    from colab.scaffold import launch_app
    return launch_app(app_name)


class CapsulePopover:
    """GTK4 window; built lazily so import never requires Gtk."""

    def __init__(self, snapshot=None):
        self.state = snapshot if snapshot is not None else load_snapshot()
        self.win = None

    def _badge(self):
        counts = self.state.get("counts", {})
        if counts.get("gates"):
            return "GATE"
        if counts.get("active_gpus"):
            return "WARM"
        return "IDLE"

    def build(self):
        import gi
        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk
        st = self.state
        counts = st.get("counts", {})
        win = Gtk.Window(title="Studio Capsule")
        win.set_default_size(380, 520)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)
        win.set_child(box)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        burn = Gtk.Label(label=f"{st.get('burn_cu_hr', 0.0):.1f} CU/h")
        badge = Gtk.Label(label=self._badge())
        refresh = Gtk.Button(label="Refresh")
        refresh.connect("clicked", lambda _b: self.refresh(box))
        header.append(burn)
        header.append(badge)
        header.append(refresh)
        box.append(header)

        if st.get("boot_overhead_warn"):
            warn = Gtk.Label(
                label="Small batch queued — consider pinning a warm "
                      "service or adding items before flushing.")
            warn.set_wrap(True)
            box.append(warn)

        manifests = _manifests()
        gui_apps = sorted(n for n, m in manifests.items()
                          if m.get("waypipe_gui"))
        if gui_apps:
            strip = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            for app_name in gui_apps:
                btn = Gtk.Button(label=app_name.replace("_", " ").title())
                btn.set_sensitive(bool(app_available(app_name, manifests)))
                btn.connect("clicked", lambda _b, n=app_name:
                            launch_strip_app(n))
                strip.append(btn)
            box.append(strip)

        gates_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        gates_box.append(Gtk.Label(label="Pending Approval Gates"))
        for g in st.get("gates", []):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.append(Gtk.Label(
                label=f"{g.get('job_id')} · {g.get('stage_id')}"))
            ap = Gtk.Button(label="Approve")
            ap.connect("clicked", lambda _b, j=g.get("job_id"):
                       approve_gate(j) or self.refresh(box))
            ins = Gtk.Button(label="Inspect")
            ins.connect("clicked", lambda _b, a=g.get("artifact"):
                        inspect_artifact(a) if a else None)
            row.append(ap)
            row.append(ins)
            gates_box.append(row)
        box.append(gates_box)

        svc_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        svc_box.append(Gtk.Label(label="Warm / Pinned Services"))
        for s in st.get("services", []):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.append(Gtk.Label(label=str(s.get("name", "?"))))
            un = Gtk.Button(label="Unpin")
            un.connect("clicked", lambda _b, n=s.get("name"):
                       unpin_service(n) or self.refresh(box))
            row.append(un)
            svc_box.append(row)
        reap = Gtk.Button(label="Reap Expired")
        reap.connect("clicked", lambda _b: reap_expired() or self.refresh(box))
        svc_box.append(reap)
        box.append(svc_box)

        q_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        q_box.append(Gtk.Label(label="Cold Batch Queues (0 CU)"))
        for ft, n in sorted((st.get("queues", {}) or {}).items()):
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            row.append(Gtk.Label(label=f"{ft} ×{n}"))
            fl = Gtk.Button(label="Flush Plan")
            fl.connect("clicked", lambda _b, t=ft: flush_plan(t))
            row.append(fl)
            q_box.append(row)
        box.append(q_box)

        foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tui_b = Gtk.Button(label="Open TUI")
        tui_b.connect("clicked", lambda _b: open_tui())
        graph_b = Gtk.Button(label="Model Graph")
        graph_b.connect("clicked", lambda _b: open_model_graph())
        foot.append(tui_b)
        foot.append(graph_b)
        box.append(foot)

        entry = Gtk.Entry()
        entry.set_placeholder_text("Paste HF/Civitai URL + Enter to inject")
        entry.connect("activate", lambda e: (inject_url(e.get_text()),
                                             e.set_text("")))
        box.append(entry)
        self.win = win
        return win

    def refresh(self, box=None):
        self.state = load_snapshot()
        return self.state

    def run(self):
        win = self.build()
        win.connect("close-request", lambda _w: False)
        win.present()

        import gi
        from gi.repository import Gtk
        app = Gtk.Application()
        app.connect("activate", lambda _a: app.add_window(win))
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
