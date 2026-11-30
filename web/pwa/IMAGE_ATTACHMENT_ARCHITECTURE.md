# Image Attachment Architecture

This document outlines the architecture, hurdles, and final solutions implemented to enable reliable, headless image attachments in the Antigravity PWA web application (and the `unix-hub` backend).

## The Goal
To allow users to paste images directly into the PWA web interface and have them seamlessly route into the active `agy` (Antigravity CLI) agent prompt, complete with visual feedback, despite running in a headless `tmux` environment via `reptyr`.

## The Hurdles

### 1. The Headless Wayland Sandbox
**Problem:** `agy` runs as a systemd `--user` scope (`agy.bin`) and is pulled into `tmux` using `reptyr`. This aggressively strips its environment variables, severing its connection to the host Wayland display (`WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR`). When the backend (`app.py`) attempted to write images to the Wayland clipboard using `wl-copy`, the headless `agy` process could not read them using `wl-paste` because it lacked the socket permissions. 

**Failed Attempt:** We tried injecting keystrokes into the TTY using `TIOCSTI` ioctl to fake keyboard events, but this was blocked by modern kernel PTY security boundaries.

### 2. The Tmux Session Misdirection
**Problem:** In a multi-session `tmux` environment (e.g., `main` vs `mobile-pwa` linked sessions), targeting `send-keys C-v` at a specific active pane often failed because `tmux`'s concept of the "active client" gets confused when multiple clients are connected to linked windows via `ttyd`. The keystrokes were getting lost in the void.

### 3. Visual Feedback Input Corruption
**Problem:** To provide visual feedback that an image was successfully attached, we attempted to generate raw Kitty graphics escape sequences (`\e_G...`) and inject them into the terminal using `tmux paste-buffer`. 
While this successfully rendered the image on screen in a normal shell, `agy`'s underlying `prompt_toolkit` intercept stripped/corrupted the sequences. This resulted in thousands of characters of binary garbage being pasted directly into the user's prompt buffer, destroying the prompt.

---

## The Final Solution

### 1. The Smart `wl-paste` Mock Wrapper
To solve the Wayland sandbox issue, we intercepted the clipboard reads entirely. We created a "smart" executable wrapper at `~/.local/bin/wl-paste` that sits ahead of the real `wl-paste` in `agy`'s `$PATH`.
- When an image is uploaded via the PWA, the backend saves it to a fallback file: `/tmp/clipboard_images/latest_image.png`.
- The smart wrapper checks if `latest_image.png` was modified in the last **15 seconds**. If so, it intercepts `agy`'s clipboard read and serves the fallback image binary directly.
- After 15 seconds, the wrapper gracefully expires the cache and delegates all calls to the real `/usr/bin/wl-paste`, instantly restoring native host clipboard functionality for normal terminal use.

### 2. Global `Ctrl+V` Broadcast with Deduplication
To solve the `tmux` session misdirection, the backend bypasses active-client targeting entirely. Instead, it runs `tmux list-panes -a` to get a list of **all** panes across all sessions. 
- We deduplicate the pane IDs (to prevent double-pasting in linked windows).
- We broadcast `tmux send-keys -t <pane_id> C-v` globally to every unique pane. 
- Because `agy` only reacts to `C-v` when it's actively awaiting input, this guarantees the target `agy` instance receives the keystroke without side effects.

### 3. Native Tmux Status Line Feedback
To solve the input corruption caused by Kitty graphics, we completely dropped the raw `\e_G` injection. Instead, we shifted the visual feedback responsibility to the "terminal middle man" (`tmux`).
- Once the global `C-v` is broadcast, the backend immediately triggers `tmux display-message`.
- This flashes a clean, native popup message in the `tmux` status line: `📷 Image synced to headless clipboard! agy processing attachment...`
- This provides instant, reliable visual confirmation to the user without ever touching `agy`'s sensitive stdin buffer.

### 4. Low-Latency Orchestration
The entire flow is orchestrated with a precise `0.5s` delay in the backend. 
1. PWA uploads image -> Backend writes to `latest_image.png`.
2. Backend sleeps for `0.5s` to ensure file I/O is settled.
3. Backend broadcasts `C-v` to all `tmux` panes.
4. Backend triggers `tmux display-message` for visual feedback.
5. `agy` receives `C-v`, calls `wl-paste`.
6. Smart wrapper intercepts and serves `latest_image.png`.
7. `agy` attaches the image flawlessly.

*(Note: These precise updates were fully ported and synchronized across both the `pwa/app.py` and the `unix-hub/bin/webrtc_portal.py` backends).*
