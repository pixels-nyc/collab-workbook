#!/usr/bin/env python3
"""Native GTK4 + Cairo PixOS Inpaint Canvas with Waypipe clipboard & DnD sync.

Supports:
- Brush/eraser mask painting (`B`/`E`, `[`/`]`, `Ctrl+Z`/`Ctrl+Y`, Invert, Clear)
- Waypipe-safe `Ctrl+V` / `Ctrl+C` via `Gdk.Texture` (image/png bytes over wire)
- `Gtk.DropTarget` accepting both `Gdk.Texture` bytes and `Gio.File` (auto-staged)
- Before/after split wipe slider + Accept as Base + `.pixos.json` lineage staging
- Dual dispatch: `Inpaint Now (Warm)` fast-lane vs `Queue Batch (0 CU)`

All GTK/Cairo imports are lazy so the module stays import-safe on headless hosts.
"""
import argparse
import os
import struct
import sys
import tempfile
import zlib

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
CLI_SRC = os.path.join(REPO_ROOT, "cli", "src")
if CLI_SRC not in sys.path:
    sys.path.insert(0, CLI_SRC)

INPAINT_CSS = """
window.inpaint-studio { background: #0b0f17; color: #e2e8f0; }
.bar { background: #0f141e; border-bottom: 1px solid #1e293b; padding: 6px 10px; }
.footer-bar { background: #0f141e; border-top: 1px solid #1e293b; padding: 8px 10px; }
.status-lbl { font-size: 11px; color: #94a3b8; }
"""


def _write_grayscale_png(path, width, height, rows_bytes):
    """Zero-dependency stdlib 8-bit grayscale PNG writer (matches exact WxH)."""
    def _chunk(tag, data):
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + row for row in rows_bytes)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, 6))
        + _chunk(b"IEND", b"")
    )
    with open(path, "wb") as f:
        f.write(png)
    return path


class MaskState:
    """Pure-Python vector stroke mask state (unit-testable without GTK/Pillow)."""

    def __init__(self, width=512, height=512):
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.strokes = []
        self.redo_stack = []
        self.inverted = False

    def begin_stroke(self, mode, radius, x, y):
        self.redo_stack.clear()
        self.strokes.append({
            "mode": "erase" if mode == "erase" else "brush",
            "radius": float(radius),
            "points": [(float(x), float(y))],
        })

    def extend_stroke(self, x, y):
        if self.strokes:
            self.strokes[-1]["points"].append((float(x), float(y)))

    def undo(self):
        if not self.strokes:
            return False
        self.redo_stack.append(self.strokes.pop())
        return True

    def redo(self):
        if not self.redo_stack:
            return False
        self.strokes.append(self.redo_stack.pop())
        return True

    def clear(self):
        self.strokes.clear()
        self.redo_stack.clear()
        self.inverted = False

    def invert(self):
        self.inverted = not self.inverted

    def export_binary_mask_png(self, out_path):
        """Rasterize strokes to an exact WxH 8-bit binary PNG (255=inpaint, 0=keep)."""
        w, h = self.width, self.height
        try:
            import cairo
            surf = cairo.ImageSurface(cairo.FORMAT_A8, w, h)
            cr = cairo.Context(surf)
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.set_source_rgba(0, 0, 0, 1.0 if self.inverted else 0.0)
            cr.paint()
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            for st in self.strokes:
                pts = st["points"]
                if not pts:
                    continue
                val = (0.0 if st["mode"] == "brush" else 1.0) if self.inverted else (
                    1.0 if st["mode"] == "brush" else 0.0
                )
                cr.set_source_rgba(0, 0, 0, val)
                cr.set_line_width(st["radius"] * 2.0)
                cr.move_to(pts[0][0], pts[0][1])
                for px, py in pts[1:]:
                    cr.line_to(px, py)
                if len(pts) == 1:
                    cr.line_to(pts[0][0] + 0.01, pts[0][1])
                cr.stroke()
            surf.flush()
            stride = surf.get_stride()
            buf = memoryview(surf.get_data())
            rows = [bytes(255 if b >= 128 else 0 for b in buf[y * stride:y * stride + w])
                    for y in range(h)]
            return _write_grayscale_png(out_path, w, h, rows)
        except Exception:
            # Pure-Python rasterizer fallback (no Cairo installed)
            bg = 255 if self.inverted else 0
            grid = [bytearray([bg] * w) for _ in range(h)]
            for st in self.strokes:
                fg = (0 if st["mode"] == "brush" else 255) if self.inverted else (
                    255 if st["mode"] == "brush" else 0
                )
                r = max(1, int(round(st["radius"])))
                r2 = r * r
                for cx, cy in st["points"]:
                    ix, iy = int(round(cx)), int(round(cy))
                    for y in range(max(0, iy - r), min(h, iy + r + 1)):
                        dy2 = (y - iy) * (y - iy)
                        row = grid[y]
                        for x in range(max(0, ix - r), min(w, ix + r + 1)):
                            if (x - ix) * (x - ix) + dy2 <= r2:
                                row[x] = fg
            return _write_grayscale_png(out_path, w, h, [bytes(r) for r in grid])


def stage_and_sync_image(path, peer_host=None):
    """Stage image into ~/pixos/media/inbox/ with .pixos.json and optional tailnet sync."""
    staged_path = path
    try:
        from colab.media import push_bundle, stage_asset
        entry = stage_asset(path, bucket="inbox")
        staged_path = entry.get("path") or path
        if peer_host and peer_host != "local":
            push_bundle(staged_path, peer_host=peer_host, remote_bucket="inbox")
    except Exception:
        pass
    return staged_path


def queue_inpaint_job(base_path, mask_path, prompt, strength=0.85, steps=20, model=""):
    """Enqueue inpainting job into compute.queue_ctl at 0 CU and notify pixelbar/TUI.

    Never swallows: writes the studio capsule directly, fires a desktop
    notification, and pokes pixelbar IPC so the queued count appears live.
    """
    import shutil
    import socket
    from compute.queue_ctl import enqueue_item
    item = enqueue_item(
        base_path, op="inpaint", model=model, prompt=prompt,
        meta={"mask_path": mask_path, "strength": strength, "steps": steps},
    )
    msg = f"Queued inpaint {item['id']} (0 CU)"
    # 1. Capsule snapshot (direct call, not via events wrapper).
    try:
        from compute.capsule_state import write_capsule_snapshot
        write_capsule_snapshot()
    except Exception as e:
        print(f"capsule write failed: {e}")
    # 2. Desktop notification (best-effort).
    try:
        if shutil.which("notify-send"):
            import subprocess
            subprocess.run(
                ["notify-send", "-a", "PixOS Inpaint", "Queued Inpaint (0 CU)",
                 f"{item['id']} - {os.path.basename(base_path)}"],
                timeout=5, check=False)
    except Exception as e:
        print(f"notify-send failed: {e}")
    # 3. Pixelbar live refresh via IPC socket (island state + reload).
    try:
        from compute.capsule_state import collect_capsule_state
        cap = collect_capsule_state() or {}
        import json as _j
        payload = _j.dumps({"cmd": "island", "state": "studio",
                            "title": "Studio",
                            "detail": str(cap.get("text", "queued"))[:120],
                            "priority": 6,
                            "on_click": "/home/super/pixos/cli/agent-bin/pixos-capsule-toggle",
                            "on_right_click": "/home/super/pixos/cli/agent-bin/pixos-asset-pipeline-hub"})
        rt = os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000")
        wd = os.environ.get("WAYLAND_DISPLAY", "wayland-1")
        for sock in (f"{rt}/pixelbar-wayland-head0.sock",
                       f"{rt}/pixelbar-{wd}.sock", "/tmp/pixelbar-wayland-1.sock"):
            if not os.path.exists(sock):
                continue
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2)
                s.connect(sock)
                s.sendall((payload + "\n").encode())
                s.close()
                break
            except Exception:
                continue
    except Exception as e:
        print(f"pixelbar IPC failed: {e}")
    # 4. Legacy events path (pixelbar watcher + colab TUI).
    try:
        from compute.events import notify_state_change
        notify_state_change(msg, kind="ok")
    except Exception as e:
        print(f"events notify failed: {e}")
    return item


def clear_studio_island_if_drained():
    """Resolve the studio island once the queue is fully drained.

    Call after flush/reap paths complete. No-op when items remain queued.
    """
    try:
        from compute.capsule_state import collect_capsule_state
        cap = collect_capsule_state() or {}
        queued = 0
        try:
            queued = int((cap.get("counts") or {}).get("queued", 0))
        except Exception:
            queued = 0
        if queued:
            return False
        import socket
        payload = ('{"cmd": "island", "state": "clear"}')
        import os
        rt = os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000")
        wd = os.environ.get("WAYLAND_DISPLAY", "wayland-1")
        for sock in (f"{rt}/pixelbar-wayland-head0.sock",
                     f"{rt}/pixelbar-{wd}.sock"):
            if not os.path.exists(sock):
                continue
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.settimeout(2)
                s.connect(sock)
                s.sendall((payload + "\n").encode())
                s.close()
                return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def build_inpaint_widget(initial_image=""):
    import gi
    gi.require_version("Gtk", "4.0")
    gi.require_version("Gdk", "4.0")
    from gi.repository import Gdk, GdkPixbuf, Gio, Gtk

    class InpaintCanvasWidget(Gtk.Box):
        def __init__(self, image_path=""):
            super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            self.base_path = ""
            self.result_path = ""
            self.base_pixbuf = None
            self.result_pixbuf = None
            self.mask = MaskState(512, 512)
            self.tool_mode = "brush"
            self.brush_radius = 24.0
            self.wipe_ratio = 1.0
            self._view_rect = (0.0, 0.0, 1.0, 1.0, 1.0)
            self._build_ui()
            if image_path and os.path.isfile(image_path):
                self.load_base_image(image_path)

        def _build_ui(self):
            bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            bar.add_css_class("bar")
            self.btn_brush = Gtk.ToggleButton(label="Brush (B)", active=True)
            self.btn_erase = Gtk.ToggleButton(label="Erase (E)")
            self.btn_brush.connect("toggled", lambda b: self._set_tool("brush") if b.get_active() else None)
            self.btn_erase.connect("toggled", lambda b: self._set_tool("erase") if b.get_active() else None)
            bar.append(self.btn_brush)
            bar.append(self.btn_erase)

            self.rad_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 4, 120, 2)
            self.rad_scale.set_value(self.brush_radius)
            self.rad_scale.set_size_request(110, -1)
            self.rad_scale.connect("value-changed", lambda s: setattr(self, "brush_radius", s.get_value()))
            bar.append(Gtk.Label(label="Size"))
            bar.append(self.rad_scale)

            for lbl, fn in (
                ("Undo", lambda *_: (self.mask.undo(), self.canvas.queue_draw())),
                ("Invert", lambda *_: (self.mask.invert(), self.canvas.queue_draw())),
                ("Clear", lambda *_: (self.mask.clear(), self.canvas.queue_draw())),
                ("Paste (Ctrl+V)", lambda *_: self._paste_clipboard()),
                ("Copy (Ctrl+C)", lambda *_: self._copy_clipboard()),
            ):
                b = Gtk.Button(label=lbl)
                b.connect("clicked", fn)
                bar.append(b)

            self.wipe_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 0.02)
            self.wipe_scale.set_value(1.0)
            self.wipe_scale.set_size_request(100, -1)
            self.wipe_scale.connect("value-changed", lambda s: (setattr(self, "wipe_ratio", s.get_value()), self.canvas.queue_draw()))
            bar.append(Gtk.Label(label="Wipe"))
            bar.append(self.wipe_scale)
            self.append(bar)

            self.canvas = Gtk.DrawingArea(hexpand=True, vexpand=True)
            self.canvas.set_draw_func(self._on_draw)

            drag = Gtk.GestureDrag()
            drag.connect("drag-begin", self._on_drag_begin)
            drag.connect("drag-update", self._on_drag_update)
            self.canvas.add_controller(drag)

            dt_tex = Gtk.DropTarget.new(Gdk.Texture, Gdk.DragAction.COPY)
            dt_tex.connect("drop", self._on_drop_texture)
            self.canvas.add_controller(dt_tex)

            dt_file = Gtk.DropTarget.new(Gio.File, Gdk.DragAction.COPY)
            dt_file.connect("drop", self._on_drop_file)
            self.canvas.add_controller(dt_file)

            self.append(self.canvas)

            foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            foot.add_css_class("footer-bar")
            self.prompt_entry = Gtk.Entry(hexpand=True, placeholder_text="Inpaint prompt (what replaces the masked area)...")
            foot.append(self.prompt_entry)

            self.btn_warm = Gtk.Button(label="Inpaint Warm")
            self.btn_warm.add_css_class("suggested-action")
            self.btn_warm.connect("clicked", self._on_inpaint_warm)
            foot.append(self.btn_warm)

            self.btn_queue = Gtk.Button(label="Queue (0 CU)")
            self.btn_queue.connect("clicked", self._on_queue_batch)
            foot.append(self.btn_queue)

            self.btn_accept = Gtk.Button(label="Accept as Base")
            self.btn_accept.connect("clicked", self._on_accept_result)
            foot.append(self.btn_accept)
            self.append(foot)

            self.lbl_status = Gtk.Label(label="Drop image or press Ctrl+V (works over Waypipe)", xalign=0)
            self.lbl_status.add_css_class("status-lbl")
            self.lbl_status.set_margin_start(10); self.lbl_status.set_margin_bottom(4)
            self.append(self.lbl_status)

            kc = Gtk.EventControllerKey()
            kc.connect("key-pressed", self._on_key)
            self.add_controller(kc)

        def _set_tool(self, mode):
            self.tool_mode = mode
            self.btn_brush.set_active(mode == "brush")
            self.btn_erase.set_active(mode == "erase")

        def load_base_image(self, path):
            self.base_pixbuf = GdkPixbuf.Pixbuf.new_from_file(path)
            self.base_path = path
            self.result_pixbuf = None
            self.result_path = ""
            self.mask = MaskState(self.base_pixbuf.get_width(), self.base_pixbuf.get_height())
            self.lbl_status.set_text(
                f"Loaded {os.path.basename(path)} ({self.mask.width}x{self.mask.height})")
            self.canvas.queue_draw()

        def _save_texture_temp(self, tex, prefix="waypipe_paste_"):
            fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".png")
            os.close(fd)
            tex.save_to_png(tmp)
            return stage_and_sync_image(tmp)

        def _on_drop_texture(self, _dt, tex, _x, _y):
            path = self._save_texture_temp(tex, "waypipe_drop_")
            self.load_base_image(path)
            return True

        def _on_drop_file(self, _dt, gfile, _x, _y):
            path = gfile.get_path()
            if path and os.path.isfile(path):
                staged = stage_and_sync_image(path)
                self.load_base_image(staged)
                return True
            return False

        def _paste_clipboard(self):
            cb = Gdk.Display.get_default().get_clipboard()
            def _on_tex(_cb, res):
                try:
                    tex = _cb.read_texture_finish(res)
                    if tex:
                        self.load_base_image(self._save_texture_temp(tex))
                        return
                except Exception:
                    pass
                self.lbl_status.set_text("No image in clipboard")
            cb.read_texture_async(None, _on_tex)

        def _copy_clipboard(self):
            target = self.result_path or self.base_path
            if not target or not os.path.isfile(target):
                return
            tex = Gdk.Texture.new_from_filename(target)
            Gdk.Display.get_default().get_clipboard().set_texture(tex)
            self.lbl_status.set_text(f"Copied {os.path.basename(target)} to Wayland/Waypipe clipboard")

        def _widget_to_img(self, wx, wy):
            ox, oy, _dw, _dh, scale = self._view_rect
            return ((wx - ox) / max(scale, 1e-6), (wy - oy) / max(scale, 1e-6))

        def _on_drag_begin(self, _g, x, y):
            ix, iy = self._widget_to_img(x, y)
            self._drag_start = (x, y)
            self.mask.begin_stroke(self.tool_mode, self.brush_radius / max(self._view_rect[4], 1e-6), ix, iy)
            self.canvas.queue_draw()

        def _on_drag_update(self, _g, dx, dy):
            sx, sy = getattr(self, "_drag_start", (0, 0))
            ix, iy = self._widget_to_img(sx + dx, sy + dy)
            self.mask.extend_stroke(ix, iy)
            self.canvas.queue_draw()

        def _on_draw(self, _area, cr, width, height):
            cr.set_source_rgb(0.043, 0.059, 0.090)
            cr.paint()
            if not self.base_pixbuf:
                return
            iw, ih = self.base_pixbuf.get_width(), self.base_pixbuf.get_height()
            scale = min((width - 20) / iw, (height - 20) / ih)
            dw, dh = iw * scale, ih * scale
            ox, oy = (width - dw) / 2.0, (height - dh) / 2.0
            self._view_rect = (ox, oy, dw, dh, scale)

            cr.save()
            cr.translate(ox, oy); cr.scale(scale, scale)
            Gdk.cairo_set_source_pixbuf(cr, self.base_pixbuf, 0, 0)
            cr.paint()

            if self.result_pixbuf:
                cr.save()
                cr.rectangle(0, 0, iw * self.wipe_ratio, ih)
                cr.clip()
                Gdk.cairo_set_source_pixbuf(cr, self.result_pixbuf, 0, 0)
                cr.paint()
                cr.restore()

            cr.set_line_cap(1); cr.set_line_join(1)
            for st in self.mask.strokes:
                pts = st["points"]
                if not pts:
                    continue
                cr.set_source_rgba(0.98, 0.44, 0.52, 0.48) if st["mode"] == "brush" else cr.set_source_rgba(0.04, 0.06, 0.09, 0.45)
                cr.set_line_width(st["radius"] * 2.0)
                cr.move_to(pts[0][0], pts[0][1])
                for px, py in pts[1:]:
                    cr.line_to(px, py)
                cr.stroke()
            cr.restore()

        def _export_pair(self):
            if not self.base_path:
                raise RuntimeError("Load or paste an image first.")
            mask_path = self.base_path + ".mask.png"
            self.mask.export_binary_mask_png(mask_path)
            return self.base_path, mask_path

        def _on_queue_batch(self, *_):
            try:
                base, mask = self._export_pair()
                item = queue_inpaint_job(base, mask, self.prompt_entry.get_text().strip())
                self.lbl_status.set_text(f"Queued {item['id']} (0 CU) - mask saved -> {os.path.basename(mask)}")
            except Exception as e:
                self.lbl_status.set_text(f"Queue error: {e}")

        def _on_inpaint_warm(self, *_):
            try:
                base, mask = self._export_pair()
                from compute.queue_ctl import resolve_fast_lane
                warm = resolve_fast_lane("inpaint")
                if not warm:
                    self.lbl_status.set_text("No pinned warm inpaint service - use Queue (0 CU) or pin one in TUI [P].")
                    return
                self.lbl_status.set_text(f"Warm fast-lane ready on {warm.get('session')} :{warm.get('port')} (mask={os.path.basename(mask)})")
            except Exception as e:
                self.lbl_status.set_text(f"Warm dispatch: {e}")

        def _on_accept_result(self, *_):
            if self.result_path and os.path.isfile(self.result_path):
                self.load_base_image(self.result_path)

        def _on_key(self, _c, kv, _kc, state):
            ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
            if ctrl and kv in (Gdk.KEY_v, Gdk.KEY_V):
                self._paste_clipboard(); return True
            if ctrl and kv in (Gdk.KEY_c, Gdk.KEY_C):
                self._copy_clipboard(); return True
            if ctrl and kv in (Gdk.KEY_z, Gdk.KEY_Z):
                self.mask.undo(); self.canvas.queue_draw(); return True
            if ctrl and kv in (Gdk.KEY_y, Gdk.KEY_Y):
                self.mask.redo(); self.canvas.queue_draw(); return True
            if not ctrl and kv in (Gdk.KEY_b, Gdk.KEY_B):
                self._set_tool("brush"); return True
            if not ctrl and kv in (Gdk.KEY_e, Gdk.KEY_E):
                self._set_tool("erase"); return True
            if kv == Gdk.KEY_bracketleft:
                self.rad_scale.set_value(max(4, self.brush_radius - 4)); return True
            if kv == Gdk.KEY_bracketright:
                self.rad_scale.set_value(min(120, self.brush_radius + 4)); return True
            return False

    return InpaintCanvasWidget(initial_image)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pixos-inpaint")
    ap.add_argument("image", nargs="?", default="")
    args, gtk_argv = ap.parse_known_args(argv)

    import gi
    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, Gtk

    class App(Gtk.Application):
        def __init__(self):
            super().__init__(application_id="org.pixos.InpaintCanvas")

        def do_activate(self):
            css = Gtk.CssProvider()
            css.load_from_data(INPAINT_CSS.encode())
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            win = Gtk.ApplicationWindow(application=self, title="PixOS Inpaint Canvas")
            win.add_css_class("inpaint-studio")
            win.set_default_size(1100, 760)
            win.set_child(build_inpaint_widget(args.image))
            win.present()

    return App().run([sys.argv[0]] + gtk_argv)


if __name__ == "__main__":
    raise SystemExit(main())
