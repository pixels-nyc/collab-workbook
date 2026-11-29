# `pixos waypipe` — First-Class Fleet Remote GUI

One entrypoint for all Waypipe remote-GUI workflows. Previously scattered
across `app waypipe`, raw `waypipe ssh`, `comfy_inspect --waypipe-host`,
and `pixos waypipe doctor`.

## Commands

| Command | What it does | Backed by |
|---|---|---|
| `pixos waypipe open <node> <app...>` | Open remote GUI app, auto-tuned (codec, compression, DRI) | `bus/waypipe_launcher.py:launch_waypipe_app` |
| `pixos waypipe launch <node> <app...>` | Alias of `open` (detached viewer) | same |
| `pixos waypipe ps [--json]` | List active sessions (D-Bus + local) | `list_active_sessions()` |
| `pixos waypipe kill <id>` | Terminate `wp-<pid>` or D-Bus session | `terminate_session()` |
| `pixos waypipe doctor …` | Fleet parity/health checker | `runtime/waypipe/waypipe_doctor.py` |

## Related entrypoints (unchanged, now documented)

- `app waypipe <app_id> [--node N]` — registry-based app launcher (`cli/bin/app`).
- `pixos colab comfy inspect <path> --waypipe-host H` — streams the viewer
  via `launch_waypipe_app` (falls back to raw `waypipe ssh` if the bus
  module is unavailable).
- `pixos colab comfy open --via HOST` — **port hop only** (`ssh -L`), no GUI
  streaming. Use `pixos waypipe open` when you want the remote windows locally.
- D-Bus service: `org.syscontrol.Waypipe` (`runtime/syscontrol/`).
- Design docs: `WAYPIPE_STABILITY_AND_UX.md`, `WAYPIPE_VIDEO_ARCHITECTURE.md`.

## Quick examples

```bash
pixos waypipe open bl foot                    # terminal on bl
pixos waypipe open zb "chromium --ozone-platform=wayland"
pixos waypipe ps
pixos waypipe kill wp-12345
pixos waypipe doctor --hosts bl,zb --json
```
