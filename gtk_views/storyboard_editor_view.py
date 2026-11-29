#!/usr/bin/env python3
"""Native GTK4 manga storyboard editor: slots, variants, render + PhotoCraft export."""
import argparse
import json
import os
import sys

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CLI_SRC = os.path.join(REPO_ROOT, "cli", "src")
if CLI_SRC not in sys.path:
    sys.path.insert(0, CLI_SRC)

from studio import manga_export as mx  # noqa: E402
from studio import storyboard as sb  # noqa: E402


class StoryboardEditorWidget(Gtk.Box):
    def __init__(self, board_path=""):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.board_path = board_path
        self.board = {"beats": [], "slots": [], "progress": {}}
        if board_path and os.path.isfile(board_path):
            with open(board_path) as f:
                self.board = json.load(f)
        self.selected_id = (self.board.get("slots") or [{}])[0].get("slot_id", "")
        self._build_ui()
        self._refresh_list()
        self._render_detail()

    def _build_ui(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        bar.set_margin_start(10); bar.set_margin_end(10)
        bar.set_margin_top(8); bar.set_margin_bottom(8)
        self.btn_open = Gtk.Button(label="Open Board")
        self.btn_open.connect("clicked", self._on_open)
        bar.append(self.btn_open)
        self.btn_render = Gtk.Button(label="Render HTML")
        self.btn_render.connect("clicked", self._on_render)
        bar.append(self.btn_render)
        self.btn_export = Gtk.Button(label="Export PhotoCraft")
        self.btn_export.connect("clicked", self._on_export)
        bar.append(self.btn_export)
        self.btn_select = Gtk.Button(label="Lock Winner")
        self.btn_select.connect("clicked", self._on_lock)
        bar.append(self.btn_select)
        self.append(bar)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_vexpand(True)
        sw = Gtk.ScrolledWindow(vexpand=True)
        sw.set_size_request(300, -1)
        self.slot_list = Gtk.ListBox()
        self.slot_list.connect("row-selected", self._on_row)
        sw.set_child(self.slot_list)
        paned.set_start_child(sw)

        side = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        side.set_margin_start(12); side.set_margin_end(12)
        side.set_margin_top(10); side.set_margin_bottom(10)
        self.lbl_title = Gtk.Label(xalign=0); self.lbl_title.set_wrap(True)
        side.append(self.lbl_title)
        self.lbl_prompt = Gtk.Label(xalign=0)
        self.lbl_prompt.set_wrap(True); self.lbl_prompt.set_selectable(True)
        side.append(self.lbl_prompt)
        self.pic = Gtk.Picture()
        self.pic.set_size_request(480, 320)
        self.pic.set_can_shrink(True)
        side.append(self.pic)
        self.lbl_status = Gtk.Label(label="Ready", xalign=0)
        side.append(self.lbl_status)
        paned.set_end_child(side)
        paned.set_position(320)
        self.append(paned)

    def _slots(self):
        return self.board.get("slots", [])

    def _refresh_list(self):
        while (row := self.slot_list.get_row_at_index(0)) is not None:
            self.slot_list.remove(row)
        for s in self._slots():
            mark = "✓" if s.get("status") == "locked" else (
                f"[{len(s.get('candidates', []))}]" if s.get("candidates") else "○")
            row = Gtk.ListBoxRow()
            row.slot_id = s["slot_id"]
            row.set_child(Gtk.Label(label=f"{mark} {s['slot_id']} · {s['kind']} · {s.get('status','')}",
                                    xalign=0))
            self.slot_list.append(row)
        prog = self.board.get("progress", {})
        if prog:
            self.lbl_status.set_text(
                f"{prog.get('locked',0)} locked / {prog.get('total_slots',0)} slots")

    def _current(self):
        return next((s for s in self._slots() if s["slot_id"] == self.selected_id),
                    (self._slots() or [None])[0])

    def _render_detail(self):
        s = self._current()
        if not s:
            return
        self.selected_id = s["slot_id"]
        cast = ", ".join(s.get("resolved_cast", []))
        self.lbl_title.set_markup(
            f"<b>{GLib.markup_escape_text(s['slot_id'])} · {s['kind']}</b>  {GLib.markup_escape_text(cast)}")
        self.lbl_prompt.set_text(
            f"{s.get('compiled_prompt') or s.get('prompt','')}\n"
            f"status={s.get('status')} model={s.get('model','')} "
            f"variants={len(s.get('candidates',[]))}")
        cands = s.get("candidates") or []
        img = None
        if cands:
            sel = s.get("selected") if s.get("selected") is not None else len(cands) - 1
            img = cands[max(0, sel)]["path"]
        try:
            if img and os.path.isfile(img):
                self.pic.set_filename(img)
            else:
                self.pic.set_paintable(None)
        except Exception:
            pass

    def _on_row(self, _box, row):
        if row is not None and getattr(row, "slot_id", ""):
            self.selected_id = row.slot_id
            self._render_detail()

    def _save(self):
        if self.board_path:
            self.board["progress"] = sb._board_progress(self._slots())
            with open(self.board_path, "w") as f:
                json.dump(self.board, f, indent=2)

    def _on_open(self, *_):
        dlg = Gtk.FileChooserDialog(title="Open storyboard.json", transient_for=self.get_root(),
                                    action=Gtk.FileChooserAction.OPEN)
        dlg.add_buttons("_Cancel", Gtk.ResponseType.CANCEL, "_Open", Gtk.ResponseType.ACCEPT)
        flt = Gtk.FileFilter(); flt.set_name("Storyboard JSON"); flt.add_pattern("*.json")
        dlg.add_filter(flt)
        dlg.connect("response", self._on_open_resp)
        dlg.present()

    def _on_open_resp(self, dlg, resp):
        if resp == Gtk.ResponseType.ACCEPT:
            self.board_path = dlg.get_file().get_path()
            with open(self.board_path) as f:
                self.board = json.load(f)
            self._refresh_list(); self._render_detail()
        dlg.destroy()

    def _on_lock(self, *_):
        s = self._current()
        if not s or not s.get("candidates"):
            self.lbl_status.set_text("Attach a variant first (use: storyboard attach).")
            return
        s["selected"] = len(s["candidates"]) - 1
        s["status"] = "locked"
        self._save(); self._refresh_list(); self._render_detail()
        self.lbl_status.set_text(f"Locked {s['slot_id']} ✓")

    def _on_render(self, *_):
        if not self.board_path:
            return
        out = self.board_path.replace(".json", ".preview.html")
        res = sb.render_layout(self.board_path, layout="manga-rtl", out_html=out)
        self.lbl_status.set_text(f"Rendered {res['layout']} -> {out}")

    def _on_export(self, *_):
        if not self.board_path:
            return
        out = self.board_path.replace(".json", ".photocraft.json")
        res = mx.export_photocraft_actions(self.board_path, out)
        self.lbl_status.set_text(f"Exported {res['actions']} actions -> {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("board", nargs="?", default="")
    args, gtk_argv = ap.parse_known_args()

    class App(Gtk.Application):
        def __init__(self):
            super().__init__(application_id="org.pixos.StoryboardEditor")

        def do_activate(self):
            win = Gtk.ApplicationWindow(application=self, title="PixOS Manga Studio")
            win.set_default_size(1100, 700)
            win.set_child(StoryboardEditorWidget(args.board))
            win.present()

    App().run([sys.argv[0]] + gtk_argv)


if __name__ == "__main__":
    main()
