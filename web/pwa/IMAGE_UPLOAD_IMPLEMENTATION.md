# Image Upload & Terminal Picture Sharing Implementation

This document details the functional code components responsible for picture sharing and image uploads to `tmux` terminals within the PWA.

## 1. Frontend Javascript Components (in `app.py`)

### `handleImageFileSelect(event)`
* **Purpose:** Handles the file picker `onchange` event or paste events.
* **Implementation Details:** 
  * Uses `FileReader` to read the selected file as a Data URL (`readAsDataURL`).
  * Once loaded, it passes the resulting base64 string to `uploadClipboardImageBase64()`.
  * It also checks clipboard items on paste events for `image/*` MIME types.

### `uploadClipboardImageBase64(base64Data, mode = 'graphics')`
* **Purpose:** Transmits the image to the Python backend API.
* **Implementation Details:** 
  * Performs an asynchronous HTTP POST request to `/api/upload-clipboard-image`.
  * Payload includes `{ image_base64: base64Data, socket: activeSock, mode: mode }`.
  * Handles UI feedback with a toast notification: `"📷 Image synced! Backend dispatched native Ctrl+V to tmux."`

### `showImagePathInsertToast(filepath, filename, base64Data = null)`
* **Purpose:** Renders an interactive toast notification with an image preview and action buttons.
* **Implementation Details:**
  * Uses the `base64Data` to display an inline `<img>` preview.
  * Includes buttons that trigger `insertImagePathToTerminal()` to automatically insert the file path with or without the `@` prefix for attachments.

### `insertImagePathToTerminal(filepath, prefix = '')`
* **Purpose:** Sends the physical filepath of the uploaded image to the backend so it can be typed into the active terminal prompt.


## 2. Backend Python API (`app.py` Request Handler)

### `/api/upload-clipboard-image`
* **Purpose:** The core backend routing logic for saving the image, populating clipboards, and notifying `tmux`.
* **Implementation Steps:**
  1. **Data Decoding:** Parses the incoming JSON, strips the `data:image/...;base64,` prefix if present, and decodes the base64 string into raw bytes.
  2. **File Storage:**
     * Saves the image to the primary conversation artifact directory (`.gemini/clipboard_images/`) for the `agy.bin` artifact validator.
     * Saves a copy to `/tmp/clipboard_images/latest_image.png` and records the path in `latest_image_path.txt`. This is used by the smart `wl-paste` bash wrapper to intercept requests from headless `agy` processes.
  3. **Clipboard Injection:**
     * Attempts to pipe the image bytes to local `wl-copy` and `xclip` wrappers.
     * If the main display is active, iterates through `XDG_RUNTIME_DIR` sockets (`wayland-0`, `wayland-1`) and executes real `wl-copy` in the appropriate Wayland environment.
     * Optionally uses `wtype -M ctrl -M shift -k v` to dispatch host-level keystrokes.
  4. **Visual Feedback (TTY Injection):**
     * Generates a Kitty graphics escape sequence using `make_kitty_graphics_sequence()`.
     * Identifies the active pane's TTY (e.g. `/dev/pts/3`) and writes the sequence directly to the TTY file descriptor to display the image inline bypassing stdin.
  5. **Tmux Global Broadcast:**
     * Pauses for 0.5s to ensure the clipboard file I/O has settled.
     * Uses `tmux list-panes -a` to collect unique pane IDs across all sessions.
     * Broadcasts `tmux send-keys -t <pane_id> C-v` to every pane, ensuring the headless instance receives the paste shortcut regardless of active client misdirection.
  6. **Tmux Status Message:**
     * Triggers `tmux display-message` to show: `📷 Image synced to headless clipboard! agy processing attachment...` on the terminal status bar.

## 3. Supporting Infrastructure

* **HTML Interface:** A floating FAB button (`#image-fab-btn`) triggers a hidden `<input type="file" id="image-clipboard-picker" accept="image/*">` element.
* **Wrapper Script (`wl-paste` fallback):** Though external to the PWA code, the architecture depends on a wrapper at `~/.local/bin/wl-paste` that intercepts `agy` clipboard requests and serves `/tmp/clipboard_images/latest_image.png` if it was modified recently.
