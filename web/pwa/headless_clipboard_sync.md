# Unix-Hub Cross-Node Clipboard Sync (Headless Pasting)

## The Goal
The objective was to enable seamless image pasting across the cluster network. Specifically, when an image is copied (either locally or uploaded via the PWA mobile/desktop portal), it should be seamlessly pasted into active `tmux` sessions—even on headless remote nodes (like `bl` or `zb`) where no display server (Wayland/X11) is running.

## The Hurdles & Troubleshooting

### 1. The PWA Double-Paste Event Storm
- **Issue:** Initially, uploading an image led to it being pasted twice in `agy`.
- **Cause:** When simulating a `Ctrl+V` paste into the tmux session, the python script looped over all pane IDs but the list contained duplicate pane IDs.
- **Fix:** Used a combination of `sort -u` and python `set()` logic to deduplicate pane IDs before blasting `C-v`.

### 2. The PWA Node Routing / Redirect Bugs
- **Issue:** Changing the target node dropped connections or triggered a massive event storm. If `?node=bl` was manually refreshed, the entire layout broke. On mobile, `?node=bl` was dropped during redirects.
- **Cause:** The `handle_gui_list` proxy recursively polled *all* nodes from *all* nodes, causing hundreds of `python3 -c` SSH processes to spawn in an infinite loop. The URL parameter logic aggressively overrode the layout state in `localStorage`.
- **Fix:** Added `?local_only=1` to break the recursive event storm. Reworked the URL loading sequence in `desktop.js` so that `?node=bl` only modifies the specific terminal's connection, while preserving the user's saved multi-viewport structure.

### 3. Headless Pasting & The "Image paste not supported" Error
- **Issue:** When the PWA synced an image across the network and simulated `C-v` on remote nodes, `agy` output: `"image paste not supported in this terminal"`.
- **Cause:** `agy` relies on the system clipboard (`wl-paste` on Wayland). Since the remote nodes are headless servers, they don't run Wayland. Consequently:
    1. The `WAYLAND_DISPLAY` environment variable was missing.
    2. The `wl-paste` wrapper (located in `~/.local/bin/`) was missing from the tmux `PATH`.
- **Fix:** 
    - Automated the injection of `export WAYLAND_DISPLAY="wayland-headless"` and `PATH="$HOME/.local/bin:$PATH"` into the `~/.bash_profile` and `~/.profile` across all cluster nodes via the dynamic coordinator script (`sync_clipboard_wrapper.py`).
    - Made the `wl-paste` wrapper gracefully exit (`exit 1`) if the real `/usr/bin/wl-paste` doesn't exist, preventing fatal bash crash loops when the PWA upload window expires (15 seconds).
    
## The Current Flow
1. **PWA Upload / Local Paste:** The user uploads an image via WebRTC or HTTP.
2. **File Staging:** The image is written to `/tmp/clipboard_images/latest_image.png` on the target remote node (via SSH Base64 decoding).
3. **Trigger:** A simulated `C-v` (Ctrl+V) keystroke is sent to the target `tmux` pane.
4. **Agentic Interception:** `agy` receives `C-v`, sees `WAYLAND_DISPLAY=wayland-headless`, and calls `wl-paste`.
5. **Wrapper Resolution:** The custom `wl-paste` wrapper reads `latest_image.png`, outputs `image/png`, and feeds the raw bytes directly to `agy`, successfully attaching the image without requiring a real GUI!
