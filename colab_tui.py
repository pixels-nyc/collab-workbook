#!/usr/bin/env python3
"""colab_tui.py — Zero-dependency curses TUI for `pixos colab`.

Multi-account GPU runtime dashboard:
- Account switcher tabs (reads pix keys.json + ~/.config/pix/colab/*)
- Live session table with GPU, est. CU/hr, forwarded ports, and ORPHANED alerts
- Single-key actions: mux attach, up, coder, creative/ComfyUI, HF model preflight,
  open in chrome-box, stop session, reap orphans, add account.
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


def _discover_accounts(colab_mod):
    """Return sorted list of known colab accounts from pix store + local dirs."""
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
    ordered = sorted(accts)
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
    rows = []
    for acct in targets:
        acct_arg = None if acct == "default" else acct
        for name, gpu in colab_mod._load_sessions(acct_arg):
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
            stdscr.addnstr(h - 1, 0, shown, max(1, w - 1), curses.A_BOLD)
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


def _draw(stdscr, state):
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    if h < 10 or w < 50:
        stdscr.addnstr(0, 0, "Terminal too small (need >= 50x10)", max(1, w - 1))
        stdscr.refresh()
        return

    # Colors
    c_hdr = curses.color_pair(1) | curses.A_BOLD
    c_sel = curses.color_pair(2) | curses.A_BOLD
    c_warn = curses.color_pair(3) | curses.A_BOLD
    c_ok = curses.color_pair(4)
    c_dim = curses.A_DIM

    accounts = state["accounts"]
    acct = accounts[state["acct_idx"]]
    usage = state["usage"].get(acct, "...")

    # Line 0: Title + CU balance
    hub_tag = f"hub: {state.get('hub')}" if state.get("hub") else "hub: local"
    title = f" pixos colab ({hub_tag})  |  account: {acct}  |  {usage} "
    stdscr.addnstr(0, 0, title.ljust(w - 1), w - 1, c_hdr)

    # Line 1: Account tabs
    x = 1
    for i, a in enumerate(accounts):
        tag = f"[{i}] {a}"
        attr = c_sel if i == state["acct_idx"] else c_dim
        if x + len(tag) + 2 < w:
            stdscr.addnstr(1, x, tag, w - x - 1, attr)
            x += len(tag) + 3

    # Line 3: Table header
    hdr = f"  {'SESSION':<16} {'GPU':<6} {'UPTIME':<7} {'BURN':<9} {'PORTS':<12} {'HEALTH':<9} {'STATE'}"
    stdscr.addnstr(3, 0, hdr, w - 1, curses.A_BOLD)

    sessions = state["sessions"]
    if not sessions:
        stdscr.addnstr(5, 2, "No active Colab runtimes for this account.", w - 3, c_dim)
        stdscr.addnstr(6, 2, "Press [u] up  [c] coder (vLLM)  [v] creative (ComfyUI)  [m] HF model check", w - 3, c_dim)
    else:
        max_rows = max(1, h - 9)
        for idx, s in enumerate(sessions[:max_rows]):
            y = 4 + idx
            marker = ">" if idx == state["row_idx"] else " "
            health = s.get("health", "-")
            if health == "READY":
                health = "READY ✓"
            elif health == "BOOTING" and s.get("ports") != "-":
                health = "BOOTING…"
            st = "ORPHANED" if s["orphaned"] else "ATTACHED"
            acct_tag = f"{s.get('account', '')}:" if state["accounts"][state["acct_idx"]] == "ALL" else ""
            line = f"{marker} {acct_tag}{s['name']:<16} {s['gpu']:<6} {s.get('uptime', '-'):<7} {s.get('burn', '-'):<9} {s['ports']:<12} {health:<9} {st}"
            if idx == state["row_idx"]:
                attr = c_sel
            elif s["orphaned"]:
                attr = c_warn
            else:
                attr = c_ok
            stdscr.addnstr(y, 0, line, w - 1, attr)

    # Detail strip for selected row
    if sessions and 0 <= state["row_idx"] < len(sessions):
        sel = sessions[state["row_idx"]]
        detail_ports = sel.get("ports_list") or []
        detail = f" {sel.get('account', '')} | ssh {sel['ssh_host']}"
        if detail_ports:
            detail += f" | http://localhost:{detail_ports[0]}"
        stdscr.addnstr(h - 4, 0, detail, w - 1, c_dim)

    # Footer: status + keybindings
    status = state.get("status", "")
    if status:
        stdscr.addnstr(h - 3, 1, status, w - 2, c_warn)
    keys1 = " [Enter] mux  [u] up  [c] coder  [v] creative  [m] HF model  [o] chrome-box"
    keys2 = " [w] serve  [L] launch URL  [b] catalog  [t] tunnel  [y] copy  [e] cfg  [M] matrix  [l] logs  [d] down  [K] reap  [q] quit"
    stdscr.addnstr(h - 2, 0, keys1, w - 1, c_dim)
    stdscr.addnstr(h - 1, 0, keys2, w - 1, c_dim)
    stdscr.refresh()


def run_tui(colab_mod, initial_account=None, hub=None):
    """Launch the interactive curses dashboard for `pixos colab`."""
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
        stdscr.timeout(500)

        accounts = _discover_accounts(colab_mod)
        tabs = ["ALL"] + accounts
        if initial_account in accounts:
            acct_idx = tabs.index(initial_account)
        else:
            acct_idx = 0
        state = {
            "accounts": tabs,
            "acct_idx": acct_idx,
            "row_idx": 0,
            "sessions": [],
            "usage": {},
            "status": "Loading sessions...",
            "last_refresh": 0.0,
            "hub": hub,
        }

        def _fetch_sessions(acct, all_accts):
            try:
                rows = _collect_sessions(colab_mod, acct, all_accts, hub=state.get("hub"))
            except Exception:
                rows = []
            if state["accounts"][state["acct_idx"]] == acct:
                state["sessions"] = rows
                if state["row_idx"] >= len(rows):
                    state["row_idx"] = max(0, len(rows) - 1)
                state["last_refresh"] = time.time()
                if state.get("status") == "Refreshing...":
                    state["status"] = ""

        def refresh(fetch_usage=False):
            acct = state["accounts"][state["acct_idx"]]
            all_accts = [a for a in state["accounts"] if a != "ALL"]
            threading.Thread(target=_fetch_sessions,
                             args=(acct, all_accts), daemon=True).start()
            state["status"] = "Refreshing..."
            if fetch_usage or acct not in state["usage"]:
                if acct == "ALL":
                    def _bg_all():
                        total_cu, total_burn = 0.0, 0.0
                        for a in all_accts:
                            bal = colab_mod.get_account_cu_balance(
                                None if a == "default" else a)
                            if bal:
                                total_cu += bal
                            for s in _collect_sessions(colab_mod, a, all_accts):
                                total_burn += s.get("rate_num", 0) or 0
                        if total_burn > 0 and total_cu > 0:
                            left = total_cu / total_burn
                            state["usage"][acct] = (
                                f"total {total_cu:.1f} CU | "
                                f"~{total_burn:.1f} CU/hr | ~{left:.0f}h left")
                        elif total_cu > 0:
                            state["usage"][acct] = f"total {total_cu:.1f} CU | idle"
                        else:
                            state["usage"][acct] = f"~{total_burn:.1f} CU/hr"
                    threading.Thread(target=_bg_all, daemon=True).start()
                else:
                    def _bg(a=acct):
                        state["usage"][a] = _fetch_usage_summary(colab_mod, a)
                    threading.Thread(target=_bg, daemon=True).start()

        refresh(fetch_usage=True)
        prev_health = {}

        while True:
            if time.time() - state["last_refresh"] > 10.0:
                refresh()
            for s in state["sessions"]:
                key = (s.get("account"), s["name"])
                h = s.get("health")
                if prev_health.get(key) == "BOOTING" and h == "READY":
                    ports = s.get("ports_list") or []
                    url = f"http://localhost:{ports[0]}" if ports else ""
                    import shutil as _sh
                    if _sh.which("notify-send"):
                        subprocess.run(["notify-send", "pixos colab",
                                        f"{s['name']} READY at {url}" or s['name']],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    state["status"] = f"{s['name']} is READY ✓ {url}"
                if h in ("READY", "BOOTING"):
                    prev_health[key] = h
            _draw(stdscr, state)
            ch = stdscr.getch()
            if ch == -1:
                continue

            acct = state["accounts"][state["acct_idx"]]
            acct_arg = None if acct in ("default", "ALL") else acct
            sel = state["sessions"][state["row_idx"]] if state["sessions"] else None
            sel_acct = (sel or {}).get("account", acct)
            if sel_acct == "ALL":
                sel_acct = acct
            sel_acct_arg = None if sel_acct == "default" else sel_acct

            if ch in (ord("q"), 27):
                break
            elif ch in (curses.KEY_UP, ord("k")):
                if state["sessions"]:
                    state["row_idx"] = (state["row_idx"] - 1) % len(state["sessions"])
            elif ch in (curses.KEY_DOWN, ord("j")):
                if state["sessions"]:
                    state["row_idx"] = (state["row_idx"] + 1) % len(state["sessions"])
            elif ch == 9:  # Tab
                state["acct_idx"] = (state["acct_idx"] + 1) % len(state["accounts"])
                state["row_idx"] = 0
                refresh(fetch_usage=True)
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
            elif ch == ord("r"):
                state["status"] = "Refreshing..."
                refresh(fetch_usage=True)
            elif ch in (10, 13) and sel:  # Enter -> attach mux
                hub = state.get("hub")
                if hub:
                    _run_outside_curses(
                        stdscr,
                        lambda: subprocess.run(
                            ["ssh", "-t", hub,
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
                    hub = state.get("hub") or _hub()
                    if hub:
                        colab_mod.ensure_hub_port_hop(hub, int(ports[0]))
                    url = f"http://localhost:{ports[0]}"
                    colab_mod._chromebox(["open", f"colab_{sel_acct}", url])
                    state["status"] = f"Opened {url} in chrome-box (colab_{sel_acct})"
                else:
                    out = subprocess.run(
                        colab_mod._colab_cmd(["url", "-s", sel["name"]], sel_acct_arg),
                        capture_output=True, text=True, env=colab_mod._account_env(sel_acct_arg),
                    )
                    m = re.search(r"https?://\S+", (out.stdout or "") + " " + (out.stderr or ""))
                    if m:
                        colab_mod._chromebox(["open", f"colab_{sel_acct}", m.group(0)])
                        state["status"] = f"Opened Colab URL in chrome-box (colab_{sel_acct})"
                    else:
                        state["status"] = "No forwarded port or Colab URL found."
            elif ch == ord("d") and sel:
                hub = state.get("hub")
                if hub:
                    _run_outside_curses(
                        stdscr,
                        lambda: colab_mod.delegate_to_hub(hub, ["down", sel["name"]]),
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
                hub = state.get("hub")
                if hub:
                    _run_outside_curses(
                        stdscr,
                        lambda: colab_mod.delegate_to_hub(hub, ["down", "--all", "--idle", "0"]),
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
                stdscr.addnstr(0, 0, " Select workflow recipe or enter any HF repo/URL ", 60, curses.A_BOLD)
                for i, n in enumerate(names):
                    wf = wfs[n]
                    stdscr.addnstr(2 + i, 2, f"[{i}] {n:<14} {wf['runtime']:<10} {wf['gpu']:<5} :{wf['port']:<5} {_avg(n)}", 78)
                stdscr.refresh()
                pick = _prompt_line(stdscr, "Workflow # or HF repo/URL (Esc cancels)")
                if pick:
                    target = names[int(pick)] if pick.isdigit() and int(pick) < len(names) else pick
                    hub = state.get("hub")
                    if hub:
                        _run_outside_curses(
                            stdscr,
                            lambda: colab_mod.delegate_to_hub(hub, ["serve", target]),
                        )
                    else:
                        _run_outside_curses(
                            stdscr,
                            lambda: colab_mod.cmd_serve(
                                argparse.Namespace(target=target, session=None, gpu=None,
                                                   port=None, yes=False, account=sel_acct_arg if sel else acct_arg)),
                        )
                    refresh(fetch_usage=True)
            elif ch == ord("t") and sel:
                default_port = (sel.get("ports_list") or [7860])[0]
                raw = _prompt_line(stdscr, f"Forward remote port (default {default_port})", str(default_port))
                if raw and str(raw).isdigit():
                    hub = state.get("hub") or _hub()
                    if hub:
                        colab_mod.ensure_hub_port_hop(hub, int(raw))
                        state["status"] = f"Tailnet hop :{raw} -> {hub} started (detached)"
                    else:
                        colab_mod.start_detached_tunnel(sel["name"], int(raw), int(raw), account=sel_acct_arg)
                        state["status"] = f"Tunnel :{raw} -> {sel['name']} started (detached)"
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
                    state["status"] = f"{'Copied' if copied else 'Endpoint'} {url}"
                else:
                    state["status"] = "No forwarded port to copy."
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
                    stdscr.addnstr(0, 0, f" logs: {sel['name']}  (r reload, q/Esc back) ", w - 1, curses.A_BOLD)
                    for i, ln in enumerate(lines[offset:offset + h - 2]):
                        stdscr.addnstr(1 + i, 0, ln, w - 1)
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
                    stdscr.addnstr(0, 0, " Model x GPU matrix  (q/Esc back)  ✓ measured  ~ estimate  ✗ OOM ", w - 1, curses.A_BOLD)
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
                        stdscr.addnstr(1 + i, 0, ln, w - 1)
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
                filters = [None, "standard", "abliterated", "red{nsfw}"]
                while True:
                    stdscr.erase()
                    h, w = stdscr.getmaxyx()
                    models = query_registry(marker=filt)
                    if filt == "commercial":
                        models = [m for m in models if m.get("commercial_safe")]
                    stdscr.addnstr(0, 0, f" Model catalog [{filt or 'all'}]  [0]all [1]std [2]abl [3]nsfw [4]commercial  [i]import [s]serve  (q/Esc back) ", w - 1, curses.A_BOLD)
                    brow = max(0, min(brow, len(models) - 1))
                    max_off = max(0, len(models) - (h - 2))
                    boff = max(0, min(boff, max_off))
                    for i, m in enumerate(models[boff:boff + h - 2]):
                        mark = ">" if boff + i == brow else " "
                        mk = ",".join(m.get("markers", []))
                        ln = f"{mark} {m['repo']:<36} {m.get('pipeline', '?'):<14} {mk:<20} {m.get('size_gb', 0):>5.1f}G"
                        stdscr.addnstr(1 + i, 0, ln, w - 1,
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
                    mode = (_prompt_line(stdscr, "Mode: [d] Draft 0-CU .ipynb  [l] Launch live GPU", "d") or "d").lower()
                    from colab import launch as _launch
                    if mode.startswith("d"):
                        _run_outside_curses(
                            stdscr,
                            lambda: _launch.draft_notebook(url, colab_mod),
                        )
                    else:
                        hub = state.get("hub")
                        if hub:
                            _run_outside_curses(
                                stdscr,
                                lambda: colab_mod.delegate_to_hub(
                                    hub, ["launch", url, "--notebook"]),
                            )
                        else:
                            _run_outside_curses(
                                stdscr,
                                lambda: _launch.launch_url(
                                    url, colab_mod, notebook=True,
                                    account=sel_acct_arg if sel else acct_arg),
                            )
                        refresh(fetch_usage=True)
            elif ch == ord("A"):
                name = _prompt_line(stdscr, "New account name (Enter = auto-detect email)")
                if name is not None:
                    _run_outside_curses(
                        stdscr,
                        lambda: colab_mod.cmd_auth(
                            argparse.Namespace(auth_action="add", name=name or None)
                        ),
                    )
                    state["accounts"] = _discover_accounts(colab_mod)
                    refresh(fetch_usage=True)

    curses.wrapper(_main)
