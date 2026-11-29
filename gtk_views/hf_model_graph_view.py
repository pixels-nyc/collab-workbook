#!/usr/bin/env python3
"""Native GTK4 + Cairo interactive Hugging Face Model-Type & PixOS Runtime Graph."""
import argparse
import json
import math
import os
import random
import sys
import threading

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CLI_SRC = os.path.join(REPO_ROOT, "cli", "src")
if CLI_SRC not in sys.path:
    sys.path.insert(0, CLI_SRC)

DEFAULT_GRAPH = os.path.join(REPO_ROOT, "config", "schemas", "hf_model_graph.json")

NODE_RGB = {
    "hf_task":   (0.13, 0.83, 0.93),
    "modality":  (0.65, 0.55, 0.98),
    "pixos_app": (0.20, 0.83, 0.60),
    "colab_gpu": (0.98, 0.75, 0.14),
    "exec_mode": (0.98, 0.44, 0.52),
    "data_type": (0.58, 0.64, 0.72),
}
NODE_R = {"modality": 13, "pixos_app": 12, "colab_gpu": 12, "exec_mode": 11, "hf_task": 8, "data_type": 6}


class HFModelGraphWidget(Gtk.Box):
    """Embeddable GTK4 widget: Filter bar + Cairo force graph + PixOS action inspector."""

    def __init__(self, graph_path=DEFAULT_GRAPH):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.graph_path = graph_path
        self.graph = self._load_graph()
        self.nodes = []
        self.edges = []
        self.pos = {}
        self.vel = {}
        self.selected_id = "task:text-to-image"
        self.pan_x, self.pan_y, self.zoom = 0.0, 0.0, 1.0
        self._drag_origin = None
        self._ticks_left = 0

        self._build_ui()
        self._rebuild_subgraph()
        GLib.timeout_add(16, self._on_tick)

    def _load_graph(self):
        if os.path.isfile(self.graph_path):
            with open(self.graph_path) as f:
                return json.load(f)
        return {"nodes": [], "edges": [], "stats": {"hf_tasks": 0}}

    def _build_ui(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_margin_start(10); bar.set_margin_end(10)
        bar.set_margin_top(8); bar.set_margin_bottom(8)

        self.search = Gtk.SearchEntry(placeholder_text="Filter HF tasks or models (Wan, sam3, TRELLIS)...")
        self.search.set_hexpand(True)
        self.search.connect("search-changed", lambda *_: self._rebuild_subgraph())
        bar.append(self.search)

        self.dd_mode = Gtk.DropDown.new_from_strings(["Mode: All", "on-demand", "batch", "both"])
        self.dd_mode.connect("notify::selected", lambda *_: self._rebuild_subgraph())
        bar.append(self.dd_mode)

        self.dd_gpu = Gtk.DropDown.new_from_strings(["GPU: All", "A100", "L4", "T4", "CPU"])
        self.dd_gpu.connect("notify::selected", lambda *_: self._rebuild_subgraph())
        bar.append(self.dd_gpu)

        btn_sync = Gtk.Button(label="Sync Live HF")
        btn_sync.connect("clicked", self._on_sync_clicked)
        bar.append(btn_sync)
        self.append(bar)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_vexpand(True)

        self.canvas = Gtk.DrawingArea()
        self.canvas.set_hexpand(True)
        self.canvas.set_vexpand(True)
        self.canvas.set_draw_func(self._on_draw)

        click = Gtk.GestureClick()
        click.connect("pressed", self._on_click)
        self.canvas.add_controller(click)

        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        self.canvas.add_controller(drag)

        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_scroll)
        self.canvas.add_controller(scroll)

        paned.set_start_child(self.canvas)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        side.set_size_request(340, -1)
        side.set_margin_start(12); side.set_margin_end(12)
        side.set_margin_top(10); side.set_margin_bottom(10)

        self.lbl_title = Gtk.Label(xalign=0)
        self.lbl_title.set_wrap(True)
        side.append(self.lbl_title)

        self.lbl_meta = Gtk.Label(xalign=0)
        self.lbl_meta.set_wrap(True)
        self.lbl_meta.set_selectable(True)
        side.append(self.lbl_meta)

        act_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_pin = Gtk.Button(label="Pin Warm Service")
        self.btn_pin.connect("clicked", self._on_pin_warm)
        act_row.append(self.btn_pin)
        self.btn_queue = Gtk.Button(label="Enqueue Batch (0 CU)")
        self.btn_queue.connect("clicked", self._on_enqueue_batch)
        act_row.append(self.btn_queue)
        side.append(act_row)

        eval_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.btn_mark_pass = Gtk.Button(label="Mark Pass \u26055")
        self.btn_mark_pass.connect("clicked", self._on_mark_pass)
        eval_row.append(self.btn_mark_pass)
        self.btn_flag_fail = Gtk.Button(label="Flag Failure")
        self.btn_flag_fail.connect("clicked", self._on_flag_failure)
        eval_row.append(self.btn_flag_fail)
        side.append(eval_row)

        side.append(Gtk.Label(label="Criteria", xalign=0))
        self.chip_box = Gtk.FlowBox(homogeneous=False, selection_mode=Gtk.SelectionMode.NONE)
        self.chip_box.set_max_children_per_line(4)
        self.chips = {}
        for crit in ("explicit", "realistic", "kinetically-correct",
                     "anatomically-correct", "correct-style", "correct-subject",
                     "text-legible", "IP-present", "IP-not-present"):
            btn = Gtk.ToggleButton(label=f"[{crit}]")
            btn.connect("toggled", self._on_chip_toggled, crit)
            self.chips[crit] = btn
            self.chip_box.append(btn)
        side.append(self.chip_box)

        btn_score = Gtk.Button(label="Save Criteria Score")
        btn_score.connect("clicked", self._on_save_criteria)
        side.append(btn_score)

        self.lbl_caps = Gtk.Label(xalign=0)
        self.lbl_caps.set_wrap(True)
        self.lbl_caps.set_selectable(True)
        side.append(self.lbl_caps)

        sw = Gtk.ScrolledWindow(vexpand=True)
        self.models_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        sw.set_child(self.models_box)
        side.append(sw)

        self.lbl_status = Gtk.Label(label="Ready", xalign=0)
        side.append(self.lbl_status)

        paned.set_end_child(side)
        paned.set_position(820)
        self.append(paned)

    def _rebuild_subgraph(self):
        q = self.search.get_text().strip().lower()
        mode_sel = self.dd_mode.get_selected_item().get_string()
        gpu_sel = self.dd_gpu.get_selected_item().get_string()

        tasks = [n for n in self.graph.get("nodes", []) if n.get("type") == "hf_task"]
        kept_tasks = []
        for t in tasks:
            if mode_sel != "Mode: All" and t.get("exec_mode") != mode_sel:
                continue
            if gpu_sel != "GPU: All" and t.get("colab_gpu") != gpu_sel:
                continue
            if q:
                hay = " ".join([t.get("pipeline_tag", ""), t.get("modality", ""),
                                *(m.get("id", "") for m in t.get("top_models") or [])]).lower()
                if q not in hay:
                    continue
            kept_tasks.append(t)

        tids = {t["id"] for t in kept_tasks}
        self.edges = [e for e in self.graph.get("edges", []) if e["source"] in tids or e["target"] in tids]
        nids = set(tids)
        for e in self.edges:
            nids.add(e["source"]); nids.add(e["target"])
        self.nodes = [n for n in self.graph.get("nodes", []) if n["id"] in nids]

        rng = random.Random(42)
        for n in self.nodes:
            if n["id"] not in self.pos:
                a = rng.uniform(0, 2 * math.pi)
                r = rng.uniform(40, 260)
                self.pos[n["id"]] = [math.cos(a) * r, math.sin(a) * r]
                self.vel[n["id"]] = [0.0, 0.0]
        self._ticks_left = 140
        self.lbl_status.set_text(f"Showing {len(kept_tasks)} / {len(tasks)} HF tasks ({len(self.nodes)} nodes)")
        self._render_inspector()
        self.canvas.queue_draw()

    def _on_tick(self):
        if self._ticks_left <= 0 or not self.nodes:
            return True
        self._ticks_left -= 1
        for i, a in enumerate(self.nodes):
            pa = self.pos[a["id"]]
            va = self.vel[a["id"]]
            va[0] += -pa[0] * 0.008
            va[1] += -pa[1] * 0.008
            for b in self.nodes[i + 1:]:
                pb = self.pos[b["id"]]
                dx, dy = pa[0] - pb[0], pa[1] - pb[1]
                d2 = dx * dx + dy * dy + 25.0
                f = 950.0 / d2
                fx, fy = dx * f * 0.04, dy * f * 0.04
                va[0] += fx; va[1] += fy
                self.vel[b["id"]][0] -= fx; self.vel[b["id"]][1] -= fy
        for e in self.edges:
            pa, pb = self.pos.get(e["source"]), self.pos.get(e["target"])
            if not pa or not pb:
                continue
            dx, dy = pb[0] - pa[0], pb[1] - pa[1]
            dist = math.hypot(dx, dy) or 1.0
            target = 75.0 if e.get("rel") == "contains" else 120.0
            k = (dist - target) * 0.015
            fx, fy = (dx / dist) * k, (dy / dist) * k
            self.vel[e["source"]][0] += fx; self.vel[e["source"]][1] -= fy
            self.vel[e["target"]][0] -= fx; self.vel[e["target"]][1] += fy
        for n in self.nodes:
            v = self.vel[n["id"]]
            v[0] *= 0.82; v[1] *= 0.82
            self.pos[n["id"]][0] += v[0]; self.pos[n["id"]][1] += v[1]
        self.canvas.queue_draw()
        return True

    def _screen_to_world(self, sx, sy):
        w = self.canvas.get_width() or 800
        h = self.canvas.get_height() or 600
        return ((sx - w / 2 - self.pan_x) / self.zoom, (sy - h / 2 - self.pan_y) / self.zoom)

    def _on_draw(self, area, cr, width, height):
        cr.set_source_rgb(0.043, 0.059, 0.090)
        cr.paint()
        cr.translate(width / 2 + self.pan_x, height / 2 + self.pan_y)
        cr.scale(self.zoom, self.zoom)

        adj = {self.selected_id}
        for e in self.edges:
            if e["source"] == self.selected_id:
                adj.add(e["target"])
            elif e["target"] == self.selected_id:
                adj.add(e["source"])

        for e in self.edges:
            pa, pb = self.pos.get(e["source"]), self.pos.get(e["target"])
            if not pa or not pb:
                continue
            hi = (e["source"] == self.selected_id or e["target"] == self.selected_id)
            cr.set_line_width(1.8 if hi else 0.8)
            cr.set_source_rgba(0.20, 0.83, 0.60, 0.85) if hi else cr.set_source_rgba(0.39, 0.45, 0.55, 0.22)
            cr.move_to(pa[0], pa[1]); cr.line_to(pb[0], pb[1]); cr.stroke()

        cr.select_font_face("Sans", 0, 0)
        cr.set_font_size(9.5)
        for n in self.nodes:
            p = self.pos[n["id"]]
            r = NODE_R.get(n["type"], 7)
            rgb = NODE_RGB.get(n["type"], (0.6, 0.6, 0.6))
            alpha = 1.0 if n["id"] in adj else 0.28
            cr.set_source_rgba(rgb[0], rgb[1], rgb[2], alpha)
            cr.arc(p[0], p[1], r, 0, 2 * math.pi); cr.fill()
            if n["id"] == self.selected_id:
                cr.set_source_rgb(1, 1, 1); cr.set_line_width(2.0)
                cr.arc(p[0], p[1], r + 2.5, 0, 2 * math.pi); cr.stroke()
            cr.set_source_rgba(0.85, 0.90, 0.96, alpha)
            cr.move_to(p[0] + r + 3, p[1] + 3)
            cr.show_text(n.get("pipeline_tag") or n.get("label", ""))

    def _on_click(self, _g, _n, sx, sy):
        wx, wy = self._screen_to_world(sx, sy)
        best, best_d = None, 20.0 / max(self.zoom, 0.25)
        for n in self.nodes:
            p = self.pos[n["id"]]
            d = math.hypot(p[0] - wx, p[1] - wy)
            if d < best_d:
                best, best_d = n["id"], d
        if best:
            self.selected_id = best
            self._render_inspector()
            self.canvas.queue_draw()

    def _on_drag_begin(self, _g, _x, _y):
        self._drag_origin = (self.pan_x, self.pan_y)

    def _on_drag_update(self, _g, dx, dy):
        if self._drag_origin:
            self.pan_x = self._drag_origin[0] + dx
            self.pan_y = self._drag_origin[1] + dy
            self.canvas.queue_draw()

    def _on_scroll(self, _ctrl, _dx, dy):
        self.zoom = max(0.3, min(3.5, self.zoom * (0.9 if dy > 0 else 1.1)))
        self.canvas.queue_draw()
        return True

    def _selected_node(self):
        return next((n for n in self.graph.get("nodes", []) if n["id"] == self.selected_id), None)

    def _render_inspector(self):
        n = self._selected_node()
        child = self.models_box.get_first_child()
        while child:
            nxt = child.get_next_sibling()
            self.models_box.remove(child)
            child = nxt
        if not n:
            return
        self.lbl_title.set_markup(f"<b>{GLib.markup_escape_text(n.get('label', ''))}</b>")
        if n.get("type") == "hf_task":
            apps = [e["target"].split(":", 1)[1] for e in self.graph.get("edges", [])
                    if e["source"] == n["id"] and e["rel"] == "feeds_app"]
            self.lbl_meta.set_text(
                f"tag: {n['pipeline_tag']}\n"
                f"GPU: {n.get('colab_gpu')} · runtime: {n.get('runtime')}\n"
                f"mode: {n.get('exec_mode')} · apps: {', '.join(apps)}\n"
                f"in: {', '.join(n.get('input_types', []))} -> out: {', '.join(n.get('output_types', []))}"
            )
            for idx, m in enumerate(n.get("top_models") or [], 1):
                badge = self._eval_badge(m.get("id", ""))
                lbl = Gtk.Label(
                    label=f"#{idx} {m.get('id')} ({m.get('downloads', 0):,} dl · {m.get('license', 'check')}){badge}",
                    xalign=0, wrap=True, selectable=True,
                )
                self.models_box.append(lbl)
        else:
            self.lbl_meta.set_text(f"type: {n.get('type')} · id: {n.get('id')}")

    def _eval_badge(self, model_id):
        """Look up eval_status from catalog.db; empty string when absent."""
        if not model_id:
            return ""
        try:
            from compute.catalog_db import connect_db
            con = connect_db()
            r = con.execute("SELECT eval_status FROM models WHERE id IN (?, ?)",
                            (model_id, f"hf:{model_id}")).fetchone()
            con.close()
            if r and r["eval_status"] and r["eval_status"] != "discovered":
                return f" [{r['eval_status']}]"
        except Exception:
            pass
        return ""

    def _record_quick_eval(self, outcome, rating):
        n = self._selected_node()
        if not n:
            return
        try:
            from compute.catalog_db import connect_db
            from compute.eval_tracker import record_eval_outcome
            con = connect_db()
            top = ((n.get("top_models") or [{}])[0]).get("id", "")
            mid = top if top else n.get("id", "")
            if top and not top.startswith("hf:"):
                mid = f"hf:{top}"
            res = record_eval_outcome(con, mid, "gtk-quick-eval", outcome,
                                      user_rating=rating)
            con.close()
            self.lbl_status.set_text(f"Eval {outcome} -> {res.get('new_status')} ({mid})")
            self._render_inspector()
        except Exception as e:
            self.lbl_status.set_text(f"Eval error: {e}")

    def _on_mark_pass(self, *_):
        self._record_quick_eval("pass", 5)

    def _on_flag_failure(self, *_):
        self._record_quick_eval("fail", 2)

    def _on_chip_toggled(self, btn, crit):
        if not btn.get_active():
            return
        mate = {"IP-present": "IP-not-present", "IP-not-present": "IP-present",
                "explicit": "sfw", "sfw": "explicit"}.get(crit)
        if mate and mate in self.chips and self.chips[mate].get_active():
            self.chips[mate].set_active(False)

    def _on_save_criteria(self, *_):
        tags = [c for c, b in self.chips.items() if b.get_active()]
        if not tags:
            self.lbl_status.set_text("Toggle at least one [criterion] chip first.")
            return
        n = self._selected_node()
        if not n:
            return
        try:
            from compute.catalog_db import connect_db
            from compute.eval_tracker import record_eval_outcome, model_capability_profile
            con = connect_db()
            top = ((n.get("top_models") or [{}])[0]).get("id", "")
            mid = f"hf:{top}" if top and not top.startswith("hf:") else (top or n.get("id", ""))
            res = record_eval_outcome(con, mid, "gtk-criteria", "pass",
                                      criteria_tags=tags,
                                      criteria_scores={c: 5 for c in tags})
            prof = model_capability_profile(con, mid)
            con.close()
            rates = prof.get("capability_rates", {})
            self.lbl_caps.set_text(" ".join(f"{k}:{v:.0%}" for k, v in sorted(rates.items())))
            self.lbl_status.set_text(f"Criteria saved (eval {res['eval_id']}) -> {mid}")
            self._render_inspector()
        except Exception as e:
            self.lbl_status.set_text(f"Criteria error: {e}")

    def _on_pin_warm(self, *_):
        n = self._selected_node()
        if not n or n.get("type") != "hf_task":
            return
        try:
            from compute.queue_ctl import pin_service
            mode = "llm" if n.get("runtime") == "vllm" else "inpaint"
            pin_service(n["pipeline_tag"], mode=mode, port=8000 if mode == "llm" else 8188)
            self.lbl_status.set_text(f"Pinned warm service: {n['pipeline_tag']} ({mode})")
        except Exception as e:
            self.lbl_status.set_text(f"Pin error: {e}")

    def _on_enqueue_batch(self, *_):
        n = self._selected_node()
        if not n or n.get("type") != "hf_task":
            return
        try:
            from compute.queue_ctl import enqueue_item
            top = ((n.get("top_models") or [{}])[0]).get("id", "")
            item = enqueue_item(f"{n['pipeline_tag']}.in", op=n["pipeline_tag"], model=top)
            self.lbl_status.set_text(f"Queued {item['id']} (0 CU) -> {top}")
        except Exception as e:
            self.lbl_status.set_text(f"Queue error: {e}")

    def _on_sync_clicked(self, *_):
        self.lbl_status.set_text("Scraping live Hugging Face Hub...")
        def _bg():
            from colab.hf_graph import scrape_hf_graph
            g = scrape_hf_graph(self.graph_path)
            GLib.idle_add(self._after_sync, g)
        threading.Thread(target=_bg, daemon=True).start()

    def _after_sync(self, g):
        self.graph = g
        self._rebuild_subgraph()
        self.lbl_status.set_text(f"Synced {g['stats']['hf_tasks']} live HF tasks")
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--graph", default=DEFAULT_GRAPH)
    args, gtk_argv = ap.parse_known_args()

    class App(Gtk.Application):
        def __init__(self):
            super().__init__(application_id="org.pixos.HFModelGraph")

        def do_activate(self):
            win = Gtk.ApplicationWindow(application=self, title="PixOS × Hugging Face Model Graph")
            win.set_default_size(1220, 740)
            win.set_child(HFModelGraphWidget(args.graph))
            win.present()

    App().run([sys.argv[0]] + gtk_argv)


if __name__ == "__main__":
    main()
