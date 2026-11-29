#!/usr/bin/env python3
"""colab_tui.py — Zero-dependency curses mission-control TUI for `pixos colab`.

3-pane layout (100% stdlib curses):
- Pane 1 (RUNTIMES): live GPU sessions, per-account or ALL.
- Pane 2 (HISTORY): boot telemetry + matrix priors; Enter serves a workflow.
- Pane 3 (FLOWS): flow pipeline queue with stage badges; Enter runs, a approves.
- Always-visible input bar ([i] or /): paste HF/Civitai URLs or quick commands.

Keys: Tab pane · 0-9 account · Enter act · i// input · a approve · f enqueue
      w serve · m model · o chrome-box · t tunnel · y copy · e cfg · l logs
      M matrix · b catalog · L launch URL · u/c/v up variants · d down · K reap
      r refresh · q/Esc quit.
"""

import argparse
import curses
import json
import os
import re
import subprocess
import sys
import threading
import time


def _safe_addnstr(win, y, x, text, n=None, attr=0):
    """Crash-proof curses write: clamps coords, avoids bottom-right cell.

    Call as (win, y, x, text[, maxlen[, attr]]). Never raises: wraps
    addnstr in try/except curses.error so a resize mid-draw or a tiny
    terminal can never kill the TUI.
    """
    try:
        h, w = win.getmaxyx()
    except Exception:
        return
    if h <= 0 or w <= 0:
        return
    if y < 0 or y >= h or x < 0 or x >= w - 1:
        return
    # Never write to the bottom-right corner cell (h-1, w-1): on some
    # terminals it auto-scrolls and raises or corrupts the screen.
    if y == h - 1 and x >= w - 1:
        return
    room = max(0, w - x - 1)
    if n is not None:
        try:
            max_len = max(0, min(int(n), room))
        except (TypeError, ValueError):
            max_len = room
    else:
        max_len = room
    if max_len <= 0:
        return
    try:
        win.addnstr(y, x, str(text), max_len, attr)
    except curses.error:
        pass


def _discover_accounts(colab_mod):
    """Return sorted list of known colab accounts from pix store + local dirs.

    The synthetic "default" bucket is hidden whenever real named accounts
    exist so the tab bar never shows a phantom [1] default entry.
    """
    accts = set()
    active = colab_mod.read_active_profile()
    if active:
        accts.add(active)
    pix = colab_mod._pix_store()
    if pix is not None:
        try:
            store = pix.load_store()
            for name, provs in store.get("accounts", {}).items():
                if isinstance(provs, dict) and "colab" in provs:
                    accts.add(name)
        except Exception:
            pass
    if os.path.isdir(colab_mod.PIX_COLAB_DIR):
        for entry in os.listdir(colab_mod.PIX_COLAB_DIR):
            if entry.startswith("__staging_"):
                continue
            full = os.path.join(colab_mod.PIX_COLAB_DIR, entry)
            if not os.path.isdir(full):
                continue
            # only list dirs holding real credentials (token or sessions)
            has_cred = (
                os.path.isfile(os.path.join(
                    full, "data", "python_keyring", "keyring_pass.cfg"))
                or os.path.isfile(os.path.join(full, "token.json"))
                or os.path.isfile(os.path.join(full, "sessions.json"))
            )
            if has_cred:
                accts.add(entry)
    accts.discard("drafts")
    ordered = sorted(accts)
    if len(ordered) > 1 and "default" in ordered:
        ordered.remove("default")
    return ordered or ["default"]


def _fetch_usage_summary(colab_mod, account):
    """Best-effort single-line summary from `colab usage` (never raises)."""
    try:
        out = subprocess.run(
            colab_mod._colab_cmd(["usage"], account if account != "default" else None),
            capture_output=True,
            text=True,
            timeout=6,
            env=colab_mod._account_env(account if account != "default" else None),
        )
        text = ((out.stdout or "") + " " + (out.stderr or "")).strip()
        m_bal = re.search(r"(\d+(?:\.\d+)?)\s*(?:compute\s+units?|CU|units?)", text, re.I)
        if m_bal:
            return f"{m_bal.group(1)} CU"
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        return first[:28] if first else "usage n/a"
    except Exception:
        return "usage n/a"


def _hub():
    return os.environ.get("PIX_COLAB_HUB")


def _collect_sessions(colab_mod, account, all_accounts=None, hub=None):
    """Return list of session dicts for `account` (or all when account == 'ALL').

    With a hub set, sessions come from the hub via
    `ssh <hub> "PIX_COLAB_HUB=local pixos colab status --json"`.
    """
    hub = hub if hub is not None else _hub()
    if hub:
        try:
            acct_flag = f"-a {account}" if account not in ("ALL", "default") else ""
            out = subprocess.run(
                ["ssh", "-o", "ConnectTimeout=3", hub,
                 f"PIX_COLAB_HUB=local pixos colab {acct_flag} status --json"],
                capture_output=True, text=True, timeout=6).stdout
            data = json.loads(out or "{}")
            rows = []
            for s in data.get("sessions", []):
                gpu = s.get("gpu") or "GPU"
                rate = colab_mod.CU_PER_HR.get(gpu, 0)
                ports = [str(p) for p in s.get("forwarded_ports", [])]
                attached = bool(ports)
                rows.append({
                    "account": s.get("hub_account", account if account != "ALL" else "hub"),
                    "name": s["name"], "gpu": gpu,
                    "rate_num": rate, "rate": f"~{rate:.1f}/h" if rate else "-",
                    "uptime_s": s.get("uptime_s"), "uptime": "-",
                    "burn": f"~{s.get('est_cu_burned', 0):.1f} CU" if s.get("est_cu_burned") else "-",
                    "ssh_host": s.get("ssh_host", ""), "ports_list": ports,
                    "ports": ",".join(f":{p}" for p in ports) or "-",
                    "attached": attached, "orphaned": not attached,
                    "health": "ATTACHED" if attached else "ORPHANED",
                })
            return rows
        except Exception:
            return []
    targets = all_accounts if account == "ALL" else [account]
    try:
        pgrep_out = subprocess.run(
            ["pgrep", "-a", "ssh"], capture_output=True, text=True, timeout=3
        ).stdout
    except Exception:
        pgrep_out = ""
    panes = colab_mod._mux_panes()

    # Fast path: single-account tabs read sessions.json directly instead of
    # spawning a `colab sessions` subprocess per account (the TUI fan-out
    # that piled up dozens of ~80MB interpreter processes).
    def _local_sessions(acct):
        acct_arg = None if acct == "default" else acct
        try:
            with open(colab_mod._sessions_file(acct_arg)) as f:
                raw = __import__("json").load(f)
            entries = raw.get("sessions", raw) if isinstance(raw, dict) else raw
            if isinstance(entries, dict):
                items = [(n, str((v or {}).get("gpu") or "")) for n, v in entries.items()]
            else:
                items = [(i["name"], str(i.get("gpu") or ""))
                         for i in entries if isinstance(i, dict) and i.get("name")]
            if items:
                return items
        except Exception:
            pass
        return colab_mod._load_sessions(acct_arg)

    if account == "ALL":
        # ALL tab fans out across accounts: run concurrently with a cap so
        # one slow/hung account can't stall the whole refresh.
        import concurrent.futures as _fut
        sessions_by_acct = {}
        with _fut.ThreadPoolExecutor(max_workers=max(1, len(targets))) as _ex:
            futs = {a: _ex.submit(_local_sessions, a) for a in targets}
            for a, _f in futs.items():
                try:
                    sessions_by_acct[a] = _f.result(timeout=22)
                except Exception:
                    sessions_by_acct[a] = []
    else:
        sessions_by_acct = {a: _local_sessions(a) for a in targets}
    rows = []
    for acct in targets:
        acct_arg = None if acct == "default" else acct
        for name, gpu in sessions_by_acct.get(acct, []):
            host = colab_mod._ssh_host(name, acct_arg)
            ports = colab_mod._forwarded_ports_for(host, pgrep_out)
            attached = bool(ports) or (host in panes)
            health = colab_mod.probe_http_health(ports[0]) if ports else ("ATTACHED" if attached else "ORPHANED")
            rate = colab_mod.CU_PER_HR.get(gpu, 0)
            up_s = colab_mod.session_uptime(name, acct_arg)
            up_txt = f"{up_s // 3600}h{(up_s % 3600) // 60:02d}m" if up_s else "-"
            rows.append({
                "account": acct,
                "name": name,
                "gpu": gpu or "GPU",
                "rate_num": rate,
                "rate": f"~{rate:.1f}/h" if rate else "-",
                "uptime_s": up_s,
                "uptime": up_txt,
                "burn": f"~{rate * up_s / 3600:.1f} CU" if up_s and rate else "-",
                "ssh_host": host,
                "ports_list": ports,
                "ports": ",".join(f":{p}" for p in ports) or "-",
                "attached": attached,
                "orphaned": not attached,
                "health": health,
            })
    return rows


def _collect_history(colab_mod):
    """Boot telemetry rows: (workflow, runtime, gpu, avg_s, runs, ok_pct, measured)."""
    rows = []
    try:
        from colab.telemetry import summarize_boots, format_duration
    except ImportError:
        try:
            from telemetry import summarize_boots, format_duration  # noqa
        except ImportError:
            return []
    try:
        summary = summarize_boots()
    except Exception:
        summary = {}
    for (wf, rt, gpu), st in sorted(summary.items()):
        avg = st.get("cold_avg_s") if st.get("cold_avg_s") is not None else st.get("avg_s")
        rows.append({
            "workflow": wf, "runtime": rt, "gpu": gpu,
            "avg_s": avg, "avg_txt": format_duration(avg) if avg else "-",
            "runs": st.get("runs", 0), "ok_pct": st.get("ok_pct", 0),
            "measured": True,
        })
    if not rows:
        # Day-1 priors from the matrix so the panel is useful before any run.
        try:
            from colab.telemetry import EST_BOOT_PRIORS_S
        except ImportError:
            try:
                from telemetry import EST_BOOT_PRIORS_S  # noqa
            except ImportError:
                EST_BOOT_PRIORS_S = {}
        for wf, cfg in sorted(colab_mod.load_workflows().items()):
            prior = EST_BOOT_PRIORS_S.get(cfg.get("runtime"), 120)
            rows.append({
                "workflow": wf, "runtime": cfg.get("runtime", "?"),
                "gpu": cfg.get("gpu", "?"), "avg_s": prior,
                "avg_txt": "~" + format_duration(prior),
                "runs": 0, "ok_pct": 0, "measured": False,
            })
    return rows


def _collect_services():
    """Warm service leases via queue_ctl (never raises; [] if unavailable)."""
    try:
        from compute.queue_ctl import list_services
    except ImportError:
        try:
            from compute.queue_ctl import list_services  # noqa
        except ImportError:
            return []
    try:
        return list_services()
    except Exception:
        return []


def _collect_queue_summary():
    """Cold batch-queue summary via queue_ctl (never raises; {} if unavailable)."""
    try:
        from compute.queue_ctl import queue_summary
    except ImportError:
        try:
            from compute.queue_ctl import queue_summary  # noqa
        except ImportError:
            return {}
    try:
        return queue_summary()
    except Exception:
        return {}


SCORER_CRITERIA = ("explicit", "realistic", "kinetically-correct",
                     "anatomically-correct", "correct-style",
                     "correct-subject", "IP-present", "IP-not-present",
                     "text-legible")


def scorer_toggle(selected, key):
    """Toggle a criterion with mutual exclusion; returns new sorted list.

    Pure helper (no curses) so unit tests can verify exclusion rules.
    """
    sel = set(selected)
    if key in sel:
        sel.discard(key)
    else:
        sel.add(key)
        if key == "IP-present":
            sel.discard("IP-not-present")
        elif key == "IP-not-present":
            sel.discard("IP-present")
    return sorted(sel)


def _estimate_bucket(bucket_items, gpu="L4"):
    """(eta_text, cu_text, boot_warn): lazy runtime_timing, fallback '—'.

    Never raises; returns placeholder when runtime_timing isn't merged.
    """
    try:
        from compute.runtime_timing import estimate_timing
    except ImportError:
        try:
            from runtime_timing import estimate_timing  # noqa
        except ImportError:
            return "—", "—", False
    try:
        est = estimate_timing(bucket_items, gpu=gpu)
        total_s = est.get("total_s") or est.get("eta_s") or 0
        cu = est.get("total_cu") or est.get("cu") or 0
        m, s = divmod(int(total_s), 60)
        eta = f"~{m}m{s:02d}s" if m else f"~{s}s"
        boot_pct = est.get("boot_overhead_pct", 0)
        return eta, f"{cu:.2f} CU", boot_pct > 60
    except Exception:
        return "—", "—", False


def _collect_jobs(colab_mod):
    """Flow queue jobs (never raises)."""
    try:
        from colab.flow import list_jobs
    except ImportError:
        try:
            from flow import list_jobs  # noqa
        except ImportError:
            return []
    try:
        return list_jobs()
    except Exception:
        return []


def _prompt_line(stdscr, prompt, default=""):
    """Single-line prompt at bottom of screen. Esc cancels (None); Enter accepts."""
    h, w = stdscr.getmaxyx()
    buf = list(default)
    curses.curs_set(1)
    try:
        while True:
            stdscr.move(h - 1, 0)
            stdscr.clrtoeol()
            shown = f"{prompt}: {''.join(buf)}"
            _safe_addnstr(stdscr, h - 1, 0, shown, max(1, w - 1), curses.A_BOLD)
            stdscr.refresh()
            ch = stdscr.getch()
            if ch in (27,):  # Esc
                return None
            if ch in (10, 13):  # Enter
                return "".join(buf).strip()
            if ch in (curses.KEY_BACKSPACE, 127, 8):
                if buf:
                    buf.pop()
            elif 32 <= ch <= 126:
                buf.append(chr(ch))
    finally:
        curses.curs_set(0)


def _run_outside_curses(stdscr, fn, pause=True):
    """Temporarily suspend curses to run interactive CLI / tmux / OAuth cleanly."""
    curses.def_prog_mode()
    curses.endwin()
    try:
        fn()
    except SystemExit as e:
        if e.code not in (None, 0):
            print(f"\n{e}", file=sys.stderr)
    except KeyboardInterrupt:
        print("\nInterrupted.")
    except Exception as e:
        print(f"\nerror: {e}", file=sys.stderr)
    if pause:
        try:
            input("\nPress Enter to return to pixos colab TUI...")
        except (EOFError, KeyboardInterrupt):
            pass
    curses.reset_prog_mode()
    stdscr.refresh()


def _fmt_uptime(up_s):
    if not up_s:
        return "-"
    return f"{up_s // 3600}h{(up_s % 3600) // 60:02d}m"


def _draw(stdscr, state):
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    if h < 14 or w < 50:
        _safe_addnstr(stdscr, 0, 0, "Terminal too small (need >= 50x14)", max(1, w - 1))
        stdscr.refresh()
        return

    c_hdr = curses.color_pair(1) | curses.A_BOLD
    c_sel = curses.color_pair(2) | curses.A_BOLD
    c_warn = curses.color_pair(3) | curses.A_BOLD
    c_ok = curses.color_pair(4)
    c_dim = curses.A_DIM
    c_focus = curses.color_pair(1) | curses.A_BOLD

    accounts = state["accounts"]
    acct = accounts[state["acct_idx"]]
    pane = state["pane"]

    # --- Line 0: header, per-account CU balances in ALL mode ---
    if acct == "ALL":
        bals = []
        for a in accounts:
            if a == "ALL":
                continue
            b = state["usage"].get(a)
            bals.append(f"{a}: {b}" if b else f"{a}: …")
        usage = " · ".join(bals) if bals else "…"
    else:
        usage = state["usage"].get(acct, "…")
    hub_tag = f"hub: {state.get('hub')}" if state.get("hub") else "hub: local"
    _safe_addnstr(stdscr, 0, 0, f" pixos colab ({hub_tag}) | {usage} "[:w - 1].ljust(w - 1), w - 1, c_hdr)

    # --- Line 1: account tabs ---
    x = 1
    for i, a in enumerate(accounts):
        tag = f"[{i}] {a}"
        attr = c_sel if i == state["acct_idx"] else c_dim
        if x + len(tag) + 2 < w:
            _safe_addnstr(stdscr, 1, x, tag, w - x - 1, attr)
            x += len(tag) + 3

    wide = w >= 100
    sep_y = 2
    _safe_addnstr(stdscr, sep_y, 0, "─" * (w - 1), w - 1, c_dim)

    # Pane geometry: runtimes left / history right when wide, stacked when narrow.
    # Bottom strip: flows, then feedback line, input bar, key legend (last 3 lines).
    flow_h = min(6, max(3, h // 5))
    hist_h = 0
    top_h = h - 3 - 2 - flow_h - 2  # header(2) + sep(1) + flows + feedback/input/keys(3)
    if wide:
        lw, rw = int(w * 0.55), w - int(w * 0.55) - 1
        rt_box = (3, 3 + top_h, 0, lw)
        hi_box = (3, 3 + top_h, lw + 1, w - 1)
    else:
        half = top_h // 2
        rt_box = (3, 3 + half, 0, w - 1)
        hi_box = (3 + half + 1, 3 + half + 1 + (top_h - half - 1), 0, w - 1)
        flow_h = max(3, flow_h - 1)
    flow_y0 = (hi_box[1] + 1) if not wide else (3 + top_h + 1)
    flow_y0 = min(flow_y0, h - 4 - 1)

    def _title(y, x0, label, focused):
        _safe_addnstr(stdscr, y, x0 + 1, label, w - x0 - 2, c_focus if focused else curses.A_BOLD)

    # --- Pane 1: LIVE SERVICES (Warm / On-Demand) ---
    y0, y1, x0, x1 = rt_box
    _title(y0, x0, "LIVE SERVICES (warm)" + (" (focused)" if pane == "runtimes" else ""), pane == "runtimes")
    sessions = state["sessions"]
    svc_by_session = {s.get("session"): s for s in state.get("services", [])}
    if not sessions:
        _safe_addnstr(stdscr, y0 + 1, x0 + 2, "idle — paste a link below or press [w]", x1 - x0 - 3, c_dim)
    else:
        _safe_addnstr(stdscr, y0 + 1, x0 + 2, f"{'SESSION':<16} {'GPU':<6} {'UP':<6} {'BURN':<8} {'PORTS':<10} HEALTH", x1 - x0 - 3, curses.A_BOLD)
        for idx, s in enumerate(sessions[:max(1, y1 - y0 - 2)]):
            y = y0 + 2 + idx
            if y > y1:
                break
            marker = ">" if (idx == state["row_idx"] and pane == "runtimes") else " "
            health = s.get("health", "-")
            if health == "READY":
                health = "READY ✓"
            elif health == "BOOTING" and s.get("ports") != "-":
                health = "BOOTING…"
            elif health == "BOOTING":
                # Elapsed vs expected boot time (fallback when unknown).
                up_s = s.get("uptime_s") or 0
                exp_s = None
                try:
                    from compute.runtime_timing import estimate_timing as _et
                except ImportError:
                    try:
                        from runtime_timing import estimate_timing as _et  # noqa
                    except ImportError:
                        _et = None
                if _et is not None:
                    try:
                        exp_s = (_et([{"model": s.get("gpu", "")}],
                                     gpu=s.get("gpu", "L4")) or {}).get("total_s")
                    except Exception:
                        exp_s = None
                if up_s and exp_s:
                    health = (f"BOOTING {up_s // 60}m{up_s % 60:02d}s/"
                              f"~{int(exp_s) // 60}m{int(exp_s) % 60:02d}s")
                elif up_s:
                    health = f"BOOTING {up_s // 60}m{up_s % 60:02d}s/…"
            acct_tag = f"{s.get('account', '')}:" if acct == "ALL" else ""
            lease = svc_by_session.get(s["name"])
            pin = f" [PIN:{lease['mode']}]" if lease and not lease.get("idle_expired") else ""
            line = f"{marker} {acct_tag}{s['name']:<14} {s['gpu']:<6} {s.get('uptime', '-'):<6} {s.get('burn', '-'):<8} {s['ports']:<10} {health}{pin}"
            if idx == state["row_idx"] and pane == "runtimes":
                attr = c_sel
            elif s["orphaned"]:
                attr = c_warn
            else:
                attr = c_ok
            _safe_addnstr(stdscr, y, x0 + 1, line, x1 - x0 - 2, attr)

    # --- Pane 2: FILE-TYPE BATCH QUEUES (Cold / 0 CU) or BOOT HISTORY ([H] toggles) ---
    y0, y1, x0, x1 = hi_box
    show_queues = state.get("pane2_mode", "queues") == "queues"
    p2_focused = pane in ("queues", "history")
    p2_title = ("FILE-TYPE BATCH QUEUES (cold/0CU) [H]=history"
                if show_queues else "RUNTIME & BOOT HISTORY [H]=queues")
    _title(y0, x0, p2_title + (" (focused)" if p2_focused else ""), p2_focused)
    if show_queues:
        qsum = state.get("queue_summary") or {}
        per_type = qsum.get("per_type", {})
        if not per_type:
            _safe_addnstr(stdscr, y0 + 1, x0 + 2, "[E] enqueue file/glob · queues empty (0 CU)", x1 - x0 - 3, c_dim)
        else:
            # VRAM fit summary (L4 default) so flush cost is visible pre-boot.
            vram_line = ""
            try:
                from compute.queue_ctl import build_batch_plan as _bp
            except ImportError:
                try:
                    from queue_ctl import build_batch_plan as _bp  # noqa
                except ImportError:
                    _bp = None
            try:
                from compute.model_mgr import plan_vram_pack as _pack
            except ImportError:
                try:
                    from model_mgr import plan_vram_pack as _pack  # noqa
                except ImportError:
                    _pack = None
            if _bp is not None and _pack is not None:
                try:
                    _pv = _pack(_bp())
                    vram_line = (f" · {_pv['model_loads']} load(s) L4 "
                                 f"{'OK' if not _pv['warnings'] else 'OOM!'}")
                except Exception:
                    pass
            _safe_addnstr(stdscr, y0 + 1, x0 + 2, f"{'FILE-TYPE':<15} {'QUEUED':>6} {'RUN':>4} {'DONE':>5} {'ERR':>4}{vram_line}"[:x1 - x0 - 2], x1 - x0 - 3, curses.A_BOLD)
            for idx, (ft, c) in enumerate(sorted(per_type.items())[:max(1, y1 - y0 - 2)]):
                y = y0 + 2 + idx
                if y > y1:
                    break
                marker = ">" if (idx == state["hist_idx"] and p2_focused) else " "
                line = f"{marker} {ft:<15} {c.get('queued', 0):>6} {c.get('running', 0):>4} {c.get('done', 0):>5} {c.get('error', 0):>4}"
                attr = c_sel if (idx == state["hist_idx"] and p2_focused) else c_dim
                _safe_addnstr(stdscr, y, x0 + 1, line, x1 - x0 - 2, attr)
                # ETA + cost per bucket on the line below when space allows.
                if y + 1 <= y1 and c.get("queued"):
                    try:
                        from compute.queue_ctl import list_queue as _lq
                    except ImportError:
                        try:
                            from queue_ctl import list_queue as _lq  # noqa
                        except ImportError:
                            _lq = None
                    if _lq is not None:
                        try:
                            items = _lq(file_type=ft, status="queued")
                            eta, cu, warn = _estimate_bucket(items)
                            el = f"    └ ETA {eta} · {cu}"
                            if warn:
                                el += " !boot>60%"
                            _safe_addnstr(stdscr, y + 1, x0 + 1, el, x1 - x0 - 2,
                                           c_warn if warn else c_dim)
                        except Exception:
                            pass
    else:
        hist = state["history"]
        _safe_addnstr(stdscr, y0 + 1, x0 + 2, f"{'WORKFLOW':<13} {'GPU':<5} {'AVG':<7} {'RUNS':>4} {'OK%':>4}", x1 - x0 - 3, curses.A_BOLD)
        for idx, r in enumerate(hist[:max(1, y1 - y0 - 2)]):
            y = y0 + 2 + idx
            if y > y1:
                break
            marker = ">" if (idx == state["hist_idx"] and pane in ("queues", "history")) else " "
            # avg_txt already carries "~" for unmeasured priors; don't add another.
            line = f"{marker} {r['workflow']:<13} {r['gpu']:<5} {r['avg_txt']:<6} {r['runs']:>4} {r['ok_pct']:>3}%"
            attr = c_sel if (idx == state["hist_idx"] and pane in ("queues", "history")) else (c_ok if r.get("measured") else c_dim)
            _safe_addnstr(stdscr, y, x0 + 1, line, x1 - x0 - 2, attr)

    # --- Pane 3: FLOW PIPELINE QUEUE ---
    _title(flow_y0, 0, "FLOW PIPELINE QUEUE" + (" (focused)" if pane == "flows" else ""), pane == "flows")
    jobs = state["jobs"]
    icons = {"done": "✓", "waiting_approval": "⏸", "error": "✗", "pending": "·"}
    if not jobs:
        _safe_addnstr(stdscr, flow_y0 + 1, 2, "(empty — [f] enqueue a flow job, 0 CU until run)", w - 3, c_dim)
    else:
        for idx, j in enumerate(jobs[:max(1, h - flow_y0 - 3 - 1)]):
            y = flow_y0 + 1 + idx
            if y >= h - 3:
                break
            marker = ">" if (idx == state["flow_idx"] and pane == "flows") else " "
            bar = " ".join(f"[{icons.get(s['status'], '?')} {s['id']}]" for s in j["stages"])
            line = f"{marker} {j['job_id']:<22} ({j.get('backend', 'colab')})  {bar}"
            attr = c_sel if (idx == state["flow_idx"] and pane == "flows") else 0
            _safe_addnstr(stdscr, y, 1, line, w - 2, attr)

    # --- Feedback line + input bar + key legend (last 3 lines) ---
    msg, kind = state.get("feedback") or (state.get("status", ""), "dim")
    fattr = c_ok if kind == "ok" else (c_warn if kind == "warn" else c_dim)
    if msg:
        _safe_addnstr(stdscr, h - 3, 1, f"Feedback: {msg}"[:w - 2], w - 2, fattr)
    if state.get("input_mode"):
        buf = "".join(state["input_buf"])
        _safe_addnstr(stdscr, h - 2, 0, f"> {buf}█"[:w - 1], w - 1, curses.A_BOLD)
    else:
        _safe_addnstr(stdscr, h - 2, 0, "> [i] Paste HF / Civitai URL or command (serve, draft, flow, down)", w - 1, c_dim)
    _safe_addnstr(stdscr, h - 1, 0, "[Tab] pane [H] queues/hist [P] pin [K] reap [E] enqueue [F] plan [S] matrix [q] quit"[:w - 1], w - 1, c_dim)
    stdscr.refresh()


def tui_socket_path():
    """Unix socket path for live TUI control (`tui-ctl`).

    Prefers $PIX_SOCKET_DIR, then $XDG_RUNTIME_DIR/pixos, then /tmp/pixos.
    Creates the parent dir (best effort) so the server can bind.
    """
    base = os.environ.get("PIX_SOCKET_DIR")
    if not base:
        xdg = os.environ.get("XDG_RUNTIME_DIR")
        base = os.path.join(xdg, "pixos") if xdg else "/tmp/pixos"
    try:
        os.makedirs(base, exist_ok=True)
    except Exception:
        pass
    return os.path.join(base, "colab-tui.sock")


def tui_ctl_send(payload, timeout=2.0):
    """Send a control payload to a running TUI; return the JSON reply dict.

    Raises SystemExit with a helpful message when no TUI is listening.
    """
    import socket as _sock
    path = tui_socket_path()
    try:
        s = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(path)
    except Exception:
        raise SystemExit(f"no colab TUI running (socket {path} unreachable)")
    try:
        s.sendall((json.dumps(payload) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        try:
            s.close()
        except Exception:
            pass
    try:
        return json.loads(buf.decode() or "{}")
    except Exception:
        raise SystemExit("colab TUI returned an unreadable reply")


def _start_ipc_server(ipc_queue):
    """Start a non-blocking Unix-socket IPC server (daemon thread).

    The socket thread NEVER calls curses: it only appends
    (req_dict, reply_box) to ipc_queue; the main curses loop drains the
    queue each frame, handles the request, and fills reply_box["reply"].
    Returns (stop_event, thread, socket_path).
    """
    import socket as _sock
    path = tui_socket_path()
    try:
        if os.path.exists(path):
            os.unlink(path)
    except Exception:
        pass
    srv = _sock.socket(_sock.AF_UNIX, _sock.SOCK_STREAM)
    try:
        srv.bind(path)
    except OSError:
        return None, None, path
    srv.listen(5)
    srv.settimeout(0.5)
    stop_ev = threading.Event()

    def _serve():
        while not stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except Exception:
                continue
            try:
                conn.settimeout(1.5)
                data = b""
                while not data.endswith(b"\n"):
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                try:
                    req = json.loads(data.decode() or "{}")
                except Exception:
                    req = {}
                reply_box = {}
                ipc_queue.append((req, reply_box))
                # Wait for the main loop to fill the reply (up to 1.5s).
                deadline = time.time() + 1.5
                while "reply" not in reply_box and time.time() < deadline:
                    time.sleep(0.02)
                reply = reply_box.get("reply", {"ok": False,
                                                "error": "tui busy"})
                try:
                    conn.sendall((json.dumps(reply) + "\n").encode())
                except Exception:
                    pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        try:
            srv.close()
        except Exception:
            pass

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    return stop_ev, t, path


def snapshot_state(colab_mod, account="ALL", hub=None):
    """Return the 3-pane state dict (hub/account/accounts/sessions/history/jobs).

    Headless: no TTY required.
    """
    accounts = ["ALL"] + _discover_accounts(colab_mod)
    acct = account if account in accounts else "ALL"
    all_accts = [a for a in accounts if a != "ALL"]
    try:
        sessions = _collect_sessions(colab_mod, acct, all_accts, hub=hub)
    except Exception:
        sessions = []
    try:
        history = _collect_history(colab_mod)
    except Exception:
        history = []
    try:
        jobs = _collect_jobs(colab_mod)
    except Exception:
        jobs = []
    try:
        services = _collect_services()
    except Exception:
        services = []
    try:
        queues = _collect_queue_summary()
    except Exception:
        queues = {}
    return {"hub": hub, "account": acct, "accounts": accounts,
            "sessions": sessions, "services": services, "queues": queues,
            "history": history, "jobs": jobs}


def run_tui(colab_mod, initial_account=None, hub=None, initial_pane="runtimes",
            prefill=None, focus_job=None, watch_job=None, snapshot=False):
    """Launch the interactive curses mission-control dashboard for `pixos colab`."""
    if snapshot:
        print(json.dumps(snapshot_state(colab_mod,
                                        initial_account or "ALL",
                                        hub=hub or _hub()), indent=2))
        return
    ipc_holder = {}
    hub = hub or _hub()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        colab_mod.cmd_status(argparse.Namespace(json=False, account=initial_account))
        return

    def _main(stdscr):
        curses.curs_set(0)
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_WHITE)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_GREEN, -1)
        stdscr.timeout(300)
        # Niri resize/tiling sends KEY_RESIZE: re-query getmaxyx() and
        # redraw on the next frame instead of crashing on stale geometry.
        try:
            stdscr.keypad(True)
        except curses.error:
            pass

        accounts = _discover_accounts(colab_mod)
        tabs = ["ALL"] + accounts
        # Bare launch ALWAYS opens on [0] ALL; only an explicit -a/--account
        # selects a tab (initial_account is that explicit flag, never the
        # active_profile fallback — see colab.main()).
        if initial_account in accounts:
            acct_idx = tabs.index(initial_account)
        else:
            acct_idx = 0
        state = {
            "accounts": tabs,
            "acct_idx": acct_idx,
            "pane": initial_pane if initial_pane in (
                "runtimes", "queues", "history", "flows") else "runtimes",
            "pane2_mode": "queues",
            "services": [],
            "queue_summary": {},
            "row_idx": 0,
            "hist_idx": 0,
            "flow_idx": 0,
            "sessions": [],
            "history": [],
            "jobs": [],
            "usage": {},
            "status": "",
            "feedback": ("Loading sessions…", "dim"),
            "last_refresh": 0.0,
            "hub": hub,
            "input_mode": False,
            "input_buf": [],
        }

        def _set_feedback(msg, kind="dim"):
            state["feedback"] = (msg, kind)

        def _fetch_all(acct, all_accts, want_usage, token):
            if token != state.get("refresh_token"):
                return
            try:
                rows = _collect_sessions(colab_mod, acct, all_accts, hub=state.get("hub"))
            except Exception:
                rows = []
            try:
                hist = _collect_history(colab_mod)
            except Exception:
                hist = []
            try:
                jobs = _collect_jobs(colab_mod)
            except Exception:
                jobs = []
            try:
                services = _collect_services()
            except Exception:
                services = []
            try:
                qsum = _collect_queue_summary()
            except Exception:
                qsum = {}
            if token != state.get("refresh_token"):
                return
            if state["accounts"][state["acct_idx"]] == acct:
                state["sessions"] = rows
                state["history"] = hist
                state["jobs"] = jobs
                state["services"] = services
                state["queue_summary"] = qsum
                if state["row_idx"] >= len(rows):
                    state["row_idx"] = max(0, len(rows) - 1)
                if state["hist_idx"] >= len(hist):
                    state["hist_idx"] = max(0, len(hist) - 1)
                if state["flow_idx"] >= len(jobs):
                    state["flow_idx"] = max(0, len(jobs) - 1)
                state["last_refresh"] = time.time()
                # ALWAYS clear the transient status; surface a sync summary.
                state["status"] = ""
                if state.get("feedback", (None,))[0] in (
                        "Loading sessions…", "Refreshing…", None):
                    _set_feedback(
                        f"Synced {len(rows)} runtime(s) · "
                        f"{len(jobs)} flow(s)", "dim")

        def refresh(fetch_usage=False):
            # Bump the generation token: any in-flight _fetch_all/_bg threads
            # from an older refresh become stale and discard their results
            # instead of piling up overlapping `colab` subprocesses.
            # In-flight guard: if the previous refresh is still running, skip
            # this one entirely rather than spawning a duplicate `colab`
            # subprocess storm on top of it.
            if state.get("refresh_in_flight"):
                return
            state["refresh_in_flight"] = True
            state["refresh_token"] = state.get("refresh_token", 0) + 1
            token = state["refresh_token"]
            orig_fetch_all = _fetch_all

            def _fetch_all_guarded(acct, all_accts, want_usage, tok):
                try:
                    orig_fetch_all(acct, all_accts, want_usage, tok)
                finally:
                    if tok == state.get("refresh_token"):
                        state["refresh_in_flight"] = False

            acct = state["accounts"][state["acct_idx"]]
            all_accts = [a for a in state["accounts"] if a != "ALL"]
            threading.Thread(target=_fetch_all_guarded,
                             args=(acct, all_accts, fetch_usage, token), daemon=True).start()
            _set_feedback("Refreshing…", "dim")
            if fetch_usage or acct not in state["usage"]:
                if acct == "ALL":
                    def _bg_all(a_list=tuple(all_accts), tok=token):
                        import concurrent.futures as _fut2
                        with _fut2.ThreadPoolExecutor(max_workers=max(1, len(a_list))) as _ex:
                            futs = {a: _ex.submit(_fetch_usage_summary, colab_mod, a)
                                    for a in a_list}
                            for a, _f in futs.items():
                                if tok != state.get("refresh_token"):
                                    return
                                try:
                                    state["usage"][a] = _f.result(timeout=10)
                                except Exception:
                                    state["usage"][a] = "usage n/a"
                        total = 0.0
                        for a in a_list:
                            m = re.search(r"([\d.]+)", state["usage"].get(a, "") or "")
                            if m:
                                total += float(m.group(1))
                        if tok == state.get("refresh_token"):
                            state["usage"]["ALL"] = f"{total:.1f} CU total"
                    threading.Thread(target=_bg_all, daemon=True).start()
                else:
                    def _bg(a=acct, tok=token):
                        usage = _fetch_usage_summary(colab_mod, a)
                        if tok == state.get("refresh_token"):
                            state["usage"][a] = usage
                    threading.Thread(target=_bg, daemon=True).start()

        def _do_serve(target, s_account):
            hub_host = state.get("hub")
            if hub_host:
                _run_outside_curses(
                    stdscr,
                    lambda: colab_mod.delegate_to_hub(hub_host, ["serve", target]),
                )
            else:
                _run_outside_curses(
                    stdscr,
                    lambda: colab_mod.cmd_serve(
                        argparse.Namespace(target=target, session=None, gpu=None,
                                           port=None, yes=False, account=s_account)),
                )
            refresh(fetch_usage=True)

        def _dispatch_input(text):
            s = (text or "").strip()
            if not s:
                return
            acct = state["accounts"][state["acct_idx"]]
            acct_arg = None if acct in ("default", "ALL") else acct
            sel = state["sessions"][state["row_idx"]] if state["sessions"] else None
            s_account = sel.get("account") if sel else acct_arg
            if s_account == "ALL":
                s_account = None
            hub_host = state.get("hub")
            if "huggingface.co/" in s or "civitai.com/" in s or "civitai.red/" in s:
                try:
                    from colab import launch as _launch
                    kind, ref = _launch.classify_url(s)
                except Exception as e:
                    _set_feedback(f"Cannot classify URL: {e}", "warn")
                    return
                _set_feedback(
                    f"Detected {kind}: [d]raft 0-CU .ipynb · [l]aunch live GPU · [m]odel pre-flight",
                    "ok")
                _draw(stdscr, state)
                stdscr.timeout(-1)
                try:
                    k = stdscr.getch()
                finally:
                    stdscr.timeout(300)
                if k in (27, ord("q")):
                    _set_feedback("URL dispatch cancelled.", "dim")
                    return
                c = chr(k).lower() if 0 <= k < 256 else ""
                if c == "d":
                    try:
                        from colab import launch as _launch2
                        res = _launch2.draft_notebook(s, colab_mod)
                        _set_feedback(f"Drafted {res.get('notebook_path')}", "ok")
                    except SystemExit as e:
                        _set_feedback(f"Draft blocked: {e}", "warn")
                    except Exception as e:
                        _set_feedback(f"Draft failed: {e}", "warn")
                elif c == "l":
                    if hub_host:
                        _run_outside_curses(
                            stdscr, lambda: colab_mod.delegate_to_hub(
                                hub_host, ["launch", s, "--notebook"]))
                    else:
                        _run_outside_curses(
                            stdscr, lambda: _launch.launch_url(
                                s, colab_mod, notebook=True, account=s_account))
                    _set_feedback("Launched — watching for READY ✓", "ok")
                    refresh(fetch_usage=True)
                elif c == "m":
                    try:
                        _run_outside_curses(
                            stdscr, lambda: colab_mod.cmd_model(
                                argparse.Namespace(repo=s, json=False)))
                    except SystemExit as e:
                        _set_feedback(f"Pre-flight: {e}", "warn")
                else:
                    _set_feedback("URL dispatch cancelled.", "dim")
                return
            parts = s.split()
            verb = parts[0].lower()
            rest = parts[1:]
            if verb == "serve" and rest:
                _do_serve(rest[0], s_account)
                _set_feedback(f"Serving {rest[0]}…", "ok")
            elif verb == "draft" and rest:
                try:
                    from colab import launch as _launch3
                    res = _launch3.draft_notebook(rest[0], colab_mod)
                    _set_feedback(f"Drafted {res.get('notebook_path')}", "ok")
                except SystemExit as e:
                    _set_feedback(f"Draft blocked: {e}", "warn")
                except Exception as e:
                    _set_feedback(f"Draft failed: {e}", "warn")
            elif verb == "down" and rest:
                tgt = rest[0]
                _run_outside_curses(
                    stdscr, lambda: colab_mod.cmd_down(
                        argparse.Namespace(name=None if tgt == "all" else tgt,
                                           all=(tgt == "all"), idle=None,
                                           account=s_account)))
                _set_feedback(f"Stopped {tgt}.", "ok")
                refresh(fetch_usage=True)
            elif verb == "approve" and rest:
                try:
                    from colab.flow import approve_job
                    approve_job(rest[0])
                    _set_feedback(f"Approved gate for {rest[0]}", "ok")
                except SystemExit as e:
                    _set_feedback(str(e), "warn")
                except Exception as e:
                    _set_feedback(f"Approve failed: {e}", "warn")
            elif verb == "quota":
                refresh(fetch_usage=True)
                _set_feedback("Refreshing CU balances…", "dim")
            elif verb == "flow" and rest and rest[0] == "status":
                _set_feedback(f"{len(state['jobs'])} flow job(s) queued", "dim")
            elif verb == "help":
                _set_feedback("serve <t> · draft <url> · down <n|all> · approve <job> · quota · flow status", "dim")
            else:
                _set_feedback(f"Unknown command '{verb}' (try help)", "warn")

        # Open path: sessions only, no usage subprocesses. Usage (the
        # per-account `colab usage` storm) loads lazily in the background
        # and on explicit quota/r/manual refresh.
        refresh(fetch_usage=False)
        prev_health = {}
        if prefill:
            state["input_mode"] = True
            state["input_buf"] = list(prefill)
            _set_feedback("Prefilled via CLI — Enter to dispatch, Esc to cancel",
                          "dim")
        if focus_job:
            state["pending_focus_job"] = focus_job
            state["pane"] = "flows"
        # Live control socket (`tui-ctl`); drained every frame below.
        ipc_queue = []
        _ipc_stop, _ipc_thread, _ipc_path = _start_ipc_server(ipc_queue)
        ipc_holder.update(stop=_ipc_stop, path=_ipc_path)

        def _drain_ipc():
            while ipc_queue:
                req, reply_box = ipc_queue.pop(0)
                cmd = (req.get("cmd") or "").lower()
                if cmd == "focus" and req.get("pane") in (
                        "runtimes", "queues", "history", "flows"):
                    state["pane"] = req["pane"]
                    if req["pane"] in ("queues", "history"):
                        state["pane2_mode"] = req["pane"]
                    reply_box["reply"] = {"ok": True, "pane": state["pane"]}
                elif cmd == "feedback":
                    _set_feedback(req.get("msg", ""),
                                  req.get("kind", "dim"))
                    reply_box["reply"] = {"ok": True}
                elif cmd == "inject":
                    state["input_mode"] = True
                    state["input_buf"] = list(req.get("text", ""))
                    _set_feedback("Injected via CLI — Enter to dispatch, "
                                  "Esc to cancel", "dim")
                    reply_box["reply"] = {"ok": True}
                elif cmd == "switch_account":
                    acct = req.get("account")
                    if acct in state["accounts"]:
                        state["acct_idx"] = state["accounts"].index(acct)
                        refresh(fetch_usage=True)
                        reply_box["reply"] = {"ok": True,
                                              "account": acct}
                    else:
                        reply_box["reply"] = {"ok": False,
                                              "error": f"unknown account {acct!r}"}
                elif cmd == "refresh":
                    refresh(fetch_usage=True)
                    reply_box["reply"] = {"ok": True}
                elif cmd == "reap_expired":
                    try:
                        from compute.queue_ctl import reap_expired_services
                    except ImportError:
                        try:
                            from queue_ctl import (  # noqa
                                reap_expired_services)
                        except ImportError:
                            reap_expired_services = None
                    if reap_expired_services is None:
                        reply_box["reply"] = {"ok": False,
                                              "error": "queue_ctl unavailable"}
                    else:
                        res = reap_expired_services(dry_run=False)
                        _set_feedback(
                            f"Reaped {len(res['reaped'])} expired lease(s); "
                            f"kept {len(res['kept_protected'])} protected",
                            "ok" if res["reaped"] else "dim")
                        reply_box["reply"] = {"ok": True, **res}
                elif cmd == "snapshot":
                    reply_box["reply"] = {"ok": True,
                                          "pane": state.get("pane"),
                                          "account": state["accounts"][state["acct_idx"]],
                                          "accounts": state["accounts"],
                                          "sessions": state["sessions"],
                                          "jobs": state["jobs"],
                                          "feedback": state.get("feedback")}
                else:
                    reply_box["reply"] = {"ok": False,
                                          "error": f"unknown cmd {cmd!r}"}

        while True:
            _drain_ipc()
            if watch_job and state.get("jobs"):
                for _j in state["jobs"]:
                    if str(_j.get("id")) == str(watch_job):
                        stages = _j.get("stages") or []
                        if stages and all(
                                str(st.get("status", "")).lower() in (
                                    "done", "waiting_approval", "error")
                                for st in stages):
                            _set_feedback(f"Job {watch_job} settled.", "ok")
                            try:
                                if _ipc_stop is not None:
                                    _ipc_stop.set()
                            finally:
                                try:
                                    if os.path.exists(_ipc_path):
                                        os.unlink(_ipc_path)
                                except Exception:
                                    pass
                            return
            if focus_job and state.get("jobs") and \
                    state.get("pending_focus_job"):
                for _i, _j in enumerate(state["jobs"]):
                    if str(_j.get("id")) == str(focus_job):
                        state["flow_idx"] = _i
                        state.pop("pending_focus_job", None)
                        break
            if time.time() - state["last_refresh"] > 30.0:
                refresh()
            for s in state["sessions"]:
                key = (s.get("account"), s["name"])
                hh = s.get("health")
                if prev_health.get(key) == "BOOTING" and hh == "READY":
                    ports = s.get("ports_list") or []
                    url = f"http://localhost:{ports[0]}" if ports else ""
                    import shutil as _sh
                    if _sh.which("notify-send"):
                        subprocess.run(["notify-send", "pixos colab",
                                        f"{s['name']} READY at {url}" or s['name']],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    _set_feedback(f"{s['name']} is READY ✓ {url}", "ok")
                if hh in ("READY", "BOOTING"):
                    prev_health[key] = hh
            _draw(stdscr, state)

            if state.get("input_mode"):
                curses.curs_set(1)
                ch = stdscr.getch()
                curses.curs_set(0)
                if ch in (27,):
                    state["input_mode"] = False
                    state["input_buf"] = []
                elif ch in (10, 13):
                    text = "".join(state["input_buf"])
                    state["input_mode"] = False
                    state["input_buf"] = []
                    if text.strip():
                        _dispatch_input(text)
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    if state["input_buf"]:
                        state["input_buf"].pop()
                elif 32 <= ch <= 126:
                    state["input_buf"].append(chr(ch))
                continue

            ch = stdscr.getch()
            if ch == -1:
                continue
            if ch == curses.KEY_RESIZE:
                # Terminal resized (Niri tiling): geometry is re-queried
                # inside _draw() via getmaxyx(); just redraw cleanly.
                _draw(stdscr, state)
                continue

            acct = state["accounts"][state["acct_idx"]]
            acct_arg = None if acct in ("default", "ALL") else acct
            sel = state["sessions"][state["row_idx"]] if state["sessions"] else None
            sel_acct = (sel or {}).get("account", acct)
            if sel_acct == "ALL":
                sel_acct = acct
            sel_acct_arg = None if sel_acct == "default" else sel_acct
            pane = state["pane"]

            if ch in (ord("q"), 27):
                break
            elif ch == 9:  # Tab: cycle pane focus
                order = ("runtimes", "queues", "flows")
                state["pane"] = order[(order.index(pane) + 1) % len(order)]
                if state["pane"] == "queues":
                    state["pane2_mode"] = "queues"
            elif ch in (ord("H"),) :
                # Toggle pane 2 between batch queues and boot history.
                state["pane2_mode"] = ("history" if state.get("pane2_mode") == "queues"
                                       else "queues")
                state["pane"] = state["pane2_mode"]
                state["hist_idx"] = 0
            elif ch == ord("P") and sel:
                try:
                    from compute.queue_ctl import (is_protected, pin_service,
                                                 unpin_service)
                except ImportError:
                    try:
                        from compute.queue_ctl import (is_protected, pin_service,  # noqa
                                               unpin_service)
                    except ImportError:
                        _set_feedback("queue_ctl unavailable", "warn")
                        is_protected = pin_service = unpin_service = None
                if pin_service is not None:
                    if is_protected(sel["name"]):
                        unpin_service(sel["name"])
                        _set_feedback(f"Unpinned {sel['name']}", "ok")
                    else:
                        mode = _prompt_line(stdscr, "Pin mode (inpaint/llm/space/rig/comfy)",
                                           "inpaint") or "inpaint"
                        mode = mode.strip() or "inpaint"
                        try:
                            pin_service(sel["name"], mode,
                                        port=(sel.get("ports_list") or [None])[0])
                            _set_feedback(f"Pinned {sel['name']} [{mode}]", "ok")
                        except ValueError as e:
                            _set_feedback(str(e), "warn")
                    refresh()
            elif ch == ord("E"):
                path = _prompt_line(stdscr, "Enqueue file/glob")
                if path:
                    op = _prompt_line(stdscr, "Op (e.g. decimate, grade)", "") or ""
                    try:
                        from compute.queue_ctl import enqueue_item
                    except ImportError:
                        try:
                            from compute.queue_ctl import enqueue_item  # noqa
                        except ImportError:
                            enqueue_item = None
                    if enqueue_item is None:
                        _set_feedback("queue_ctl unavailable", "warn")
                    else:
                        import glob as _g
                        n = 0
                        for m in (_g.glob(path) or [path]):
                            enqueue_item(m, op.strip()); n += 1
                        _set_feedback(f"Enqueued {n} item(s) at 0 CU", "ok")
                    refresh()
            elif ch == ord("F"):
                # Flush: dry-run preview first, real flush outside curses.
                try:
                    from compute.queue_ctl import flush_queue
                except ImportError:
                    try:
                        from queue_ctl import flush_queue  # noqa
                    except ImportError:
                        flush_queue = None
                if flush_queue is None:
                    _set_feedback("queue_ctl unavailable", "warn")
                else:
                    prev = flush_queue(dry_run=True)
                    _run_outside_curses(
                        stdscr,
                        lambda: print(json.dumps(
                            flush_queue(), indent=2)))
                    refresh()
                    _set_feedback(
                        f"Flushed {len(prev.get('groups', []))} group(s); "
                        f"see output above", "ok")
            elif ch == ord("X"):
                # Cancel oldest queued item in the focused bucket.
                try:
                    from compute.queue_ctl import (cancel_item, list_queue,
                                                   queue_summary)
                except ImportError:
                    try:
                        from queue_ctl import (cancel_item, list_queue,  # noqa
                                               queue_summary)
                    except ImportError:
                        cancel_item = list_queue = queue_summary = None
                if cancel_item is None:
                    _set_feedback("queue_ctl unavailable", "warn")
                else:
                    fts = sorted((queue_summary() or {}).get("per_type", {}))
                    ft = (fts[min(state.get("hist_idx", 0), len(fts) - 1)]
                          if fts else None)
                    rows = list_queue(file_type=ft, status="queued")
                    if rows:
                        cancel_item(rows[0]["id"])
                        _set_feedback(f"Cancelled {rows[0]['id']} "
                                      f"[{rows[0].get('file_type')}]", "ok")
                    else:
                        _set_feedback("Nothing queued to cancel", "dim")
                    refresh()
            elif ch == ord("R"):
                # Interactive output criteria scorer ([1-9] toggle, Enter rates).
                toggled = []
                while True:
                    stdscr.erase()
                    h, w = stdscr.getmaxyx()
                    _safe_addnstr(stdscr, 0, 0, " Quick-scorer  ([1-9] toggle · Enter rate · q/Esc cancel) ", w - 1, curses.A_BOLD)
                    for i, crit in enumerate(SCORER_CRITERIA):
                        mark = "●" if crit in toggled else "○"
                        ln = f"  [{i + 1}] [{mark}] {crit}"
                        _safe_addnstr(stdscr, 2 + i, 2, ln, w - 3,
                                       curses.A_REVERSE if crit in toggled else 0)
                    _safe_addnstr(stdscr, 2 + len(SCORER_CRITERIA) + 1, 2,
                                   f"selected: {', '.join(toggled) or '—'}", w - 3, c_dim)
                    stdscr.refresh()
                    k = stdscr.getch()
                    if k in (ord("q"), 27):
                        toggled = None
                        break
                    elif ord("1") <= k <= ord("9"):
                        idx = k - ord("1")
                        if idx < len(SCORER_CRITERIA):
                            toggled = scorer_toggle(
                                toggled, SCORER_CRITERIA[idx])
                    elif k in (10, 13):
                        break
                if toggled is not None:
                    rating = _prompt_line(stdscr, "Overall rating 1-5")
                    if rating is not None and rating.strip() in "12345":
                        note = _prompt_line(stdscr, "Short note (optional)", "") or ""
                        try:
                            from compute.eval_tracker import record_eval_outcome
                        except ImportError:
                            try:
                                from eval_tracker import (  # noqa
                                    record_eval_outcome)
                            except ImportError:
                                record_eval_outcome = None
                        if record_eval_outcome is None:
                            _set_feedback("eval_tracker unavailable", "warn")
                        else:
                            target = (sel["name"] if sel else None) or "manual"
                            try:
                                import sqlite3 as _sq
                                _con = _sq.connect(os.environ.get(
                                    "PIXOS_CATALOG_DB", ":memory:"))
                                record_eval_outcome(
                                    _con, target, "tui-quick-score", "pass",
                                    user_rating=int(rating.strip()),
                                    user_notes=note.strip(),
                                    criteria_tags=tuple(toggled))
                                _con.close()
                                _set_feedback(
                                    f"Scored {target} {rating.strip()}/5 "
                                    f"[{', '.join(toggled) or 'no tags'}]", "ok")
                            except Exception as e:
                                _set_feedback(f"Score failed: {e}", "warn")
                    else:
                        _set_feedback("Scoring cancelled", "dim")
            elif ch == ord("W"):
                # Model Weight Manager overlay (scrollable, q/Esc/W exits).
                try:
                    from compute.model_mgr import (plan_vram_pack,
                                                   prune_candidates,
                                                   scan_weights)
                except ImportError:
                    try:
                        from model_mgr import (plan_vram_pack,  # noqa
                                               prune_candidates, scan_weights)
                    except ImportError:
                        scan_weights = None
                if scan_weights is None:
                    _set_feedback("model_mgr unavailable", "warn")
                else:
                    weights = scan_weights()
                    off = 0
                    while True:
                        stdscr.erase()
                        h, w = stdscr.getmaxyx()
                        _safe_addnstr(stdscr, 0, 0, " Model weights  ([p] prune preview · q/Esc/W back) ", w - 1, curses.A_BOLD)
                        _safe_addnstr(stdscr, 1, 0, f"{'NAME':<28} {'FORMAT':<10} {'SIZE':>8} {'LOCK':<16} PATH", w - 1, curses.A_BOLD)
                        max_off = max(0, len(weights) - (h - 3))
                        off = max(0, min(off, max_off))
                        for i, wt in enumerate(weights[off:off + h - 3]):
                            lock = (f"LOCKED({wt['locked_by']})"
                                    if wt.get("locked_by") else "FREE")
                            ln = (f"{wt['name'][:28]:<28} {wt['format']:<10} "
                                  f"{wt['size_gb']:>7.2f}G {lock[:16]:<16} {wt['path']}")
                            _safe_addnstr(stdscr, 2 + i, 0, ln, w - 1,
                                           curses.A_REVERSE if wt.get("locked_by") else 0)
                        stdscr.refresh()
                        k = stdscr.getch()
                        if k in (ord("q"), 27, ord("W")):
                            break
                        elif k == ord("p"):
                            prev = prune_candidates(apply=False)
                            _set_feedback(
                                f"Prune preview: {len(prev['candidates'])} candidate(s), "
                                f"would free {prev['would_free_gb']:.1f}G, "
                                f"locked kept {prev['locked_kept']} [dry-run]", "dim")
                        elif k == curses.KEY_UP and off > 0:
                            off -= 1
                        elif k == curses.KEY_DOWN:
                            off += 1
            elif ch == ord("S"):
                # App Capability Matrix: live manifest.json + binary presence.
                import shutil as _sh2
                roots = [os.path.join(os.path.dirname(
                    os.path.dirname(os.path.dirname(__file__))), "apps"),
                    "apps", "/home/super/pixos/apps"]
                apps = ["photocraft", "artcraft", "blender",
                        "comfy-ui", "godot"]
                lines = ["App Capability Matrix (manifest + binary):"]
                for app in apps:
                    man, bins, present = None, [], []
                    for rt in roots:
                        mp = os.path.join(rt, app, "manifest.json")
                        if os.path.isfile(mp):
                            try:
                                man = json.load(open(mp))
                                break
                            except Exception:
                                pass
                    if man:
                        bins = man.get("binaries", [])
                        present = [b for b in bins if _sh2.which(b)]
                        ops = len(man.get("operations", []))
                        lines.append(f"  {app:<12} ops={ops:<3} "
                                     f"bin={','.join(bins) or '-'} "
                                     f"{'OK' if present else 'missing'}")
                    else:
                        lines.append(f"  {app:<12} no manifest")
                _set_feedback(" | ".join(lines[1:3]), "dim")
                _run_outside_curses(
                    stdscr, lambda: print("\n".join(lines)))
            elif ch == ord("0"):
                state["acct_idx"] = 0
                state["row_idx"] = 0
                refresh(fetch_usage=True)
            elif ord("1") <= ch <= ord("9"):
                idx = ch - ord("1") + 1
                if idx < len(state["accounts"]):
                    state["acct_idx"] = idx
                    state["row_idx"] = 0
                    refresh(fetch_usage=True)
            elif ch in (ord("i"), ord("/")):
                state["input_mode"] = True
                state["input_buf"] = []
            elif ch in (curses.KEY_UP, ord("k")):
                if pane in ("queues", "history") and state["history"]:
                    state["hist_idx"] = (state["hist_idx"] - 1) % len(state["history"])
                elif pane == "flows" and state["jobs"]:
                    state["flow_idx"] = (state["flow_idx"] - 1) % len(state["jobs"])
                elif state["sessions"]:
                    state["row_idx"] = (state["row_idx"] - 1) % len(state["sessions"])
            elif ch in (curses.KEY_DOWN, ord("j")):
                if pane in ("queues", "history") and state["history"]:
                    state["hist_idx"] = (state["hist_idx"] + 1) % len(state["history"])
                elif pane == "flows" and state["jobs"]:
                    state["flow_idx"] = (state["flow_idx"] + 1) % len(state["jobs"])
                elif state["sessions"]:
                    state["row_idx"] = (state["row_idx"] + 1) % len(state["sessions"])
            elif ch == ord("r"):
                _set_feedback("Refreshing…", "dim")
                refresh(fetch_usage=True)
            elif ch in (10, 13):  # Enter: act on focused pane
                if pane in ("queues", "history") and state["history"]:
                    hrow = state["history"][state["hist_idx"]]
                    _do_serve(hrow["workflow"], acct_arg)
                    _set_feedback(f"Serving {hrow['workflow']}…", "ok")
                elif pane == "flows" and state["jobs"]:
                    job = state["jobs"][state["flow_idx"]]
                    try:
                        from colab.flow import run_job
                        _run_outside_curses(
                            stdscr, lambda: run_job(job["job_id"]))
                        _set_feedback(f"Ran {job['job_id']}", "ok")
                    except Exception as e:
                        _set_feedback(f"Flow run: {e}", "warn")
                    refresh()
                elif sel:
                    hub_host = state.get("hub")
                    if hub_host:
                        _run_outside_curses(
                            stdscr,
                            lambda: subprocess.run(
                                ["ssh", "-t", hub_host,
                                 f"PIX_COLAB_HUB=local pixos colab mux {sel['name']}"]),
                            pause=False,
                        )
                    else:
                        _run_outside_curses(
                            stdscr,
                            lambda: colab_mod.cmd_mux(
                                argparse.Namespace(name=sel["name"], account=sel_acct_arg),
                                use_exec=False),
                            pause=False,
                        )
                    refresh()
            elif ch == ord("a") and pane == "flows" and state["jobs"]:
                job = state["jobs"][state["flow_idx"]]
                try:
                    from colab.flow import approve_job
                    approve_job(job["job_id"])
                    _set_feedback(f"Approved gate for {job['job_id']}", "ok")
                except SystemExit as e:
                    _set_feedback(str(e), "warn")
                except Exception as e:
                    _set_feedback(f"Approve failed: {e}", "warn")
                refresh()
            elif ch == ord("f"):
                flow_file = _prompt_line(stdscr, "flow.json path", "flow.json")
                if flow_file:
                    prompt = _prompt_line(stdscr, "Asset prompt") or ""
                    if prompt:
                        try:
                            from colab.flow import enqueue_job
                            job = enqueue_job(flow_file, prompt)
                            _set_feedback(f"Queued {job['job_id']} (0 CU)", "ok")
                        except Exception as e:
                            _set_feedback(f"Enqueue failed: {e}", "warn")
                        refresh()
            elif ch == ord("u"):
                name = _prompt_line(stdscr, "New session name", "work")
                if name:
                    gpu = _prompt_line(stdscr, "GPU (T4/L4/A100)", "L4") or "L4"
                    _run_outside_curses(
                        stdscr,
                        lambda: colab_mod.cmd_up(
                            argparse.Namespace(
                                name=name, gpu=gpu.upper(), high_mem=False,
                                mount_drive=True, account=acct_arg,
                            )
                        ),
                    )
                    refresh(fetch_usage=True)
            elif ch == ord("c"):
                gpu = _prompt_line(stdscr, "Coder GPU (A100/L4)", "A100") or "A100"
                _run_outside_curses(
                    stdscr,
                    lambda: colab_mod.cmd_coder(
                        argparse.Namespace(
                            gpu=gpu.upper(),
                            model="Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8",
                            port=8000, yes=False, account=acct_arg,
                        )
                    ),
                )
                refresh(fetch_usage=True)
            elif ch == ord("v"):
                gpu = _prompt_line(stdscr, "Creative ComfyUI GPU (L4/A100)", "L4") or "L4"
                _run_outside_curses(
                    stdscr,
                    lambda: colab_mod.cmd_creative(
                        argparse.Namespace(gpu=gpu.upper(), comfyui=True, account=acct_arg)
                    ),
                )
                refresh(fetch_usage=True)
            elif ch == ord("m"):
                repo = _prompt_line(stdscr, "HF repo or URL", "Tongyi-MAI/Z-Image-Turbo")
                if repo:
                    _run_outside_curses(
                        stdscr,
                        lambda: colab_mod.cmd_model(argparse.Namespace(repo=repo, json=False)),
                    )
            elif ch == ord("o") and sel:
                ports = [p.lstrip(":") for p in sel["ports"].split(",") if p.startswith(":")]
                if ports:
                    hub_host = state.get("hub") or _hub()
                    if hub_host:
                        colab_mod.ensure_hub_port_hop(hub_host, int(ports[0]))
                    url = f"http://localhost:{ports[0]}"
                    colab_mod._chromebox(["open", f"colab_{sel_acct}", url])
                    _set_feedback(f"Opened {url} in chrome-box (colab_{sel_acct})", "ok")
                else:
                    out = subprocess.run(
                        colab_mod._colab_cmd(["url", "-s", sel["name"]], sel_acct_arg),
                        capture_output=True, text=True, env=colab_mod._account_env(sel_acct_arg),
                    )
                    mm = re.search(r"https?://\S+", (out.stdout or "") + " " + (out.stderr or ""))
                    if mm:
                        colab_mod._chromebox(["open", f"colab_{sel_acct}", mm.group(0)])
                        _set_feedback(f"Opened Colab URL in chrome-box (colab_{sel_acct})", "ok")
                    else:
                        _set_feedback("No forwarded port or Colab URL found.", "warn")
            elif ch == ord("d") and sel:
                hub_host = state.get("hub")
                if hub_host:
                    _run_outside_curses(
                        stdscr,
                        lambda: colab_mod.delegate_to_hub(hub_host, ["down", sel["name"]]),
                    )
                else:
                    _run_outside_curses(
                        stdscr,
                        lambda: colab_mod.cmd_down(
                            argparse.Namespace(name=sel["name"], all=False, idle=None, account=sel_acct_arg)
                        ),
                    )
                refresh(fetch_usage=True)
            elif ch == ord("K"):
                # Reap unpinned only: pinned warm services are protected.
                try:
                    from compute.queue_ctl import is_protected as _prot
                except ImportError:
                    try:
                        from compute.queue_ctl import is_protected as _prot  # noqa
                    except ImportError:
                        _prot = lambda _s: False
                pinned = [s["name"] for s in state["sessions"]
                          if _prot(s["name"])]
                if pinned:
                    _set_feedback(f"Reap skipped {len(pinned)} pinned: "
                                  + ", ".join(pinned[:4]), "warn")
                else:
                    hub_host = state.get("hub")
                    if hub_host:
                        _run_outside_curses(
                            stdscr,
                            lambda: colab_mod.delegate_to_hub(hub_host, ["down", "--all", "--idle", "0"]),
                        )
                    else:
                        _run_outside_curses(
                            stdscr,
                            lambda: colab_mod.cmd_down(
                                argparse.Namespace(name=None, all=True, idle=0, account=sel_acct_arg if sel else acct_arg)
                            ),
                        )
                    refresh(fetch_usage=True)
            elif ch == ord("w"):
                wfs = colab_mod.load_workflows()
                names = sorted(wfs)
                try:
                    from colab.telemetry import summarize_boots, format_duration
                    boots = summarize_boots()
                except Exception:
                    boots, format_duration = {}, (lambda s: f"{s}s")
                def _avg(n):
                    wf = wfs[n]
                    st = boots.get((n, wf["runtime"], wf["gpu"]))
                    if st and st["runs"]:
                        return f"avg {format_duration(st['avg_s'])} ({st['runs']})"
                    return "new"
                stdscr.erase()
                _safe_addnstr(stdscr, 0, 0, " Select workflow recipe or enter any HF repo/URL ", 60, curses.A_BOLD)
                for i, n in enumerate(names):
                    wf = wfs[n]
                    _safe_addnstr(stdscr, 2 + i, 2, f"[{i}] {n:<14} {wf['runtime']:<10} {wf['gpu']:<5} :{wf['port']:<5} {_avg(n)}", 78)
                stdscr.refresh()
                pick = _prompt_line(stdscr, "Workflow # or HF repo/URL (Esc cancels)")
                if pick:
                    target = names[int(pick)] if pick.isdigit() and int(pick) < len(names) else pick
                    _do_serve(target, sel_acct_arg if sel else acct_arg)
            elif ch == ord("t") and sel:
                default_port = (sel.get("ports_list") or [7860])[0]
                raw = _prompt_line(stdscr, f"Forward remote port (default {default_port})", str(default_port))
                if raw and str(raw).isdigit():
                    hub_host = state.get("hub") or _hub()
                    if hub_host:
                        colab_mod.ensure_hub_port_hop(hub_host, int(raw))
                        _set_feedback(f"Tailnet hop :{raw} -> {hub_host} started (detached)", "ok")
                    else:
                        colab_mod.start_detached_tunnel(sel["name"], int(raw), int(raw), account=sel_acct_arg)
                        _set_feedback(f"Tunnel :{raw} -> {sel['name']} started (detached)", "ok")
                    refresh()
            elif ch == ord("y") and sel:
                ports = sel.get("ports_list") or []
                if ports:
                    base = f"http://localhost:{ports[0]}"
                    url = base + ("/v1" if str(ports[0]) == "8000" else "")
                    copied = False
                    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"]):
                        try:
                            p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            p.communicate(url.encode(), timeout=3)
                            copied = True
                            break
                        except Exception:
                            pass
                    _set_feedback(f"{'Copied' if copied else 'Endpoint'} {url}", "ok")
                else:
                    _set_feedback("No forwarded port to copy.", "warn")
            elif ch == ord("e") and sel:
                ports = sel.get("ports_list") or [8000]
                apply = (_prompt_line(stdscr, "Apply to OpenCode + Pi configs? (y/N)", "n") or "").lower() in ("y", "yes")
                _run_outside_curses(
                    stdscr,
                    lambda: colab_mod.cmd_env(
                        argparse.Namespace(port=int(ports[0]), model="Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8",
                                           apply=apply)),
                )
            elif ch == ord("l") and sel:
                host = sel["ssh_host"]
                def _peek():
                    r = subprocess.run(
                        ["ssh", "-o", "ConnectTimeout=5", host,
                         "tail -n 40 /tmp/vllm.log /tmp/comfyui.log /tmp/llama.log /tmp/serve.log 2>/dev/null"],
                        capture_output=True, text=True, timeout=15)
                    return r.stdout or "(no logs yet)"
                log_text = _peek()
                offset = 0
                while True:
                    stdscr.erase()
                    h, w = stdscr.getmaxyx()
                    lines = log_text.splitlines()
                    max_off = max(0, len(lines) - (h - 2))
                    offset = max(0, min(offset, max_off))
                    _safe_addnstr(stdscr, 0, 0, f" logs: {sel['name']}  (r reload, q/Esc back) ", w - 1, curses.A_BOLD)
                    for i, ln in enumerate(lines[offset:offset + h - 2]):
                        _safe_addnstr(stdscr, 1 + i, 0, ln, w - 1)
                    stdscr.refresh()
                    k = stdscr.getch()
                    if k in (ord("q"), 27):
                        break
                    elif k == ord("r"):
                        log_text = _peek()
                        offset = 0
                    elif k == curses.KEY_UP and offset > 0:
                        offset -= 1
                    elif k == curses.KEY_DOWN:
                        offset += 1
            elif ch == ord("M"):
                from colab.telemetry import build_matrix
                mrows = build_matrix(colab_mod.load_workflows(),
                                     colab_mod.GPU_VRAM_GB, colab_mod.CU_PER_HR)
                moff = 0
                while True:
                    stdscr.erase()
                    h, w = stdscr.getmaxyx()
                    _safe_addnstr(stdscr, 0, 0, " Model x GPU matrix  (q/Esc back)  ✓ measured  ~ estimate  ✗ OOM ", w - 1, curses.A_BOLD)
                    lines = []
                    lines.append(f"{'WORKFLOW':<13} {'RUNTIME':<12} {'T4':<12} {'L4':<12} {'A100':<12} LICENSE")
                    for r in mrows:
                        lines.append(f"{r['workflow']:<13} {r['runtime']:<12} "
                                     f"{r['cells']['T4']['label']:<12} "
                                     f"{r['cells']['L4']['label']:<12} "
                                     f"{r['cells']['A100']['label']:<12} {r['license']}")
                    max_off = max(0, len(lines) - (h - 1))
                    moff = max(0, min(moff, max_off))
                    for i, ln in enumerate(lines[moff:moff + h - 1]):
                        _safe_addnstr(stdscr, 1 + i, 0, ln, w - 1)
                    stdscr.refresh()
                    k = stdscr.getch()
                    if k in (ord("q"), 27, ord("M")):
                        break
                    elif k == curses.KEY_UP and moff > 0:
                        moff -= 1
                    elif k == curses.KEY_DOWN:
                        moff += 1
            elif ch == ord("b"):
                try:
                    from colab.registry import query_registry
                except ImportError:
                    from registry import query_registry  # noqa
                filt, boff, brow = None, 0, 0
                while True:
                    stdscr.erase()
                    h, w = stdscr.getmaxyx()
                    models = query_registry(marker=filt)
                    if filt == "commercial":
                        models = [m for m in models if m.get("commercial_safe")]
                    _safe_addnstr(stdscr, 0, 0, f" Model catalog [{filt or 'all'}]  [0]all [1]std [2]abl [3]nsfw [4]commercial  [i]import [s]serve  (q/Esc back) ", w - 1, curses.A_BOLD)
                    brow = max(0, min(brow, len(models) - 1))
                    max_off = max(0, len(models) - (h - 2))
                    boff = max(0, min(boff, max_off))
                    for i, m in enumerate(models[boff:boff + h - 2]):
                        mark = ">" if boff + i == brow else " "
                        mk = ",".join(m.get("markers", []))
                        ln = f"{mark} {m['repo']:<36} {m.get('pipeline', '?'):<14} {mk:<20} {m.get('size_gb', 0):>5.1f}G"
                        _safe_addnstr(stdscr, 1 + i, 0, ln, w - 1,
                                       curses.A_REVERSE if boff + i == brow else 0)
                    stdscr.refresh()
                    k = stdscr.getch()
                    if k in (ord("q"), 27, ord("b")):
                        break
                    elif k == ord("0"):
                        filt, boff, brow = None, 0, 0
                    elif k == ord("1"):
                        filt, boff, brow = "standard", 0, 0
                    elif k == ord("2"):
                        filt, boff, brow = "abliterated", 0, 0
                    elif k == ord("3"):
                        filt, boff, brow = "red{nsfw}", 0, 0
                    elif k == ord("4"):
                        filt, boff, brow = "commercial", 0, 0
                    elif k == curses.KEY_UP and brow > 0:
                        brow -= 1
                        boff = min(boff, brow)
                    elif k == curses.KEY_DOWN and brow < len(models) - 1:
                        brow += 1
                        boff = max(boff, brow - (h - 3))
                    elif k == ord("i"):
                        url = _prompt_line(stdscr, "HF repo URL or id")
                        if url:
                            mark = _prompt_line(stdscr, "Extra --mark (optional)", "")
                            _run_outside_curses(
                                stdscr,
                                lambda: colab_mod.cmd_import(
                                    argparse.Namespace(repo=url,
                                                       mark=[mark] if mark else None,
                                                       notes="", json=False)),
                            )
                    elif k == ord("s") and models and 0 <= brow < len(models):
                        repo = models[brow]["repo"]
                        _run_outside_curses(
                            stdscr,
                            lambda: colab_mod.cmd_serve(
                                argparse.Namespace(target=repo, session=None, gpu=None,
                                                   port=None, yes=False,
                                                   account=sel_acct_arg if sel else acct_arg)),
                        )
                        refresh(fetch_usage=True)
            elif ch == ord("L"):
                url = _prompt_line(stdscr, "Paste HF model/Space or Civitai URL")
                if url:
                    state["input_mode"] = True
                    state["input_buf"] = list(url)
                    _set_feedback("URL staged — Enter to dispatch, Esc to cancel", "dim")
            elif ch == ord("A"):
                name = _prompt_line(stdscr, "New account name (Enter = auto-detect email)")
                if name is not None:
                    _run_outside_curses(
                        stdscr,
                        lambda: colab_mod.cmd_auth(
                            argparse.Namespace(auth_action="add", name=name or None)
                        ),
                    )
                    state["accounts"] = ["ALL"] + _discover_accounts(colab_mod)
                    refresh(fetch_usage=True)

    # curses.wrapper() restores the terminal on return/raise; the
    # try/finally around _run_outside_curses() (def_prog_mode/endwin +
    # reset_prog_mode) guarantees an inner crash never leaves the shell
    # stuck in raw/no-echo mode. No curses calls happen in worker
    # threads — socket/IPC threads only mutate plain dicts/lists in
    # `state`/`ipc_queue`; only _main() draws to stdscr.
    try:
        curses.wrapper(_main)
    finally:
        # Stop the live-control socket thread and remove the socket file.
        try:
            if ipc_holder.get("stop") is not None:
                ipc_holder["stop"].set()
            _path = ipc_holder.get("path")
            if _path and os.path.exists(_path):
                os.unlink(_path)
        except Exception:
            pass
        try:
            curses.endwin()
        except Exception:
            pass
