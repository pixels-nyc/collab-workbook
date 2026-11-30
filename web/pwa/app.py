"""
Single-Layer Direct PWA Server with Rounded Cyan Floating tmux Popups & Full FZF OS Suite
Listens on port 7681, serves PWA assets + injected DOM, and tunnels WebSocket (/ws) directly to ttyd (7682).
"""

import base64
from datetime import datetime
import http.server
import json
import os
import select
import re
import shutil
import socket
import socketserver
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import sys
import logging
import argparse
import fnmatch
from pathlib import Path
import shlex

logging.basicConfig(filename='/tmp/pwa_error.log', level=logging.DEBUG, format='%(asctime)s %(levelname)s: %(message)s')
sys.stderr = open('/tmp/pwa_error.log', 'a')

PORT = 7681
TTYD_HOST = "127.0.0.1"
TTYD_PORT = 7682
PWA_DIR = os.path.dirname(os.path.abspath(__file__))
DRAFTS_FILE = os.path.join(PWA_DIR, "drafts_history.json")
REGISTERED_DEVICES_FILE = os.path.join(PWA_DIR, "registered_devices.json")
THEME_CONFIG_FILE = os.path.expanduser("~/.config/syscontrol/pwa_theme.json")

# PiX OS Monorepo Subsystem Integration
PIXOS_DIR = os.environ.get("PIXOS_DIR") or ("/home/super/pixos" if os.path.isdir("/home/super/pixos") else os.path.abspath(os.path.join(PWA_DIR, "..", "..")))
PIXOS_CLI_SRC = os.path.join(PIXOS_DIR, "cli", "src")
SYSCONTROL_DIR = os.path.join(PIXOS_DIR, "runtime", "syscontrol")

for p in [PIXOS_CLI_SRC, SYSCONTROL_DIR]:
    if os.path.exists(p) and p not in sys.path:
        sys.path.insert(0, p)

try:
    import backend as syscontrol_backend
except ImportError:
    try:
        from runtime.syscontrol import backend as syscontrol_backend
    except ImportError:
        syscontrol_backend = None

try:
    from pixos.profile_manager import ProfileManager, AccountProfile
except ImportError:
    try:
        from profile_manager import ProfileManager, AccountProfile
    except ImportError:
        ProfileManager = None
        AccountProfile = None

try:
    from bus.work_order import (
        list_work_orders, get_work_order, save_dynamic_work_order,
        dispatch_remote_work_order, dispatch_fanout_work_orders,
        poll_remote_work_order_status, tail_remote_work_order_logs,
        fetch_remote_work_order_artifacts, cancel_remote_work_order,
        get_dispatched_work_order, list_dispatched_work_orders
    )
except ImportError:
    try:
        from work_order import (
            list_work_orders, get_work_order, save_dynamic_work_order,
            dispatch_remote_work_order, dispatch_fanout_work_orders,
            poll_remote_work_order_status, tail_remote_work_order_logs,
            fetch_remote_work_order_artifacts, cancel_remote_work_order,
            get_dispatched_work_order, list_dispatched_work_orders
        )
    except ImportError:
        list_work_orders = None
        get_work_order = None
        dispatch_remote_work_order = None
        dispatch_fanout_work_orders = None
        poll_remote_work_order_status = None
        tail_remote_work_order_logs = None
        fetch_remote_work_order_artifacts = None
        cancel_remote_work_order = None
        get_dispatched_work_order = None
        list_dispatched_work_orders = None
try:
    from clip.terminal_delivery import deliver_image_to_terminal, deliver_text_to_terminal
except ImportError:
    deliver_image_to_terminal = None
    deliver_text_to_terminal = None

NODE_CACHE = []
NODE_CACHE_LOCK = threading.Lock()

def get_primary_host_ip():
    """Dynamically determine the primary host IP (Tailscale IP, NetBird IP, active LAN IP, or localhost fallback)."""
    # 1. Try Tailscale
    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            self_ips = data.get("Self", {}).get("TailscaleIPs")
            if self_ips and len(self_ips) > 0:
                return self_ips[0]
    except Exception:
        pass

    # 2. Try NetBird CLI / status
    if shutil.which("netbird"):
        try:
            res = subprocess.run(["netbird", "status", "--json"], capture_output=True, text=True, timeout=3)
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout)
                nb_ip = data.get("self", {}).get("ip") or data.get("ip")
                if nb_ip:
                    return nb_ip.split("/")[0]
        except Exception:
            pass

    # 3. Try NetBird interface wt0 / netbird0 via ip addr
    try:
        res = subprocess.run(["ip", "-o", "-4", "addr", "show", "wt0"], capture_output=True, text=True, timeout=2)
        if res.returncode == 0 and res.stdout.strip():
            parts = res.stdout.strip().split()
            for idx, p in enumerate(parts):
                if p == "inet" and idx + 1 < len(parts):
                    return parts[idx + 1].split("/")[0]
    except Exception:
        pass

    # 4. Outbound socket default route IP
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            return s.getsockname()[0]
    except Exception:
        pass

    # 5. Hostname resolution
    try:
        host_ip = socket.gethostbyname(socket.gethostname())
        if host_ip and not host_ip.startswith("127."):
            return host_ip
    except Exception:
        pass

    return "127.0.0.1"

def scan_mesh_nodes():
    """Scan Tailscale and NetBird nodes in background with 0ms cached retrieval."""
    nodes = []
    seen_ips = set()

    # 1. Tailscale scan
    try:
        ts_out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3).stdout
        if ts_out:
            data = json.loads(ts_out)
            self_node = data.get("Self", {})
            s_ip = (self_node.get("TailscaleIPs") or [get_primary_host_ip()])[0]
            seen_ips.add(s_ip)
            nodes.append({
                "hostname": self_node.get("HostName", "tp"),
                "ip": s_ip,
                "os": self_node.get("OS", "linux"),
                "online": True,
                "is_self": True,
                "mesh": "tailscale"
            })
            for peer in data.get("Peer", {}).values():
                p_ip = (peer.get("TailscaleIPs") or ["N/A"])[0]
                seen_ips.add(p_ip)
                nodes.append({
                    "hostname": peer.get("HostName", "unknown"),
                    "ip": p_ip,
                    "os": peer.get("OS", "unknown"),
                    "online": peer.get("Online", False),
                    "is_self": False,
                    "mesh": "tailscale"
                })
    except Exception:
        pass

    # 2. NetBird scan
    if shutil.which("netbird"):
        try:
            nb_out = subprocess.run(["netbird", "status"], capture_output=True, text=True, timeout=3).stdout
            if nb_out:
                for line in nb_out.strip().splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and "." in parts[1] and parts[1] not in seen_ips:
                        seen_ips.add(parts[1])
                        nodes.append({
                            "hostname": parts[0],
                            "ip": parts[1],
                            "os": "unknown",
                            "online": "connected" in line.lower() or "active" in line.lower(),
                            "is_self": "self" in line.lower(),
                            "mesh": "netbird"
                        })
        except Exception:
            pass

    if not nodes:
        nodes.append({
            "hostname": socket.gethostname(),
            "ip": get_primary_host_ip(),
            "os": "linux",
            "online": True,
            "is_self": True,
            "mesh": "local"
        })

    sorted_nodes = sorted(nodes, key=lambda x: (not x["online"], x["hostname"].lower()))
    
    global NODE_CACHE
    with NODE_CACHE_LOCK:
        NODE_CACHE = sorted_nodes
    return sorted_nodes

def start_mesh_node_scanner():
    def _worker():
        while True:
            try:
                scan_mesh_nodes()
            except Exception:
                pass
            time.sleep(15)

    scan_mesh_nodes()
    t = threading.Thread(target=_worker, daemon=True)
    t.start()

AGENT_SOCKET_DIR = os.path.expanduser("~/.config/tmux/sockets")
REMOTE_TMUX_CACHE = {}
REMOTE_TMUX_CACHE_LOCK = threading.Lock()
REMOTE_TMUX_CACHE_TTL = 10.0

def _is_local_node_name(node_name):
    if not node_name:
        return True
    low = str(node_name).strip().lower()
    if low in ("local", "localhost", "127.0.0.1", "tp", socket.gethostname().lower()):
        return True
    with NODE_CACHE_LOCK:
        for n in NODE_CACHE:
            if n.get("is_self") and (n.get("hostname", "").lower() == low or n.get("ip") == node_name):
                return True
    return False

def _resolve_node_ip(node_name, node_ip=None):
    if node_ip and node_ip not in ("undefined", "null", "N/A", ""):
        return node_ip
    low = (node_name or "").strip().lower()
    with NODE_CACHE_LOCK:
        # Prefer online peers first when duplicate hostnames exist
        for online_only in (True, False):
            for n in NODE_CACHE:
                if online_only and not n.get("online"):
                    continue
                if (n.get("hostname", "").lower() == low) and n.get("ip") not in ("N/A", "", None):
                    return n["ip"]
    try:
        ts_out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3).stdout
        if ts_out:
            ts_data = json.loads(ts_out)
            fallback_ip = ""
            for peer in ts_data.get("Peer", {}).values():
                if peer.get("HostName", "").lower() == low:
                    ips = peer.get("TailscaleIPs") or []
                    if ips:
                        if peer.get("Online"):
                            return ips[0]
                        if not fallback_ip:
                            fallback_ip = ips[0]
            if fallback_ip:
                return fallback_ip
    except Exception:
        pass
    return ""

def probe_remote_node_tmux(node_host, node_ip=None, force_refresh=False):
    """Probe remote node tmux sockets, sessions, windows, and panes in one SSH round-trip."""
    if not node_host or _is_local_node_name(node_host):
        return None
    cache_key = node_host.strip().lower()
    now = time.time()
    if not force_refresh:
        with REMOTE_TMUX_CACHE_LOCK:
            cached = REMOTE_TMUX_CACHE.get(cache_key)
            if cached and (now - cached.get("ts", 0)) < REMOTE_TMUX_CACHE_TTL:
                return cached.get("data")

    target = _resolve_node_ip(node_host, node_ip) or node_host
    remote_py = (
        "import os,json,subprocess\n"
        "uid=os.getuid()\n"
        "dirs=[('/tmp/tmux-%d'%uid,False),(os.path.expanduser('~/.config/tmux/sockets'),True)]\n"
        "socks=[]\n"
        "seen=set()\n"
        "for d,is_custom in dirs:\n"
        " if os.path.isdir(d):\n"
        "  for fn in sorted(os.listdir(d)):\n"
        "   fp=os.path.join(d,fn)\n"
        "   if fn not in seen and os.path.exists(fp):\n"
        "    seen.add(fn); socks.append((fn,fp,is_custom))\n"
        "if 'default' not in seen:\n"
        " socks.insert(0,('default','/tmp/tmux-%d/default'%uid,False))\n"
        "env={k:v for k,v in os.environ.items() if k!='TMUX'}\n"
        "out={'sockets':[]}\n"
        "for sn,sp,isc in socks:\n"
        " p=['tmux'] if sn=='default' else (['tmux','-S',sp] if isc else ['tmux','-L',sn])\n"
        " rs=subprocess.run(p+['list-sessions','-F','#{session_name}|#{session_windows}|#{session_attached}|#{session_created}'],capture_output=True,text=True,env=env)\n"
        " sess=[]\n"
        " if rs.returncode==0 and rs.stdout.strip():\n"
        "  for ln in rs.stdout.strip().splitlines():\n"
        "   ps=ln.split('|')\n"
        "   if len(ps)>=3:\n"
        "    sess.append({'name':ps[0],'windows_count':ps[1],'attached':ps[2]!='0','created':ps[3] if len(ps)>3 else ''})\n"
        " rw=subprocess.run(p+['list-windows','-a','-F','#{session_name}|#{window_index}|#{window_name}|#{window_active}|#{window_panes}'],capture_output=True,text=True,env=env)\n"
        " wins=[]\n"
        " if rw.returncode==0 and rw.stdout.strip():\n"
        "  for ln in rw.stdout.strip().splitlines():\n"
        "   ps=ln.split('|')\n"
        "   if len(ps)>=5:\n"
        "    wins.append({'session':ps[0],'index':ps[1],'name':ps[2],'active':ps[3]=='1','panes_count':ps[4]})\n"
        " rp=subprocess.run(p+['list-panes','-a','-F','#{session_name}|#{window_index}|#{pane_index}|#{pane_title}|#{pane_active}|#{pane_current_command}'],capture_output=True,text=True,env=env)\n"
        " panes=[]\n"
        " if rp.returncode==0 and rp.stdout.strip():\n"
        "  for ln in rp.stdout.strip().splitlines():\n"
        "   ps=ln.split('|')\n"
        "   if len(ps)>=6:\n"
        "    panes.append({'session':ps[0],'win_index':ps[1],'pane_index':ps[2],'title':ps[3],'active':ps[4]=='1','cmd':ps[5]})\n"
        " if sess or sn=='default':\n"
        "  out['sockets'].append({'socket_name':sn,'socket_path':sp,'is_custom':isc,'sessions':sess,'windows':wins,'panes':panes})\n"
        "print(json.dumps(out))\n"
    )
    # Prefer hostname so ~/.ssh/config aliases, LAN IPs, ControlMaster, and RemoteForward apply;
    # fall back to super@<ip> if needed.
    ssh_target = node_host.strip()
    if ssh_target.replace(".", "").isdigit() or ":" in ssh_target:
        ssh_target = f"super@{ssh_target}"
    import shlex as _shlex
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
        "-o", "StrictHostKeyChecking=no", ssh_target,
        f"python3 -c {_shlex.quote(remote_py)}"
    ]
    data = {"sockets": [], "error": None}
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=4.5)
        if res.returncode != 0:
            resolved_ip = _resolve_node_ip(node_host, node_ip)
            if resolved_ip and resolved_ip != node_host.strip():
                cmd_ip = [
                    "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2",
                    "-o", "StrictHostKeyChecking=no", f"super@{resolved_ip}",
                    f"python3 -c {_shlex.quote(remote_py)}"
                ]
                res = subprocess.run(cmd_ip, capture_output=True, text=True, timeout=4.5)
        if res.returncode == 0 and res.stdout.strip():
            parsed = json.loads(res.stdout.strip().splitlines()[-1])
            data = {"sockets": parsed.get("sockets", []), "error": None}
        else:
            data = {"sockets": [], "error": (res.stderr or "").strip() or f"ssh rc={res.returncode}"}
    except Exception as e:
        data = {"sockets": [], "error": str(e)}

    with REMOTE_TMUX_CACHE_LOCK:
        REMOTE_TMUX_CACHE[cache_key] = {"ts": now, "data": data}
    return data

def _sanitize_bridge_name(raw):
    return "".join(c if (c.isalnum() or c in ("_", "-")) else "_" for c in str(raw or ""))

def attach_ttyd_to_target(node_name=None, sock_name=None, sess_name=None, win_id=None, pane_id=None):
    """Attach the active ttyd tmux client to any local/remote node, socket, session, window, or pane."""
    import shlex as _shlex
    env = clean_tmux_env()
    target_sock = (sock_name or "default").strip() or "default"
    target_sess = (sess_name or "main").strip() or "main"
    is_local = _is_local_node_name(node_name)

    res_tuple = get_ttyd_client_info()
    c_name, ttyd_sock = res_tuple[0], res_tuple[4]
    if not c_name:
        for _ in range(4):
            time.sleep(0.15)
            res_tuple = get_ttyd_client_info()
            c_name, ttyd_sock = res_tuple[0], res_tuple[4]
            if c_name:
                break

    ttyd_sock_norm = normalize_sock_name(ttyd_sock)
    ttyd_prefix = tmux_prefix_for(ttyd_sock) if ttyd_sock_norm else ["tmux"]

    if is_local:
        norm_target = normalize_sock_name(target_sock)
        if norm_target == ttyd_sock_norm:
            prefix = ttyd_prefix
            has_s = subprocess.run(prefix + ["has-session", "-t", target_sess], capture_output=True, text=True, env=env)
            if has_s.returncode != 0:
                subprocess.run(prefix + ["new-session", "-d", "-s", target_sess], capture_output=True, text=True, env=env)
            if win_id:
                subprocess.run(prefix + ["select-window", "-t", str(win_id)], capture_output=True, text=True, env=env)
            if pane_id:
                subprocess.run(prefix + ["select-pane", "-t", str(pane_id)], capture_output=True, text=True, env=env)
            if c_name:
                subprocess.run(ttyd_prefix + ["switch-client", "-c", c_name, "-t", target_sess], capture_output=True, text=True, env=env)
            else:
                subprocess.run(ttyd_prefix + ["switch-client", "-t", target_sess], capture_output=True, text=True, env=env)
            return True, f"Switched tty to {target_sess} [{target_sock}]"

        # Cross-socket bridge session on ttyd's socket
        prefix = tmux_prefix_for(target_sock)
        has_s = subprocess.run(prefix + ["has-session", "-t", target_sess], capture_output=True, text=True, env=env)
        if has_s.returncode != 0:
            subprocess.run(prefix + ["new-session", "-d", "-s", target_sess], capture_output=True, text=True, env=env)
        if win_id:
            subprocess.run(prefix + ["select-window", "-t", str(win_id)], capture_output=True, text=True, env=env)
        if pane_id:
            subprocess.run(prefix + ["select-pane", "-t", str(pane_id)], capture_output=True, text=True, env=env)

        bridge_sess = f"sock_{_sanitize_bridge_name(target_sock)}_{_sanitize_bridge_name(target_sess)}"
        attach_argv = " ".join(_shlex.quote(a) for a in (prefix + ["attach-session", "-t", target_sess]))
        bridge_cmd = f"env -u TMUX {attach_argv}"
        has_bridge = subprocess.run(ttyd_prefix + ["has-session", "-t", bridge_sess], capture_output=True, text=True, env=env)
        if has_bridge.returncode != 0:
            subprocess.run(ttyd_prefix + ["new-session", "-d", "-s", bridge_sess, bridge_cmd], capture_output=True, text=True, env=env)
        subprocess.run(ttyd_prefix + ["set-option", "-t", bridge_sess, "status", "off"], capture_output=True, text=True, env=env)
        if c_name:
            subprocess.run(ttyd_prefix + ["switch-client", "-c", c_name, "-t", bridge_sess], capture_output=True, text=True, env=env)
        else:
            subprocess.run(ttyd_prefix + ["switch-client", "-t", bridge_sess], capture_output=True, text=True, env=env)
        return True, f"Bridged tty to {target_sess} [@{target_sock}]"

    # Remote node + socket + session
    ssh_target = str(node_name).strip()
    if not ssh_target:
        return False, "Missing remote node name"
    node_ip = _resolve_node_ip(node_name)
    if ssh_target.replace(".", "").isdigit() or ":" in ssh_target:
        ssh_target = f"super@{ssh_target}"

    if target_sock == "default":
        remote_tmux = f"env -u TMUX tmux new-session -A -s {_shlex.quote(target_sess)}"
    else:
        remote_tmux = (
            f"env -u TMUX sh -c 'if [ -S \"$HOME/.config/tmux/sockets/{_shlex.quote(target_sock)}\" ]; then "
            f"tmux -S \"$HOME/.config/tmux/sockets/{_shlex.quote(target_sock)}\" new-session -A -s {_shlex.quote(target_sess)}; "
            f"else tmux -L {_shlex.quote(target_sock)} new-session -A -s {_shlex.quote(target_sess)}; fi'"
        )
    if win_id:
        win_target = str(win_id)
        remote_tmux = (
            f"sh -c '{remote_tmux.replace(chr(39), chr(39)+chr(34)+chr(39)+chr(34)+chr(39))} ; "
            f"true'"
        )
    ssh_cmd = f"ssh -o StrictHostKeyChecking=no -t {ssh_target} {_shlex.quote(remote_tmux)}"
    if target_sock == "default" and target_sess == "main":
        bridge_sess = f"remote_{_sanitize_bridge_name(node_name)}"
    else:
        bridge_sess = f"remote_{_sanitize_bridge_name(node_name)}_{_sanitize_bridge_name(target_sock)}_{_sanitize_bridge_name(target_sess)}"

    has_bridge = subprocess.run(ttyd_prefix + ["has-session", "-t", bridge_sess], capture_output=True, text=True, env=env)
    if has_bridge.returncode != 0:
        subprocess.run(ttyd_prefix + ["new-session", "-d", "-s", bridge_sess, ssh_cmd], capture_output=True, text=True, env=env)
    subprocess.run(ttyd_prefix + ["set-option", "-t", bridge_sess, "status", "off"], capture_output=True, text=True, env=env)
    if c_name:
        subprocess.run(ttyd_prefix + ["switch-client", "-c", c_name, "-t", bridge_sess], capture_output=True, text=True, env=env)
    else:
        subprocess.run(ttyd_prefix + ["switch-client", "-t", bridge_sess], capture_output=True, text=True, env=env)
    return True, f"Switched tty to {node_name}:{target_sock}/{target_sess}"


def normalize_sock_name(socket_name):
    if not socket_name or socket_name == "default":
        return None
    return socket_name


def tmux_prefix_for(socket_name):
    """tmux argv prefix honoring agent sockets (~/.config/tmux/sockets).

    Agent harnesses (muse/agy/pi/claude) live on custom -S paths, not
    -L names under /tmp/tmux-$UID. Returns ["tmux", "-S", path] when the
    socket file exists there, ["tmux", "-L", name] for /tmp names, and
    ["tmux"] for default.
    """
    sock = normalize_sock_name(socket_name)
    if not sock:
        return ["tmux"]
    custom = os.path.join(AGENT_SOCKET_DIR, sock)
    if os.path.exists(custom):
        return ["tmux", "-S", custom]
    return ["tmux", "-L", sock]

def ensure_dbus_env(env=None):
    if env is None:
        env = os.environ
    uid = os.getuid()
    xdg_dir = env.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
    if not os.path.exists(xdg_dir):
        xdg_dir = f"/run/user/{uid}"
    env["XDG_RUNTIME_DIR"] = xdg_dir

    if "DBUS_SESSION_BUS_ADDRESS" not in env or not env["DBUS_SESSION_BUS_ADDRESS"]:
        bus_path = f"{xdg_dir}/bus"
        if os.path.exists(bus_path):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus_path}"

    local_bin = os.path.expanduser("~/.local/bin")
    curr_path = env.get("PATH", "")
    path_parts = curr_path.split(":") if curr_path else []
    if local_bin not in path_parts:
        env["PATH"] = f"{local_bin}:{curr_path}" if curr_path else local_bin

    if "WAYLAND_DISPLAY" not in env or not env["WAYLAND_DISPLAY"]:
        if os.path.isdir(xdg_dir):
            for name in sorted(os.listdir(xdg_dir)):
                if name.startswith("wayland-") and not name.endswith(".lock"):
                    env["WAYLAND_DISPLAY"] = name
                    break
        if "WAYLAND_DISPLAY" not in env or not env["WAYLAND_DISPLAY"]:
            env["WAYLAND_DISPLAY"] = "wayland-1"

    return env

def clean_tmux_env():
    base_env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    return ensure_dbus_env(base_env)

def run_tmux_proc(args, socket_name=None, capture_output=True, text=True, timeout=5):
    sock = normalize_sock_name(socket_name)
    prefix = tmux_prefix_for(socket_name)
    return subprocess.run(prefix + args, capture_output=capture_output, text=text, timeout=timeout, env=clean_tmux_env())

def handle_api_tmux_hierarchy(socket_name=None, node_name=None, force_refresh=False):
    if node_name and not _is_local_node_name(node_name):
        probed = probe_remote_node_tmux(node_name, force_refresh=force_refresh)
        sockets = (probed or {}).get("sockets", [])
        target_sock = (socket_name or "default").strip() or "default"
        matched = next((s for s in sockets if s.get("socket_name") == target_sock), None)
        if matched is None and sockets:
            matched = sockets[0]
            target_sock = matched.get("socket_name", target_sock)
        return {
            "status": "ok" if not (probed or {}).get("error") else "error",
            "node": node_name,
            "socket": target_sock,
            "sockets": [s.get("socket_name") for s in sockets],
            "sessions": (matched or {}).get("sessions", []),
            "windows": (matched or {}).get("windows", []),
            "panes": (matched or {}).get("panes", []),
            "error": (probed or {}).get("error")
        }

    sock = None if (not socket_name or socket_name == "default") else socket_name
    prefix = tmux_prefix_for(socket_name)
    env = clean_tmux_env()
    try:
        res_sess = subprocess.run(prefix + ["list-sessions", "-F", "#{session_name}|#{session_windows}|#{session_attached}"], capture_output=True, text=True, env=env)
        res_win = subprocess.run(prefix + ["list-windows", "-a", "-F", "#{session_name}|#{window_index}|#{window_name}|#{window_active}|#{window_panes}"], capture_output=True, text=True, env=env)
        res_pane = subprocess.run(prefix + ["list-panes", "-a", "-F", "#{session_name}|#{window_index}|#{pane_index}|#{pane_title}|#{pane_active}|#{pane_current_command}"], capture_output=True, text=True, env=env)

        sessions = []
        if res_sess.returncode == 0 and res_sess.stdout:
            for line in res_sess.stdout.splitlines():
                parts = line.split("|")
                if len(parts) >= 3:
                    sess_name = parts[0]
                    snippet = []
                    try:
                        cap = subprocess.run(prefix + ["capture-pane", "-pt", f"{sess_name}:0", "-S", "-4"], capture_output=True, text=True, timeout=1, env=env)
                        if cap.returncode == 0 and cap.stdout:
                            snippet = [l.strip() for l in cap.stdout.splitlines() if l.strip()][-2:]
                    except Exception:
                        snippet = []

                    sessions.append({
                        "name": sess_name,
                        "windows_count": parts[1],
                        "attached": parts[2] == "1",
                        "snippet": snippet
                    })

        windows = []
        if res_win.returncode == 0 and res_win.stdout:
            for line in res_win.stdout.splitlines():
                parts = line.split("|")
                if len(parts) >= 5:
                    win_target = f"{parts[0]}:{parts[1]}"
                    win_snippet = []
                    try:
                        cap = subprocess.run(prefix + ["capture-pane", "-pt", win_target, "-S", "-10"], capture_output=True, text=True, timeout=1, env=env)
                        if cap.returncode == 0 and cap.stdout:
                            win_snippet = [l.rstrip() for l in cap.stdout.splitlines() if l.rstrip()][-10:]
                    except Exception:
                        win_snippet = []

                    windows.append({
                        "session": parts[0],
                        "index": parts[1],
                        "name": parts[2],
                        "active": parts[3] == "1",
                        "panes_count": parts[4],
                        "snippet": win_snippet
                    })

        panes = []
        if res_pane.returncode == 0 and res_pane.stdout:
            for line in res_pane.stdout.splitlines():
                parts = line.split("|")
                if len(parts) >= 6:
                    panes.append({
                        "session": parts[0],
                        "win_index": parts[1],
                        "pane_index": parts[2],
                        "title": parts[3],
                        "active": parts[4] == "1",
                        "cmd": parts[5]
                    })

        return {
            "status": "ok",
            "socket": socket_name or "default",
            "sessions": sessions,
            "windows": windows,
            "panes": panes
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_node_sockets(target_node=None, refresh=False):
    try:
        nodes_list = []
        try:
            ts_out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=4).stdout
            if ts_out:
                ts_data = json.loads(ts_out)
                self_node = ts_data.get("Self", {})
                nodes_list.append({
                    "hostname": self_node.get("HostName", "tp"),
                    "ip": (self_node.get("TailscaleIPs") or [get_primary_host_ip()])[0],
                    "os": self_node.get("OS", "linux"),
                    "online": True,
                    "is_self": True
                })
                for peer in ts_data.get("Peer", {}).values():
                    nodes_list.append({
                        "hostname": peer.get("HostName", "unknown"),
                        "ip": (peer.get("TailscaleIPs") or ["N/A"])[0],
                        "os": peer.get("OS", "unknown"),
                        "online": peer.get("Online", False),
                        "is_self": False
                    })
        except Exception:
            nodes_list = [{
                "hostname": "tp",
                "ip": "127.0.0.1",
                "os": "linux",
                "online": True,
                "is_self": True
            }]

        local_sockets = []
        uid = os.getuid()
        socket_dir = f"/tmp/tmux-{uid}"
        socket_paths = []
        if os.path.exists(socket_dir):
            for fname in os.listdir(socket_dir):
                fpath = os.path.join(socket_dir, fname)
                try:
                    socket_paths.append((fname, fpath))
                except Exception:
                    pass

        custom_dir = os.path.expanduser("~/.config/tmux/sockets")
        if os.path.exists(custom_dir):
            for fname in os.listdir(custom_dir):
                fpath = os.path.join(custom_dir, fname)
                if not any(sp[0] == fname for sp in socket_paths):
                    socket_paths.append((fname, fpath))

        if not socket_paths:
            socket_paths = [("default", f"/tmp/tmux-{uid}/default")]
        elif not any(sp[0] == "default" for sp in socket_paths):
            socket_paths.insert(0, ("default", f"/tmp/tmux-{uid}/default"))

        res_tuple = get_ttyd_client_info()
        web_client_sess = res_tuple[2]
        web_client_sock = res_tuple[4]

        env = clean_tmux_env()
        for sock_name, sock_path in socket_paths:
            sessions = []
            try:
                sock_arg = normalize_sock_name(sock_name)
                prefix = tmux_prefix_for(sock_name)
                res = subprocess.run(prefix + ["list-sessions", "-F", "#{session_name}|#{session_windows}|#{session_attached}|#{session_created}"], capture_output=True, text=True, timeout=2, env=env)
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.strip().splitlines():
                        parts = line.split("|")
                        if len(parts) >= 3:
                            att_count = int(parts[2]) if parts[2].isdigit() else (1 if parts[2] == "1" else 0)
                            is_web_active = (web_client_sess == parts[0]) and (normalize_sock_name(web_client_sock) == normalize_sock_name(sock_name))
                            is_attached = (att_count > 0) or is_web_active
                            sessions.append({
                                "name": parts[0],
                                "windows_count": parts[1],
                                "attached": is_attached,
                                "active_web": is_web_active,
                                "created": parts[3] if len(parts) > 3 else ""
                            })
            except Exception:
                pass
            
            local_sockets.append({
                "socket_name": sock_name,
                "socket_path": sock_path,
                "sessions": sessions
            })

        all_local_sessions = set()
        for sock in local_sockets:
            for s in sock["sessions"]:
                all_local_sessions.add(s["name"])

        for n in nodes_list:
            if n["is_self"]:
                n["sockets"] = local_sockets
                n["has_active_session"] = True
            else:
                host = n.get("hostname", "")
                cached_socks = []
                with REMOTE_TMUX_CACHE_LOCK:
                    c_entry = REMOTE_TMUX_CACHE.get(host.lower())
                    if c_entry and (time.time() - c_entry.get("ts", 0)) < REMOTE_TMUX_CACHE_TTL:
                        cached_socks = (c_entry.get("data") or {}).get("sockets", [])
                if (target_node and host.lower() == target_node.strip().lower() and (refresh or not cached_socks)) or (refresh and n.get("online")):
                    probed = probe_remote_node_tmux(host, n.get("ip"), force_refresh=refresh)
                    cached_socks = (probed or {}).get("sockets", [])
                elif n.get("online") and not cached_socks:
                    # Warm remote socket cache in background so subsequent swipes/dropdowns are instant
                    threading.Thread(target=probe_remote_node_tmux, args=(host, n.get("ip")), daemon=True).start()
                n["sockets"] = cached_socks
                n["has_active_session"] = f"remote_{host}" in all_local_sessions or any(s.get("sessions") for s in cached_socks)
        return {"status": "ok", "nodes": nodes_list}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def _load_hub_module():
    cli_src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "cli", "src"))
    if cli_src not in sys.path:
        sys.path.insert(0, cli_src)
    from local import hub as hub_mod
    return hub_mod

def _get_client_ip(handler):
    return (handler.client_address[0] if getattr(handler, "client_address", None) else "") or ""


def _load_tailnet_auth():
    cli_src = os.path.abspath(os.path.join(PWA_DIR, "..", "..", "cli", "src"))
    if cli_src not in sys.path:
        sys.path.insert(0, cli_src)
    try:
        from lock import tailnet_auth
        return tailnet_auth
    except ImportError:
        return None


def _is_trusted_tailnet_client(client_ip):
    if not client_ip:
        return False, None
    ta = _load_tailnet_auth()
    if not ta or not hasattr(ta, "resolve_tailnet_peer"):
        return False, None
    try:
        peer = ta.resolve_tailnet_peer(client_ip)
        if isinstance(peer, dict) and peer and peer.get("trusted", True):
            return True, peer
        if peer and not isinstance(peer, dict):
            return True, peer
        return False, None
    except Exception:
        return False, None


def _owner_hub_cookie_header():
    try:
        owner_tenant = _load_hub_module().load_tenants().get("owner") or {}
        tok = owner_tenant.get("token") or ""
        if not tok:
            return ""
        tok_q = urllib.parse.quote(tok, safe="")
        return f"pixos_hub_token={tok_q}; Max-Age=2592000; Path=/; HttpOnly; SameSite=Lax"
    except Exception:
        return ""


def _extract_hub_token(handler):
    """Extract bearer/cookie/query token from an HTTP request."""
    if "?" in handler.path:
        qs = urllib.parse.parse_qs(handler.path.split("?", 1)[1])
        qtok = (qs.get("token") or [None])[0]
        if qtok:
            return qtok.strip(), True
    auth = handler.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), False
    cookie_hdr = handler.headers.get("Cookie", "")
    for part in cookie_hdr.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            if k.strip() == "pixos_hub_token" and v.strip():
                return urllib.parse.unquote(v.strip()), False
    return None, False


def _resolve_request_tenant(handler):
    """Return (tenant_dict, token_from_query) or (None, False). Localhost and Tailnet peers are trusted as 'owner'."""
    hub_mod = _load_hub_module()
    client_ip = _get_client_ip(handler)
    if client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
        return hub_mod.load_tenants().get("owner"), False
    tok, from_query = _extract_hub_token(handler)
    if tok:
        return hub_mod.resolve_tenant_by_token(tok), from_query
    if _is_trusted_tailnet_client(client_ip)[0]:
        handler._should_set_owner_cookie = True
        return hub_mod.load_tenants().get("owner"), False
    return None, False


def _send_hub_json(handler, payload, code=200):
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def render_hub_auth_gate_html():
    return """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PiX OS Hub — Tenant Pairing</title>
<style>body{margin:0;font-family:system-ui,sans-serif;background:#020617;color:#f8fafc;display:flex;align-items:center;justify-content:center;min-height:100vh;padding:16px}
.box{max-width:420px;width:100%;background:#0f172a;border:1.5px solid #38bdf8;border-radius:16px;padding:20px;display:flex;flex-direction:column;gap:12px}
input{background:#020617;color:#f8fafc;border:1px solid #334155;border-radius:10px;padding:10px;font-size:14px;font-family:monospace}
button{background:#0284c7;color:#fff;border:1px solid #38bdf8;border-radius:10px;padding:10px;font-weight:700;cursor:pointer}</style></head>
<body><div class="box"><h2 style="margin:0;color:#7dd3fc;">🔐 PiX OS Hub Access</h2>
<p style="margin:0;font-size:13px;color:#94a3b8;">Enter your tenant pairing token (or open a pairing URL from <code>pixos hub tenant token</code>).</p>
<form method="GET" action="/hub/" style="display:flex;flex-direction:column;gap:10px;">
<input name="token" type="password" placeholder="Paste tenant token..." required autofocus>
<button type="submit">Unlock Hub</button></form>
<button onclick="tryFailover()" style="background:rgba(56,189,248,0.14);color:#7dd3fc;">🔄 Try Next Failover Hub</button></div>
<script>function tryFailover(){try{var list=JSON.parse(localStorage.getItem('pixos_hub_failover')||'[]');var cur=location.hostname;var next=list.find(x=>x.ip&&x.ip!==cur);if(next&&next.hub_url)location.href=next.hub_url;}catch(e){}}</script></body></html>"""


def handle_api_hub_overview(refresh=False, tenant=None):
    try:
        hub_mod = _load_hub_module()
        state = hub_mod.collect_hub_state(refresh_fleet=refresh, tenant=tenant)
        if refresh:
            state["mesh_sync"] = hub_mod.sync_hub_mesh()
        ns = handle_api_node_sockets()
        sock_map = {}
        for n in ns.get("nodes", []):
            sock_map[(n.get("hostname") or "").lower()] = n.get("sockets", [])
        for n in state.get("nodes", []):
            n["sockets"] = sock_map.get((n.get("hostname") or "").lower(), [])
        state["status"] = "ok"
        return state
    except Exception as e:
        return {"status": "error", "error": str(e), "nodes": [], "local_routes": []}

def handle_api_hub_runtime(node_name=None, action="status"):
    try:
        hub_mod = _load_hub_module()
        if action == "status" and not node_name:
            state = hub_mod.collect_hub_state(refresh_fleet=False)
            runtimes = []
            for n in state.get("nodes", []):
                if not n.get("online"):
                    continue
                rt = hub_mod.probe_node_runtime(n["hostname"], ip=n.get("ip"), is_self=bool(n.get("is_self")))
                rt["pinned"] = bool(n.get("pinned_server"))
                rt["hub_url"] = n.get("hub_url", "")
                rt["pwa_url"] = n.get("pwa_url", "")
                runtimes.append(rt)
            return {
                "status": "ok",
                "services": hub_mod.HUB_RUNTIME_SERVICES,
                "runtimes": runtimes,
            }
        res = hub_mod.set_node_runtime(node_name or hub_mod.get_local_hostname(), action=action)
        res["status"] = "ok"
        return res
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_tailnet_proxy(handler, method="GET"):
    """Proxy /tailnet/<node>/<service>/<subpath> over the Tailscale/WireGuard/NetBird mesh."""
    import ssl
    import urllib.request
    import urllib.error

    req_tenant, _ = _resolve_request_tenant(handler)
    if not req_tenant:
        return _send_hub_json(handler, {"status": "error", "error": "Unauthorized: tenant token required"}, code=401)

    raw_path = handler.path
    path_only, _, query_str = raw_path.partition("?")
    parts = [p for p in path_only.split("/") if p]
    # parts[0] == 'tailnet'
    if len(parts) < 2:
        handler.send_response(302)
        handler.send_header("Location", "/hub/")
        handler.end_headers()
        return

    hub_mod = _load_hub_module()
    if len(parts) == 2:
        node_name = None
        service_name = urllib.parse.unquote(parts[1])
        rest_path = ""
    else:
        first = urllib.parse.unquote(parts[1])
        peer_names = {
            (p.get("name") or "").lower()
            for p in hub_mod.list_tailscale_peers()
            if p.get("name")
        }
        is_local_svc = (
            first.lower() not in peer_names
            and (
                first.lower() in hub_mod.DEFAULT_PRESETS
                or hub_mod.RouteRegistry().get(first) is not None
                or first.isdigit()
            )
        )
        if is_local_svc:
            node_name = None
            service_name = first
            rest_path = "/".join(parts[2:])
        else:
            node_name = first
            service_name = urllib.parse.unquote(parts[2])
            rest_path = "/".join(parts[3:])

    target_node, base_url, _ = hub_mod.resolve_service_target(service_name, node=node_name)
    if not hub_mod.is_tenant_allowed(req_tenant, node=target_node, service=service_name):
        return _send_hub_json(handler, {
            "status": "error",
            "error": f"Forbidden for tenant '{req_tenant.get('id')}' on {target_node}/{service_name}",
        }, code=403)
    target_url = f"{base_url.rstrip('/')}/{rest_path}" if rest_path else f"{base_url.rstrip('/')}/"
    if query_str:
        target_url = f"{target_url}?{query_str}"

    body = None
    if method in ("POST", "PUT", "PATCH"):
        clen = int(handler.headers.get("Content-Length", "0") or "0")
        if clen > 0:
            body = handler.rfile.read(clen)

    fwd_headers = {}
    for hk in ("Accept", "Content-Type", "Authorization", "Cookie", "User-Agent"):
        hv = handler.headers.get(hk)
        if hv:
            fwd_headers[hk] = hv

    req = urllib.request.Request(target_url, data=body, headers=fwd_headers, method=method)
    ctx = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(req, timeout=8, context=ctx) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if "text/event-stream" in ctype.lower():
                handler.send_response(resp.status)
                for rk, rv in resp.getheaders():
                    rl = rk.lower()
                    if rl in ("transfer-encoding", "connection", "content-length"):
                        continue
                    handler.send_header(rk, rv)
                handler.end_headers()
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    handler.wfile.write(line)
                    handler.wfile.flush()
                return
            resp_bytes = resp.read()
            handler.send_response(resp.status)
            prefix = f"/tailnet/{urllib.parse.quote(target_node or '')}/{urllib.parse.quote(service_name)}"
            for rk, rv in resp.getheaders():
                rl = rk.lower()
                if rl in ("transfer-encoding", "connection", "content-length"):
                    continue
                if rl == "location" and rv.startswith("/"):
                    rv = prefix + rv
                handler.send_header(rk, rv)
            handler.send_header("Content-Length", str(len(resp_bytes)))
            handler.end_headers()
            handler.wfile.write(resp_bytes)
    except urllib.error.HTTPError as he:
        err_body = he.read()
        handler.send_response(he.code)
        handler.send_header("Content-Type", he.headers.get("Content-Type", "text/plain"))
        handler.send_header("Content-Length", str(len(err_body)))
        handler.end_headers()
        handler.wfile.write(err_body)
    except Exception as e:
        msg = json.dumps({
            "status": "error",
            "error": f"Tailnet tunnel proxy to {target_url} failed: {e}",
            "node": target_node,
            "service": service_name,
        }).encode("utf-8")
        handler.send_response(502)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(msg)))
        handler.end_headers()
        handler.wfile.write(msg)

def render_hub_portal_html():
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>PiX OS Hub — Tailnet &amp; WireGuard Gateway</title>
<style>
  :root { color-scheme: dark; --bg: #020617; --card: #0f172a; --border: #1e293b; --accent: #38bdf8; --green: #22c55e; --text: #f8fafc; --muted: #94a3b8; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: radial-gradient(circle at top, #0f172a 0%, #020617 65%); color: var(--text); padding: 16px; }
  .wrap { max-width: 1080px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }
  .hero { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 16px 18px; background: rgba(15,23,42,0.92); border: 1.5px solid var(--accent); border-radius: 16px; }
  .hero h1 { margin: 0; font-size: 18px; color: #7dd3fc; display: flex; align-items: center; gap: 8px; }
  .hero p { margin: 4px 0 0 0; font-size: 12px; color: var(--muted); }
  .btn { cursor: pointer; border-radius: 10px; border: 1px solid var(--accent); background: rgba(56,189,248,0.14); color: #7dd3fc; padding: 8px 12px; font-size: 12px; font-weight: 700; text-decoration: none; display: inline-flex; align-items: center; gap: 6px; }
  .btn.primary { background: #0284c7; color: #fff; border-color: #38bdf8; }
  .btn.green { border-color: var(--green); color: #86efac; background: rgba(34,197,94,0.14); }
  .panel { background: rgba(15,23,42,0.88); border: 1px solid var(--border); border-radius: 14px; padding: 14px; }
  .panel h2 { margin: 0 0 10px 0; font-size: 13px; text-transform: uppercase; letter-spacing: 0.6px; color: var(--muted); display: flex; justify-content: space-between; align-items: center; }
  .addr-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  select, input { background: #020617; color: var(--text); border: 1px solid #334155; border-radius: 10px; padding: 9px 11px; font-size: 13px; outline: none; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 10px; }
  .card { background: #020617; border: 1px solid #1e293b; border-radius: 12px; padding: 12px; display: flex; flex-direction: column; gap: 8px; }
  .card.online { border-color: rgba(34,197,94,0.45); }
  .card-head { display: flex; justify-content: space-between; align-items: center; font-weight: 800; font-size: 14px; }
  .badge { font-size: 10px; padding: 2px 7px; border-radius: 999px; font-weight: 800; }
  .badge.on { background: rgba(34,197,94,0.2); color: #4ade80; border: 1px solid rgba(34,197,94,0.45); }
  .badge.off { background: rgba(148,163,184,0.12); color: #94a3b8; border: 1px solid #334155; }
  .badge.warn { background: rgba(245,158,11,0.18); color: #fbbf24; border: 1px solid rgba(245,158,11,0.45); }
  .badge.crit { background: rgba(239,68,68,0.2); color: #fca5a5; border: 1px solid rgba(239,68,68,0.5); }
  .badge.claim { background: rgba(168,85,247,0.18); color: #d8b4fe; border: 1px solid rgba(168,85,247,0.45); }
  .badge.parked { background: rgba(56,189,248,0.16); color: #7dd3fc; border: 1px solid rgba(56,189,248,0.45); }
  .telem-strip { display: flex; flex-direction: column; gap: 5px; padding: 7px 9px; background: rgba(15,23,42,0.75); border: 1px solid #1e293b; border-radius: 9px; }
  .telem-row { display: flex; align-items: center; gap: 7px; font-family: monospace; font-size: 11px; color: #cbd5e1; }
  .telem-lbl { width: 32px; color: var(--muted); flex-shrink: 0; }
  .telem-bar { flex: 1; height: 6px; background: #1e293b; border-radius: 999px; overflow: hidden; }
  .telem-fill { height: 100%; border-radius: 999px; transition: width 0.25s ease; }
  .telem-val { width: 42px; text-align: right; flex-shrink: 0; }
  .warn-pills { display: flex; flex-wrap: wrap; gap: 4px; }
  .meta { font-family: monospace; font-size: 11px; color: var(--muted); }
  .actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px; }
  .toast { position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%) translateY(16px); background: rgba(15,23,42,0.96); color: #e2e8f0; border: 1px solid var(--accent); border-radius: 12px; padding: 10px 16px; font-size: 13px; font-weight: 600; z-index: 9999; opacity: 0; pointer-events: none; transition: opacity 0.18s ease, transform 0.18s ease; box-shadow: 0 10px 30px rgba(0,0,0,0.45); max-width: calc(100vw - 32px); text-align: center; }
  .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
  .toast.err { border-color: #f87171; color: #fecaca; }
  .qr-modal-backdrop { position: fixed; inset: 0; background: rgba(2,6,23,0.82); backdrop-filter: blur(4px); display: none; align-items: center; justify-content: center; padding: 16px; z-index: 9998; }
  .qr-modal-backdrop.open { display: flex; }
  .qr-modal { width: 100%; max-width: 420px; background: #0f172a; border: 1.5px solid var(--accent); border-radius: 16px; padding: 16px; display: flex; flex-direction: column; gap: 12px; box-shadow: 0 20px 50px rgba(0,0,0,0.6); }
  .qr-modal-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
  .qr-modal-head h3 { margin: 0; font-size: 15px; color: #7dd3fc; }
  .qr-tabs { display: flex; flex-wrap: wrap; gap: 6px; }
  .btn.active { background: #0284c7; color: #fff; border-color: #38bdf8; }
  .qr-tabs .btn.active { background: #0284c7; color: #fff; border-color: #38bdf8; }
  .qr-svg-box { background: #ffffff; border-radius: 12px; padding: 12px; display: flex; align-items: center; justify-content: center; min-height: 200px; }
  .qr-svg-box svg { width: 200px; height: 200px; max-width: 100%; display: block; }
  .qr-url-box { font-family: monospace; font-size: 11px; color: #cbd5e1; background: #020617; border: 1px solid #334155; border-radius: 8px; padding: 8px 10px; word-break: break-all; }
  @media (max-width: 600px) {
    body { padding: 10px; }
    .hero { padding: 12px; }
    .btn, select, input { min-height: 44px; font-size: 13px; }
    .addr-row { flex-direction: column; align-items: stretch; }
    .addr-row select, .addr-row input, .addr-row .btn { width: 100%; min-width: 0; }
    .grid { grid-template-columns: 1fr; }
    .actions .btn { flex: 1 1 auto; justify-content: center; }
    .panel h2 { flex-wrap: wrap; gap: 8px; }
  }
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div>
      <h1>🌐 PiX OS Tailnet Hub <span id="hub-host-pill" style="font-size:11px;color:#4ade80;font-family:monospace;"></span></h1>
      <p>Precursor gateway: select any Tailnet / WireGuard device address or launch secured <code>/tailnet/</code> services.</p>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
      <select id="hub-tenant-select" onchange="onSelectTenant(this.value)" title="Multi-Tenant Scope" style="padding:7px 10px;font-size:12px;"></select>
      <button class="btn" onclick="copyTenantPairLink()" title="Copy pairing URL with tenant token">🔗 Pair Link</button>
      <button class="btn" onclick="createTenantPrompt()" title="Create scoped tenant profile">+ Tenant</button>
      <a class="btn primary" href="/">💻 Main PWA Terminal</a>
      <a class="btn" href="/lock-qr">🔒 Lock Portal</a>
      <button class="btn green" onclick="wakeAllFleetHub(this)">⚡ Wake All Fleet</button>
      <button class="btn" onclick="discoverFleetMacsHub(this)">🔍 Discover MACs</button>
      <button class="btn" onclick="syncHubFleet(this)">🔄 Sync Mesh</button>
    </div>
  </div>

  <div class="panel">
    <h2><span>Select Tailnet Address</span><span id="wg-badge" style="color:#4ade80;font-family:monospace;"></span></h2>
    <div class="addr-row">
      <select id="tailnet-node-select" onchange="onSelectNodeAddr(this.value)" style="min-width:220px;"></select>
      <input id="tailnet-custom-addr" type="text" placeholder="100.x.y.z or hostname (optional :port)" style="flex:1;min-width:200px;font-family:monospace;">
      <button class="btn primary" onclick="launchSelectedAddress('pwa')">🚀 Open Node PWA</button>
      <button class="btn green" onclick="launchSelectedAddress('hub')">🌐 Open Node /hub/</button>
      <button class="btn" onclick="launchSelectedAddress('proxy')">🔌 Bridge via Local PWA</button>
    </div>
  </div>

  <div class="panel">
    <h2><span>Always-On Server Runtimes (Mobile Fallback &amp; High Uptime)</span><button class="btn" onclick="loadHubRuntimes()" style="padding:4px 9px;font-size:11px;">🔄 Probe Runtimes</button></h2>
    <div id="hub-runtimes-grid" class="grid"><div class="meta">Probing server runtimes...</div></div>
  </div>

  <div class="panel" id="hub-waypipe-panel">
    <h2>
      <span>Waypipe App Launcher (Phone Stream / Desktop)</span>
      <span style="display:flex;gap:8px;align-items:center;">
        <a class="btn green" id="hub-waypipe-stream-link" href="/tailnet/tp/decentralized/" style="padding:4px 9px;font-size:11px;">📺 Open Stream</a>
        <button class="btn" onclick="loadHubWaypipe()" style="padding:4px 9px;font-size:11px;">🔄 Refresh</button>
      </span>
    </h2>
    <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:10px;">
      <button type="button" class="btn active" id="wp-target-phone" onclick="setHubWaypipeTarget('phone')">📱 Stream to Phone (:7690)</button>
      <button type="button" class="btn" id="wp-target-desktop" onclick="setHubWaypipeTarget('desktop')">🖥 Desktop Display (:7683, auto-thaw)</button>
    </div>
    <div class="addr-row" style="margin-bottom:10px;">
      <select id="hub-waypipe-host" style="min-width:160px;">
        <option value="local">local</option>
      </select>
      <input id="hub-waypipe-cmd" type="text" placeholder="App command (e.g. firefox, alacritty, code)" style="flex:1;min-width:180px;font-family:monospace;" onkeydown="if(event.key==='Enter')launchHubWaypipe()">
      <button class="btn primary" id="hub-waypipe-launch-btn" onclick="launchHubWaypipe()">🚀 Launch</button>
    </div>
    <div id="hub-waypipe-quick-apps" class="actions" style="margin-bottom:10px;">
      <button type="button" class="btn" onclick="launchHubWaypipe('firefox')">firefox</button>
      <button type="button" class="btn" onclick="launchHubWaypipe('alacritty')">alacritty</button>
      <button type="button" class="btn" onclick="launchHubWaypipe('code')">code</button>
      <button type="button" class="btn" onclick="launchHubWaypipe('thunar')">thunar</button>
    </div>
    <div id="hub-waypipe-sessions" class="grid"><div class="meta">Loading Waypipe sessions...</div></div>
  </div>

  <div class="panel" id="hub-heads-panel">
    <h2>
      <span>Heads, VNC &amp; Agent-Claimed Slots (Local + Tailnet)</span>
      <span style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <button class="btn" onclick="freezeIdleAgentsHub(this)" style="padding:4px 9px;font-size:11px;">❄️ Freeze Idle Agents</button>
        <button class="btn" onclick="loadHubState(true)" style="padding:4px 9px;font-size:11px;">🔄 Refresh</button>
      </span>
    </h2>
    <div id="hub-heads-grid" class="grid"><div class="meta">Loading heads &amp; agent slots...</div></div>
  </div>

  <div class="panel">
    <h2>
      <span>Connected Tailnet Devices</span>
      <span style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <input id="hub-node-filter" type="search" placeholder="Filter devices..." oninput="renderHubState()" style="padding:5px 10px;font-size:12px;min-width:150px;">
        <label style="font-size:11px;text-transform:none;cursor:pointer;display:inline-flex;align-items:center;gap:4px;"><input type="checkbox" id="show-offline-cb" onchange="renderHubState()" style="min-height:auto;"> Show offline</label>
      </span>
    </h2>
    <div id="hub-nodes-grid" class="grid">Loading tailnet devices...</div>
  </div>

  <div class="panel">
    <h2><span>Local &amp; Fleet Services via <code>/tailnet/</code> WireGuard Tunnel</span><span style="font-size:11px;text-transform:none;">CLI: <code>pixos hub</code> / <code>hub</code></span></h2>
    <div id="hub-services-grid" class="grid">Loading services...</div>
  </div>
</div>

<script>
let HUB_STATE = null;
let HUB_RUNTIMES = {};
let HUB_TELEMETRY = {};
let HUB_HEADS = [];
let ACTIVE_TENANT = new URLSearchParams(window.location.search).get('tenant') || localStorage.getItem('pixos_hub_tenant') || 'owner';

async function loadHubOverview(refresh = false) {
  try {
    const res = await fetch('/api/hub/overview?tenant=' + encodeURIComponent(ACTIVE_TENANT) + (refresh ? '&refresh=1' : ''), { cache: 'no-store' });
    if (res.status === 401) { window.location.reload(); return; }
    HUB_STATE = await res.json();
    try {
      if (HUB_STATE && Array.isArray(HUB_STATE.failover_servers)) {
        localStorage.setItem('pixos_hub_failover', JSON.stringify(HUB_STATE.failover_servers));
      }
    } catch (e) {}
    renderHubState();
  } catch (err) {
    tryFailoverRedirect();
  }
}

async function tryFailoverRedirect() {
  try {
    const list = JSON.parse(localStorage.getItem('pixos_hub_failover') || '[]');
    const cur = window.location.hostname;
    for (const srv of list) {
      if (!srv.ip || srv.ip === cur) continue;
      try {
        const ctl = new AbortController();
        setTimeout(() => ctl.abort(), 1800);
        const r = await fetch('http://' + srv.ip + ':7681/api/health', { signal: ctl.signal });
        if (r.ok) {
          window.location.href = srv.hub_url;
          return;
        }
      } catch (_) {}
    }
  } catch (_) {}
}

async function copyTenantPairLink() {
  const res = await fetch('/api/hub/pair?tenant=' + encodeURIComponent(ACTIVE_TENANT), { cache: 'no-store' });
  const d = await res.json();
  if (d && d.pair_url) {
    try { await navigator.clipboard.writeText(d.pair_url); } catch (_) {}
    prompt('Mobile / Remote Pairing URL for tenant "' + ACTIVE_TENANT + '":', d.pair_url);
  } else {
    alert(d.error || 'Owner session required to mint pairing URL');
  }
}

function onSelectTenant(tid) {
  ACTIVE_TENANT = tid || 'owner';
  try { localStorage.setItem('pixos_hub_tenant', ACTIVE_TENANT); } catch (e) {}
  loadHubOverview(false);
}

async function createTenantPrompt() {
  const tid = prompt('New tenant ID (e.g. mobile, work, guest):');
  if (!tid) return;
  const nodes = prompt('Allowed nodes (comma-separated, or * for all):', '*');
  const services = prompt('Allowed services (comma-separated, or * for all):', '*');
  await fetch('/api/hub/tenants', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      action: 'set',
      id: tid.trim(),
      label: tid.trim(),
      allowed_nodes: (nodes || '*').split(',').map(s => s.trim()),
      allowed_services: (services || '*').split(',').map(s => s.trim()),
    })
  });
  ACTIVE_TENANT = tid.trim().toLowerCase();
  try { localStorage.setItem('pixos_hub_tenant', ACTIVE_TENANT); } catch (e) {}
  await loadHubOverview(false);
}

async function loadHubRuntimes() {
  const res = await fetch('/api/hub/runtime', { cache: 'no-store' });
  const data = await res.json();
  HUB_RUNTIMES = {};
  (data.runtimes || []).forEach(rt => {
    HUB_RUNTIMES[(rt.node || '').toLowerCase()] = rt;
  });
  renderHubRuntimes(data.runtimes || []);
  renderHubState();
}

async function setNodeRuntime(node, action) {
  const res = await fetch('/api/hub/runtime', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ node, action })
  });
  const data = await res.json();
  if (data && data.node) {
    HUB_RUNTIMES[data.node.toLowerCase()] = data;
  }
  await loadHubOverview(false);
  await loadHubRuntimes();
}

function renderHubRuntimes(list) {
  const grid = document.getElementById('hub-runtimes-grid');
  if (!grid) return;
  if (!list.length) {
    grid.innerHTML = '<div class="meta">No online runtimes probed yet.</div>';
    return;
  }
  const sorted = [...list].sort((a, b) => (b.pinned ? 1 : 0) - (a.pinned ? 1 : 0) || (b.active_count || 0) - (a.active_count || 0));
  grid.innerHTML = sorted.map(rt => {
    const svcs = Object.entries(rt.services || {}).map(([k, v]) => {
      const short = k.replace('.service', '').replace('syscontrol-', '');
      const ok = v === 'active';
      return `<span class="badge ${ok ? 'on' : 'off'}">${esc(short)}: ${esc(v)}</span>`;
    }).join(' ');
    return `
      <div class="card ${rt.active_count > 0 ? 'online' : ''}">
        <div class="card-head">
          <span>⚡ ${esc(rt.node)} ${rt.pinned ? '<span class="badge on">SERVER</span>' : ''}</span>
          <span class="badge ${rt.linger ? 'on' : 'off'}">${rt.linger ? 'LINGER ON' : 'LINGER OFF'}</span>
        </div>
        <div class="meta">${esc(rt.ip)} · ${rt.active_count}/${rt.total_count} active · ${esc(rt.uptime || 'unknown')}</div>
        <div class="actions">${svcs}</div>
        <div class="actions">
          <button class="btn primary" onclick="setNodeRuntime('${esc(rt.node)}','enable')">⚡ Enable Server</button>
          <button class="btn" onclick="setNodeRuntime('${esc(rt.node)}','restart')">🔄 Restart</button>
          <button class="btn green" onclick="setNodeRuntime('${esc(rt.node)}','${rt.pinned ? 'unpin' : 'pin'}')">${rt.pinned ? '📌 Unpin' : '📌 Pin Server'}</button>
        </div>
      </div>
    `;
  }).join('');
}

async function syncHubFleet(btn) {
  const orig = btn ? btn.textContent : '🔄 Sync Mesh';
  if (btn) { btn.disabled = true; btn.textContent = '⏳ Syncing...'; }
  try {
    await fetch('/api/hub/sync', { method: 'POST' });
    await Promise.all([loadHubOverview(true), loadHubState(true)]);
    showHubToast('Mesh synced');
  } catch (_) {
    showHubToast('Mesh sync failed', true);
  } finally {
    if (btn) { btn.textContent = orig || '🔄 Sync Mesh'; btn.disabled = false; }
  }
}

async function discoverFleetMacsHub(btn) {
  const orig = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '⏳ Discovering...'; }
  try {
    const res = await fetch('/api/power/discover', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    const d = await res.json();
    if (btn) btn.textContent = `🔍 Found ${d.discovered || 0}`;
    showHubToast(`Discovered ${d.discovered || 0} fleet MAC(s)`);
    await loadHubOverview(true);
  } catch (_) {
    if (btn) btn.textContent = '⚠️ Err';
    showHubToast('MAC discovery failed', true);
  } finally {
    setTimeout(() => { if (btn) { btn.textContent = orig; btn.disabled = false; } }, 1800);
  }
}

async function powerActionHub(node, mode, btn) {
  const orig = btn ? btn.textContent : '';
  if (btn) btn.disabled = true;
  try {
    const res = await fetch('/api/power/node-action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ node, action: mode }),
    });
    const d = await res.json();
    if (btn) btn.textContent = d.ok ? '✅ Done' : '⚠️ Failed';
    showHubToast(d.ok ? `${mode} sent to ${node}` : (d.error || `${mode} failed for ${node}`), !d.ok);
    setTimeout(() => { if (btn) { btn.textContent = orig; btn.disabled = false; } }, 1800);
    if (mode === 'wake') setTimeout(() => loadHubOverview(true), 2500);
  } catch (_) {
    if (btn) { btn.textContent = '⚠️ Err'; setTimeout(() => { btn.textContent = orig; btn.disabled = false; }, 1800); }
    showHubToast(`${mode} error for ${node}`, true);
  }
}

async function wakeAllFleetHub(btn) {
  const orig = btn ? btn.textContent : '';
  if (btn) { btn.disabled = true; btn.textContent = '⏳ Waking Fleet...'; }
  try {
    const res = await fetch('/api/power/wake-all', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ include_self: false }),
    });
    const d = await res.json();
    if (btn) btn.textContent = `⚡ Woken ${d.woken || 0}/${d.total || 0}`;
    setTimeout(() => { if (btn) { btn.textContent = orig; btn.disabled = false; } loadHubOverview(true); }, 2200);
  } catch (_) {
    if (btn) { btn.textContent = orig; btn.disabled = false; }
  }
}

function onSelectNodeAddr(ip) {
  const inp = document.getElementById('tailnet-custom-addr');
  if (inp && ip) inp.value = ip;
}

function launchSelectedAddress(mode) {
  const sel = document.getElementById('tailnet-node-select');
  const inp = document.getElementById('tailnet-custom-addr');
  const raw = (inp.value || sel.value || '').trim();
  if (!raw) return;
  const opt = sel.options[sel.selectedIndex];
  const hostName = opt ? (opt.dataset.host || raw) : raw;
  if (mode === 'proxy') {
    window.location.href = '/node/' + encodeURIComponent(hostName);
    return;
  }
  const hasPort = /:\\d+$/.test(raw);
  const hostPort = hasPort ? raw : (raw + ':7681');
  const suffix = mode === 'hub' ? '/hub/' : '/';
  window.location.href = 'http://' + hostPort + suffix;
}

function esc(s) {
  return String(s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

function renderHubState() {
  if (!HUB_STATE) return;
  document.getElementById('hub-host-pill').textContent = '@' + (HUB_STATE.local_hostname || 'tp') + ' (' + (HUB_STATE.hub_ip || '') + ')';
  const wgs = HUB_STATE.wireguard_interfaces || [];
  const fo = HUB_STATE.failover_servers || [];
  document.getElementById('wg-badge').textContent =
    (wgs.length ? ('WG: ' + wgs.map(w => w.interface).join(', ')) : 'Tailscale / NetBird / WG') +
    (fo.length ? (' · Failover hubs: ' + fo.map(f => f.hostname).join(', ')) : '');

  const tSel = document.getElementById('hub-tenant-select');
  if (tSel && Array.isArray(HUB_STATE.tenants)) {
    tSel.innerHTML = HUB_STATE.tenants.map(t =>
      `<option value="${esc(t.id)}" ${t.id === (HUB_STATE.tenant && HUB_STATE.tenant.id) ? 'selected' : ''}>Tenant: ${esc(t.label || t.id)}</option>`
    ).join('');
  }

  const nodes = HUB_STATE.nodes || [];
  const showOff = document.getElementById('show-offline-cb').checked;
  const sel = document.getElementById('tailnet-node-select');
  const curVal = sel.value;
  sel.innerHTML = nodes.filter(n => n.online || showOff).map(n =>
    `<option value="${esc(n.ip)}" data-host="${esc(n.hostname)}" ${n.is_self ? 'selected' : ''}>${esc(n.hostname)}${n.is_self ? ' ★' : ''} (${esc(n.ip)}) ${n.online ? '●' : '○'}</option>`
  ).join('');
  if (curVal) sel.value = curVal;
  if (!document.getElementById('tailnet-custom-addr').value && sel.value) {
    document.getElementById('tailnet-custom-addr').value = sel.value;
  }

  const wpHostSel = document.getElementById('hub-waypipe-host');
  if (wpHostSel) {
    const prevWpHost = wpHostSel.value || 'local';
    const wpOpts = ['<option value="local">local</option>'].concat(
      nodes.filter(n => n.online).map(n =>
        `<option value="${esc(n.hostname)}">${esc(n.hostname)}${n.is_self ? ' ★' : ''} (${esc(n.ip)})</option>`
      )
    );
    wpHostSel.innerHTML = wpOpts.join('');
    if ([...wpHostSel.options].some(o => o.value === prevWpHost)) {
      wpHostSel.value = prevWpHost;
    }
  }
  const wpStreamLink = document.getElementById('hub-waypipe-stream-link');
  if (wpStreamLink && HUB_STATE.local_hostname && !HUB_WAYPIPE_STREAM_LOADED) {
    HUB_WAYPIPE_STREAM_PATH = '/tailnet/' + encodeURIComponent(HUB_STATE.local_hostname) + '/decentralized/';
    wpStreamLink.href = HUB_WAYPIPE_STREAM_PATH;
  }

  const nGrid = document.getElementById('hub-nodes-grid');
  const filterInp = document.getElementById('hub-node-filter');
  const filterQ = (filterInp ? filterInp.value : '').trim().toLowerCase();
  const visNodes = nodes.filter(n => {
    if (!(n.online || showOff)) return false;
    if (!filterQ) return true;
    return (n.hostname || '').toLowerCase().includes(filterQ) || (n.ip || '').toLowerCase().includes(filterQ);
  });
  nGrid.innerHTML = visNodes.map(n => {
    const sockNames = (n.sockets || []).map(s => s.socket_name).filter(Boolean);
    const rt = HUB_RUNTIMES[(n.hostname || '').toLowerCase()];
    const rtMeta = rt ? ` · runtime ${rt.active_count}/${rt.total_count}` : '';
    const xports = (n.transports || ['tailscale']).map(t => `<span class="badge on">${esc(t)}</span>`).join(' ');
    const stNode = HUB_TELEMETRY[(n.hostname || '').toLowerCase()];
    const telem = stNode && stNode.telemetry ? stNode.telemetry : null;
    let telemHtml = '';
    if (n.online && telem) {
      const cpu = Number(telem.cpu_pct || 0);
      const mem = Number(telem.mem_used_pct || 0);
      const cpuClr = cpu > 85 ? '#ef4444' : (cpu > 65 ? '#f59e0b' : '#38bdf8');
      const memClr = mem > 85 ? '#ef4444' : (mem > 65 ? '#f59e0b' : '#22c55e');
      const hasBat = telem.battery_pct !== null && telem.battery_pct !== undefined;
      const bat = hasBat ? Number(telem.battery_pct) : 0;
      const batClr = bat < 20 ? '#ef4444' : (bat < 50 ? '#f59e0b' : '#22c55e');
      const batLbl = telem.on_ac ? 'AC' : 'BAT';
      const warns = Array.isArray(stNode.warnings) && stNode.warnings.length ? stNode.warnings : (Array.isArray(telem.warnings) ? telem.warnings : []);
      const warnHtml = warns.length
        ? `<div class="warn-pills">${warns.map(w => `<span class="badge ${w === 'low_battery' || w === 'high_ram' ? 'crit' : 'warn'}">⚠ ${esc(w)}</span>`).join('')}</div>`
        : '';
      telemHtml = `
        <div class="telem-strip">
          <div class="telem-row"><span class="telem-lbl">CPU</span><div class="telem-bar"><div class="telem-fill" style="width:${Math.min(100, Math.max(0, cpu))}%;background:${cpuClr};"></div></div><span class="telem-val">${cpu.toFixed(0)}%</span></div>
          <div class="telem-row"><span class="telem-lbl">RAM</span><div class="telem-bar"><div class="telem-fill" style="width:${Math.min(100, Math.max(0, mem))}%;background:${memClr};"></div></div><span class="telem-val">${mem.toFixed(0)}%</span></div>
          ${hasBat ? `<div class="telem-row"><span class="telem-lbl">${batLbl}</span><div class="telem-bar"><div class="telem-fill" style="width:${Math.min(100, Math.max(0, bat))}%;background:${batClr};"></div></div><span class="telem-val">${bat.toFixed(0)}%</span></div>` : ''}
          ${warnHtml}
        </div>
      `;
    }
    return `
      <div class="card ${n.online ? 'online' : ''}">
        <div class="card-head">
          <span>🖥 ${esc(n.hostname)}${n.is_self ? ' ★' : ''}${n.pinned_server ? ' <span class="badge on">SERVER</span>' : ''}</span>
          <span class="badge ${n.online ? 'on' : 'off'}">${n.online ? 'ONLINE' : 'OFFLINE'}</span>
        </div>
        <div class="meta">${esc(n.ip)} · ${esc(n.os || 'linux')}${sockNames.length ? ' · socks: ' + esc(sockNames.join(', ')) : ''}${esc(rtMeta)}</div>
        ${telemHtml}
        <div class="actions">${xports}</div>
        <div class="actions">
          <a class="btn primary" href="${esc(n.pwa_url)}">💻 Direct PWA</a>
          <a class="btn green" href="${esc(n.hub_url)}">🌐 /hub/</a>
          <a class="btn" href="${esc(n.node_pwa_url)}">🔌 Node TTY</a>
          <button class="btn" onclick="openDeviceQrModal('${esc(n.hostname)}')">📱 QR</button>
          ${n.online ? `<button class="btn" onclick="setNodeRuntime('${esc(n.hostname)}','enable')">⚡ Set Server</button>` : ''}
          ${n.online
            ? `<button class="btn green" onclick="powerActionHub('${esc(n.hostname)}','thaw',this)">🔥 Thaw</button><button class="btn" onclick="powerActionHub('${esc(n.hostname)}','soft-suspend',this)">❄️ Soft-Suspend</button>`
            : `<button class="btn primary" onclick="powerActionHub('${esc(n.hostname)}','wake',this)">⚡ WoL Wake</button>`}
        </div>
      </div>
    `;
  }).join('') || '<div class="meta">No devices found.</div>';

  const sGrid = document.getElementById('hub-services-grid');
  const allSvcs = [];
  visNodes.forEach(n => {
    (n.services || []).forEach(s => allSvcs.push({ node: n.hostname, online: n.online, ...s }));
  });
  sGrid.innerHTML = allSvcs.map(s => `
    <div class="card ${s.online !== false ? 'online' : ''}">
      <div class="card-head">
        <span>🔗 ${esc(s.name)} <span style="color:#94a3b8;font-size:11px;">@${esc(s.node)}</span></span>
        <span class="badge ${s.online !== false ? 'on' : 'off'}">${esc(s.type || 'proxy')}</span>
      </div>
      <div class="meta">${esc(s.target || '')}</div>
      <div class="actions">
        <a class="btn primary" href="${esc(s.tailnet_path)}">🚇 Open via /tailnet/</a>
      </div>
    </div>
  `).join('') || '<div class="meta">No local services registered. Run <code>pixos local list</code> or click Sync Fleet.</div>';
}

let HUB_WAYPIPE_TARGET = 'phone';
let HUB_WAYPIPE_STREAM_PATH = '/tailnet/tp/decentralized/#waypipe';
let HUB_WAYPIPE_STREAM_LOADED = false;

function setHubWaypipeTarget(target) {
  HUB_WAYPIPE_TARGET = target === 'desktop' ? 'desktop' : 'phone';
  const pBtn = document.getElementById('wp-target-phone');
  const dBtn = document.getElementById('wp-target-desktop');
  if (pBtn) pBtn.classList.toggle('active', HUB_WAYPIPE_TARGET === 'phone');
  if (dBtn) dBtn.classList.toggle('active', HUB_WAYPIPE_TARGET === 'desktop');
}

async function loadHubWaypipe() {
  const grid = document.getElementById('hub-waypipe-sessions');
  try {
    const res = await fetch('/api/hub/waypipe', { cache: 'no-store' });
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const d = await res.json();
    if (d.stream_path) {
      HUB_WAYPIPE_STREAM_PATH = d.stream_path;
      HUB_WAYPIPE_STREAM_LOADED = true;
      const wpStreamLink = document.getElementById('hub-waypipe-stream-link');
      if (wpStreamLink) wpStreamLink.href = HUB_WAYPIPE_STREAM_PATH;
    }
    const qaBox = document.getElementById('hub-waypipe-quick-apps');
    if (qaBox && Array.isArray(d.apps) && d.apps.length) {
      const defaults = ['firefox', 'alacritty', 'code', 'thunar'];
      const merged = [...new Set([...defaults, ...d.apps.map(a => String(a || '').trim()).filter(Boolean)])];
      qaBox.innerHTML = merged.map(app =>
        `<button type="button" class="btn" onclick="launchHubWaypipe('${esc(app)}')">${esc(app)}</button>`
      ).join('');
    }
    const phoneList = (Array.isArray(d.phone_sessions) ? d.phone_sessions : []).map(s => ({ ...s, _target: 'phone' }));
    const deskList = (Array.isArray(d.desktop_sessions) ? d.desktop_sessions : []).map(s => ({ ...s, _target: 'desktop' }));
    const all = [...phoneList, ...deskList];
    if (!grid) return;
    if (!all.length) {
      grid.innerHTML = '<div class="meta">No active Waypipe sessions.</div>';
      return;
    }
    grid.innerHTML = all.map(s => {
      const sid = s.session_id || s.id || s.name || '';
      const cmd = s.command || s.app || s.application || s.cmd || sid || 'app';
      const host = s.host || s.target_host || s.node || 'local';
      const tgt = s._target || 'phone';
      const isPhone = tgt === 'phone';
      const status = s.status || 'running';
      const openUrl = isPhone
        ? (s.stream_url || s.stream_path || (s.token ? `/tailnet/tp/decentralized/vnc?token=${encodeURIComponent(s.token)}` : HUB_WAYPIPE_STREAM_PATH))
        : (s.stream_url || s.stream_path || '/tailnet/tp/7683/');
      return `
        <div class="card online">
          <div class="card-head">
            <span>${isPhone ? '📱' : '🖥'} ${esc(cmd)}</span>
            <span class="badge on">${isPhone ? 'Phone :7690' : 'Desktop :7683'}</span>
          </div>
          <div class="meta">host: ${esc(host)} · id: ${esc(sid || 'n/a')} · ${esc(status)}</div>
          <div class="actions">
            <a class="btn green" href="${esc(openUrl)}">${isPhone ? '📺 Open Stream' : '🖥 Open Dashboard'}</a>
            ${sid ? `<button class="btn" onclick="stopHubWaypipeSession('${esc(sid)}','${esc(tgt)}',this)">⏹ Stop</button>` : ''}
          </div>
        </div>
      `;
    }).join('');
  } catch (err) {
    if (grid) grid.innerHTML = '<div class="meta">Waypipe status unavailable.</div>';
  }
}

async function launchHubWaypipe(quickCmd) {
  const inp = document.getElementById('hub-waypipe-cmd');
  const hostSel = document.getElementById('hub-waypipe-host');
  const btn = document.getElementById('hub-waypipe-launch-btn');
  const cmd = String(quickCmd || (inp ? inp.value : '') || '').trim();
  if (!cmd) {
    showHubToast('Enter an app command to launch', true);
    return;
  }
  const host = hostSel ? (hostSel.value || 'local') : 'local';
  const orig = btn ? btn.textContent : '🚀 Launch';
  if (btn) { btn.disabled = true; btn.textContent = '⏳ Launching...'; }
  try {
    const res = await fetch('/api/hub/waypipe/launch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ command: cmd, host, target: HUB_WAYPIPE_TARGET })
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) {
      throw new Error(d.error || 'Launch failed');
    }
    if (!quickCmd && inp) inp.value = '';
    const extra = d.thawed ? ' · Desktop auto-thawed' : '';
    showHubToast(`Launched ${cmd} (${HUB_WAYPIPE_TARGET})${extra}`);
    await loadHubWaypipe();
  } catch (err) {
    showHubToast(String(err.message || err || 'Launch failed'), true);
  } finally {
    if (btn) { btn.textContent = orig; btn.disabled = false; }
  }
}

async function stopHubWaypipeSession(sessionId, target, btn) {
  if (!sessionId) return;
  if (btn) btn.disabled = true;
  try {
    const res = await fetch('/api/hub/waypipe/stop', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, target: target || 'phone' })
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) {
      throw new Error(d.error || 'Stop failed');
    }
    showHubToast(`Stopped ${sessionId}`);
    await loadHubWaypipe();
  } catch (err) {
    showHubToast(String(err.message || err || 'Stop failed'), true);
    if (btn) btn.disabled = false;
  }
}

async function loadHubState(refresh = false) {
  try {
    const res = await fetch('/api/hub/state' + (refresh ? '?refresh=1' : ''), { cache: 'no-store' });
    if (!res.ok) return;
    const d = await res.json();
    const map = {};
    (d.nodes || []).forEach(n => {
      if (n && n.hostname) map[String(n.hostname).toLowerCase()] = n;
    });
    HUB_TELEMETRY = map;
    HUB_HEADS = Array.isArray(d.heads) ? d.heads : [];
    renderHubHeads();
    renderHubState();
  } catch (_) {}
}

function renderHubHeads() {
  const grid = document.getElementById('hub-heads-grid');
  if (!grid) return;
  if (!HUB_HEADS.length) {
    grid.innerHTML = '<div class="meta">No active heads, VNC, or Waypipe slots detected across fleet.</div>';
    return;
  }
  grid.innerHTML = HUB_HEADS.map(h => {
    const claimed = Boolean(h.claimed_by);
    const parked = Boolean(h.parked);
    const nodeName = h.node || 'local';
    const nextAction = parked ? 'keep-alive' : 'park';
    const parkLabel = parked ? '🔥 Keep Alive' : '📌 Park';
    const peekClass = claimed || h.view_mode_default === 'peek' ? 'btn primary' : 'btn';
    const ctrlClass = claimed || h.view_mode_default === 'peek' ? 'btn' : 'btn primary';
    return `
      <div class="card online">
        <div class="card-head">
          <span>${esc(h.label || h.head_id)} <span style="color:#94a3b8;font-size:11px;">@${esc(nodeName)}</span></span>
          <span class="badge on">${esc(h.kind || 'head')}</span>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:4px;">
          ${claimed ? `<span class="badge claim">🤖 ${esc(h.claimed_by)}</span>` : '<span class="badge off">unclaimed</span>'}
          ${parked ? '<span class="badge parked">📌 parked</span>' : ''}
        </div>
        <div class="meta">node: ${esc(nodeName)} · tier: ${esc(h.tier || 'active')} · id: ${esc(h.head_id)}</div>
        <div class="actions">
          <a class="${peekClass}" href="${esc(h.peek_url || '#')}">👁 Peek (View-Only)</a>
          <a class="${ctrlClass}" href="${esc(h.control_url || '#')}">🎮 Take Control</a>
          <button type="button" class="btn" onclick="headActionHub('${esc(nodeName)}','${esc(h.head_id)}','${nextAction}',this)">${parkLabel}</button>
        </div>
      </div>
    `;
  }).join('');
}

async function headActionHub(node, headId, action, btn) {
  if (btn) btn.disabled = true;
  try {
    const res = await fetch('/api/state/head-action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ node, head_id: headId, action })
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || 'Head action failed');
    showHubToast(`${action} applied to ${headId}`);
    await loadHubState(true);
  } catch (err) {
    showHubToast(String(err.message || err || 'Head action failed'), true);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function freezeIdleAgentsHub(btn) {
  const orig = btn ? btn.textContent : '❄️ Freeze Idle Agents';
  if (btn) { btn.disabled = true; btn.textContent = '⏳ Freezing...'; }
  try {
    const localNode = (HUB_STATE && HUB_STATE.local_hostname) ? HUB_STATE.local_hostname : 'local';
    const res = await fetch('/api/state/head-action', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ node: localNode, action: 'freeze-idle' })
    });
    const d = await res.json();
    if (!res.ok || d.ok === false) throw new Error(d.error || 'Freeze failed');
    showHubToast('Idle agents frozen (claimed heads preserved)');
    await loadHubState(true);
  } catch (err) {
    showHubToast(String(err.message || err || 'Freeze failed'), true);
  } finally {
    if (btn) { btn.textContent = orig; btn.disabled = false; }
  }
}

loadHubOverview(false);
loadHubState(false);
loadHubRuntimes();
loadHubWaypipe();

let QR_MODAL_DEVICE = '';
let QR_MODAL_PORTAL = 'hub';
let QR_MODAL_URL = '';
let HUB_TOAST_TIMER = null;

function showHubToast(msg, isErr = false) {
  const el = document.getElementById('hub-toast');
  if (!el) return;
  el.textContent = msg;
  el.className = 'toast show' + (isErr ? ' err' : '');
  if (HUB_TOAST_TIMER) clearTimeout(HUB_TOAST_TIMER);
  HUB_TOAST_TIMER = setTimeout(() => { el.className = 'toast'; }, 2600);
}

async function openDeviceQrModal(device, portal = 'hub') {
  QR_MODAL_DEVICE = device;
  QR_MODAL_PORTAL = portal;
  const backdrop = document.getElementById('hub-qr-modal');
  const title = document.getElementById('qr-modal-title');
  const svgBox = document.getElementById('qr-svg-box');
  const urlBox = document.getElementById('qr-url-box');
  if (!backdrop) return;
  backdrop.classList.add('open');
  if (title) title.textContent = '📱 ' + device + ' — Mobile QR';
  document.querySelectorAll('#qr-portal-tabs .btn').forEach(b => {
    b.classList.toggle('active', b.dataset.portal === portal);
  });
  if (svgBox) svgBox.innerHTML = '<div class="meta" style="color:#475569;">Generating QR...</div>';
  if (urlBox) urlBox.textContent = 'Resolving URL...';
  try {
    const res = await fetch('/api/hub/device-qr?device=' + encodeURIComponent(device) + '&portal=' + encodeURIComponent(portal), { cache: 'no-store' });
    const d = await res.json();
    if (!res.ok || !d.ok) throw new Error(d.error || 'Failed to load QR');
    QR_MODAL_URL = d.preferred_url || '';
    if (urlBox) urlBox.textContent = QR_MODAL_URL || 'N/A';
    if (svgBox) svgBox.innerHTML = d.svg || '<div class="meta" style="color:#475569;">QR SVG unavailable (qrencode missing)</div>';
  } catch (err) {
    if (svgBox) svgBox.innerHTML = '<div class="meta" style="color:#dc2626;">Failed to generate QR</div>';
    if (urlBox) urlBox.textContent = String(err.message || err);
    showHubToast('Failed to load device QR', true);
  }
}

function closeDeviceQrModal(e) {
  if (e && e.target && e.target.id !== 'hub-qr-modal') return;
  const backdrop = document.getElementById('hub-qr-modal');
  if (backdrop) backdrop.classList.remove('open');
}

async function copyDeviceQrUrl() {
  if (!QR_MODAL_URL) return;
  try {
    await navigator.clipboard.writeText(QR_MODAL_URL);
    showHubToast('QR URL copied to clipboard');
  } catch (_) {
    prompt('Copy device QR URL:', QR_MODAL_URL);
  }
}
</script>
<div id="hub-qr-modal" class="qr-modal-backdrop" onclick="closeDeviceQrModal(event)">
  <div class="qr-modal" onclick="event.stopPropagation()">
    <div class="qr-modal-head">
      <h3 id="qr-modal-title">📱 Device QR</h3>
      <button class="btn" onclick="closeDeviceQrModal()" style="padding:4px 10px;">✕</button>
    </div>
    <div id="qr-portal-tabs" class="qr-tabs">
      <button class="btn active" data-portal="hub" onclick="openDeviceQrModal(QR_MODAL_DEVICE,'hub')">🌐 Hub</button>
      <button class="btn" data-portal="pwa" onclick="openDeviceQrModal(QR_MODAL_DEVICE,'pwa')">💻 Direct PWA</button>
      <button class="btn" data-portal="node" onclick="openDeviceQrModal(QR_MODAL_DEVICE,'node')">🔌 Node TTY</button>
      <button class="btn" data-portal="lock-qr" onclick="openDeviceQrModal(QR_MODAL_DEVICE,'lock-qr')">🔒 Lock QR</button>
      <button class="btn" data-portal="waypipe" onclick="openDeviceQrModal(QR_MODAL_DEVICE,'waypipe')">📺 Waypipe</button>
    </div>
    <div id="qr-svg-box" class="qr-svg-box"></div>
    <div id="qr-url-box" class="qr-url-box"></div>
    <div style="display:flex;gap:8px;justify-content:flex-end;">
      <button class="btn primary" onclick="copyDeviceQrUrl()">📋 Copy URL</button>
    </div>
  </div>
</div>
<div id="hub-toast" class="toast" role="status" aria-live="polite"></div>
</body>
</html>"""

def handle_api_action_multi(targets, action, cmd_text=None):
    results = []
    if not isinstance(targets, list):
        return {"status": "error", "error": "targets must be a list"}
    
    for t in targets:
        sock = t.get("socket", "default")
        sess = t.get("session")
        if not sess: continue
        
        try:
            if action == "cmd" and cmd_text:
                res = subprocess.run(["tmux", "-L", sock, "send-keys", "-t", sess, cmd_text, "C-m"], capture_output=True, text=True, timeout=3)
                time.sleep(0.25)
                cap = subprocess.run(["tmux", "-L", sock, "capture-pane", "-pt", sess, "-S", "-15"], capture_output=True, text=True, timeout=2)
                output_lines = [l for l in cap.stdout.splitlines() if l.strip()]
                output_text = "\n".join(output_lines[-10:]) if output_lines else "Command executed."
                results.append({"session": sess, "socket": sock, "success": res.returncode == 0, "output": output_text})
            elif action == "attach":
                res = subprocess.run(["tmux", "-L", sock, "switch-client", "-t", sess], capture_output=True, text=True, timeout=3)
                results.append({"session": sess, "socket": sock, "success": res.returncode == 0, "output": f"Switched client target to session '{sess}'"})
            elif action == "sync":
                res = subprocess.run(["tmux", "-L", sock, "set-window-option", "-t", sess, "synchronize-panes"], capture_output=True, text=True, timeout=3)
                results.append({"session": sess, "socket": sock, "success": res.returncode == 0, "output": f"Toggled pane synchronization on session '{sess}'"})
            elif action == "kill":
                res = subprocess.run(["tmux", "-L", sock, "kill-session", "-t", sess], capture_output=True, text=True, timeout=3)
                results.append({"session": sess, "socket": sock, "success": res.returncode == 0, "output": f"Killed session '{sess}'"})
        except Exception as e:
            results.append({"session": sess, "socket": sock, "success": False, "error": str(e), "output": f"Error: {e}"})

    return {"status": "ok", "results": results}

def get_system_node_theme(node_name=None, node_ip=None):
    res = {'bg': '#000000', 'fg': '#f8fafc', 'accent': '#38bdf8', 'source': 'default', 'node': node_name or 'local'}
    primary_ip = get_primary_host_ip()
    local_ips = ("127.0.0.1", "0.0.0.0", "localhost", primary_ip)
    
    if not node_ip or node_ip in local_ips or node_name in ("tp", "local"):
        wal_path = os.path.expanduser('~/.cache/wal/colors.json')
        if os.path.exists(wal_path):
            try:
                with open(wal_path, 'r') as f:
                    wdata = json.load(f)
                    res['bg'] = wdata.get('special', {}).get('background', res['bg'])
                    res['fg'] = wdata.get('special', {}).get('foreground', res['fg'])
                    res['accent'] = wdata.get('colors', {}).get('color4', res['accent'])
                    res['source'] = 'pywal'
                    return res
            except Exception: pass

        alacritty_path = os.path.expanduser('~/.config/alacritty/alacritty.toml')
        if os.path.exists(alacritty_path):
            try:
                with open(alacritty_path, 'r') as f:
                    content = f.read()
                    m_bg = re.search(r'background\s*=\s*[\"\'](#[\da-fa-f]{6})[\"\']', content, re.IGNORECASE)
                    m_fg = re.search(r'foreground\s*=\s*[\"\'](#[\da-fa-f]{6})[\"\']', content, re.IGNORECASE)
                    if m_bg: res['bg'] = m_bg.group(1)
                    if m_fg: res['fg'] = m_fg.group(1)
                    res['source'] = 'alacritty'
                    return res
            except Exception: pass
    else:
        try:
            ssh_cmd = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=2", f"super@{node_ip}",
                       "cat ~/.cache/wal/colors.json 2>/dev/null || cat ~/.config/alacritty/alacritty.toml 2>/dev/null || echo 'DEFAULT'"]
            out = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=3).stdout.strip()
            if out.startswith("{"):
                wdata = json.loads(out)
                res['bg'] = wdata.get('special', {}).get('background', res['bg'])
                res['fg'] = wdata.get('special', {}).get('foreground', res['fg'])
                res['accent'] = wdata.get('colors', {}).get('color4', res['accent'])
                res['source'] = 'remote-pywal'
            elif "background" in out:
                m_bg = re.search(r'background\s*=\s*[\"\'](#[\da-fa-f]{6})[\"\']', out, re.IGNORECASE)
                m_fg = re.search(r'foreground\s*=\s*[\"\'](#[\da-fa-f]{6})[\"\']', out, re.IGNORECASE)
                if m_bg: res['bg'] = m_bg.group(1)
                if m_fg: res['fg'] = m_fg.group(1)
                res['source'] = 'remote-alacritty'
        except Exception: pass

    return res

def handle_api_idle_status():
    res = subprocess.run("/home/super/.local/bin/server-idle status", shell=True, capture_output=True, text=True)
    try:
        return json.loads(res.stdout)
    except Exception:
        return {"active": False, "profile": None, "timestamp": 0}

def get_agent_inbox_status():
    status = "idle"
    detail = "Agent resting, waiting for prompt"
    latest_tool_action = ""
    latest_step_status = ""
    last_log_time = 0

    brain_dir = "/tmp/agy-env-home-olafl8n1/.gemini/antigravity-cli/brain"
    if os.path.exists(brain_dir):
        try:
            for root, dirs, files in os.walk(brain_dir):
                if "transcript.jsonl" in files:
                    filepath = os.path.join(root, "transcript.jsonl")
                    mtime = os.path.getmtime(filepath)
                    if mtime > last_log_time:
                        last_log_time = mtime
                        try:
                            with open(filepath, "r", encoding="utf-8", errors="ignore") as f:
                                lines = f.readlines()
                                for line in reversed(lines[-15:]):
                                    try:
                                        data = json.loads(line.strip())
                                        st = data.get("status", "")
                                        t_calls = data.get("tool_calls", [])
                                        if t_calls and len(t_calls) > 0 and not latest_tool_action:
                                            latest_tool_action = t_calls[0].get("toolAction", "") or t_calls[0].get("toolSummary", "")
                                        if st and not latest_step_status:
                                            latest_step_status = st
                                    except Exception:
                                        pass
                        except Exception:
                            pass
        except Exception:
            pass

    now = time.time()
    time_since_log = now - last_log_time if last_log_time > 0 else 9999

    agent_proc_running = False
    try:
        res = subprocess.run(["ps", "aux"], capture_output=True, text=True, timeout=2)
        if res.returncode == 0:
            lines = res.stdout
            if "antigravity" in lines or "agy" in lines:
                agent_proc_running = True
    except Exception:
        pass

    if latest_step_status == "ERROR":
        status = "errored"
        detail = "Last turn encountered an error"
    elif agent_proc_running and time_since_log < 12:
        status = "working"
        detail = f"Working: {latest_tool_action or 'Executing turn'}"
    elif time_since_log < 4:
        status = "working"
        detail = f"Working: {latest_tool_action or 'Processing'}"
    else:
        status = "idle"
        detail = "Idle (Waiting for prompt)"

    return {
        "status": status,
        "detail": detail,
        "latest_action": latest_tool_action,
        "last_log_time": last_log_time,
        "time_since_log": int(time_since_log) if time_since_log < 9999 else 0
    }

# --- Transcript web surface (WO-TS-012) ---
# Read-only views over the agent transcript index sqlite
# (~/.local/share/transcript/index.sqlite, override TRANSCRIPT_DATA_DIR).
# Self-contained: no dependency on sibling-owned backend.py surface.

def _transcript_index_file():
    base = os.environ.get("TRANSCRIPT_DATA_DIR") or os.path.join(
        os.path.expanduser("~"), ".local", "share", "transcript")
    return os.path.join(base, "index.sqlite")

def _transcript_connect_ro():
    db = _transcript_index_file()
    if not os.path.isfile(db):
        return None
    try:
        cx = sqlite3.connect("file:%s?mode=ro" % db, uri=True, timeout=5)
        cx.execute("SELECT id FROM sessions LIMIT 1")
        return cx
    except Exception:
        return None

def _transcript_snippet(text, limit=200):
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    cut = flat[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "..."

def handle_api_transcript_sessions(limit=50, source=None):
    try:
        limit = max(1, min(int(limit or 50), 200))
    except (TypeError, ValueError):
        limit = 50
    cx = _transcript_connect_ro()
    if cx is None:
        return {"status": "ok", "sessions": []}
    try:
        q = ("SELECT id, source, title, msg_count, updated_at FROM sessions")
        params = []
        if source:
            q += " WHERE source=?"
            params.append(source)
        q += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = cx.execute(q, params).fetchall()
        return {"status": "ok", "sessions": [
            {"id": r[0], "source": r[1], "title": r[2] or "",
             "messages": r[3] or 0, "updated_at": r[4] or ""}
            for r in rows]}
    except Exception as e:
        return {"status": "error", "error": str(e)}
    finally:
        try:
            cx.close()
        except Exception:
            pass

def handle_api_transcript_search(query, limit=30, source=None):
    try:
        limit = max(1, min(int(limit or 30), 100))
    except (TypeError, ValueError):
        limit = 30
    query = (query or "").strip()
    if not query:
        return {"status": "ok", "results": []}
    cx = _transcript_connect_ro()
    if cx is None:
        return {"status": "ok", "results": []}
    try:
        tokens = [t for t in query.split() if t]
        if not tokens:
            return {"status": "ok", "results": []}
        q = ("SELECT s.id, s.source, s.title, m.seq, m.role, m.kind,"
             " m.text, m.tool, m.ts FROM messages m"
             " JOIN sessions s ON s.id=m.session_id")
        clauses = []
        params = []
        for tok in tokens:
            like = "%" + tok.replace("\\", "\\\\").replace(
                "%", "\\%").replace("_", "\\_") + "%"
            clauses.append("(m.text LIKE ? ESCAPE '\\'"
                           " OR m.tool LIKE ? ESCAPE '\\')")
            params += [like, like]
        q += " WHERE " + " AND ".join(clauses)
        if source:
            q += " AND s.source=?"
            params.append(source)
        q += " ORDER BY m.ts DESC LIMIT ?"
        params.append(limit * 5)
        rows = cx.execute(q, params).fetchall()
        seen = set()
        out = []
        for sid, src, title, seq, role, kind, text, tool, _ts in rows:
            if (sid, seq) in seen:
                continue
            seen.add((sid, seq))
            out.append({"id": sid, "source": src, "title": title or "",
                        "seq": seq, "role": role, "kind": kind,
                        "tool": tool or "",
                        "snippet": _transcript_snippet(text)})
            if len(out) >= limit:
                break
        return {"status": "ok", "results": out}
    except Exception as e:
        return {"status": "error", "error": str(e)}
    finally:
        try:
            cx.close()
        except Exception:
            pass

def handle_api_transcript_session(session_id, include_thinking=False,
                                  limit=200):
    try:
        limit = max(1, min(int(limit or 200), 1000))
    except (TypeError, ValueError):
        limit = 200
    sid = (session_id or "").strip()
    if not sid:
        return {"status": "error", "error": "Missing 'id' parameter."}
    cx = _transcript_connect_ro()
    if cx is None:
        return {"status": "error", "error": "Transcript index unavailable"}
    try:
        cols = ("id, source, orig_path, cwd, started_at, updated_at,"
                " title, msg_count")
        row = cx.execute(
            "SELECT %s FROM sessions WHERE id=?" % cols, (sid,)).fetchone()
        if not row:
            rows = cx.execute(
                "SELECT %s FROM sessions WHERE id LIKE ? LIMIT 5" % cols,
                (sid + "%",)).fetchall()
            if len(rows) == 1:
                row = rows[0]
            elif len(rows) > 1:
                return {"status": "error",
                        "error": "Ambiguous id prefix (%d matches)."
                        % len(rows)}
        if not row:
            return {"status": "error", "error": "Unknown session %r." % sid}
        keys = ("id", "source", "orig_path", "cwd", "started_at",
                "updated_at", "title", "msg_count")
        sess = dict(zip(keys, row))
        q = ("SELECT seq, role, kind, text, tool, ts FROM messages"
             " WHERE session_id=?")
        if not include_thinking:
            q += " AND kind != 'thinking'"
        q += " ORDER BY seq LIMIT ?"
        mkeys = ("seq", "role", "kind", "text", "tool", "ts")
        msgs = [dict(zip(mkeys, r))
                for r in cx.execute(q, (sess["id"], limit)).fetchall()]
        return {"status": "ok", "session": sess, "messages": msgs}
    except Exception as e:
        return {"status": "error", "error": str(e)}
    finally:
        try:
            cx.close()
        except Exception:
            pass

def handle_api_idle_status():
    ensure_dbus_env()
    try:
        import dbus
        bus = dbus.SessionBus()
        obj = bus.get_object("org.freedesktop.ServerIdle", "/org/freedesktop/ServerIdle")
        iface = dbus.Interface(obj, "org.freedesktop.ServerIdle.Controller")
        res_str = iface.GetStatus()
        return json.loads(res_str)
    except Exception:
        res = subprocess.run("/home/super/.local/bin/server-idle status", shell=True, capture_output=True, text=True, env=ensure_dbus_env())
        try:
            return json.loads(res.stdout)
        except Exception:
            return {"active": False, "profile": None, "timestamp": 0}

def handle_api_idle_action(action, profile=None):
    valid_actions = ["enable", "wake", "disable", "boot-services", "lock", "dpms", "set-profile"]
    if action not in valid_actions:
        return {"error": f"Invalid action '{action}'"}

    ensure_dbus_env()
    try:
        import dbus
        bus = dbus.SessionBus()
        obj = bus.get_object("org.freedesktop.ServerIdle", "/org/freedesktop/ServerIdle")
        iface = dbus.Interface(obj, "org.freedesktop.ServerIdle.Controller")
        if action == "enable":
            res_str = iface.Enable(profile or "audio-safe")
            return json.loads(res_str)
        elif action in ["wake", "disable"]:
            res_str = iface.Wake()
            return json.loads(res_str)
    except Exception:
        pass

    cmd = f"/home/super/.local/bin/server-idle {action}"
    if action == "enable" and profile:
        cmd += f" --profile {profile}"
    elif action == "set-profile" and profile:
        cmd += f" {profile}"
    elif action == "dpms" and profile:
        cmd += f" {profile}"

    res = subprocess.run(cmd, shell=True, capture_output=True, text=True, env=ensure_dbus_env())
    return {"status": "ok", "returncode": res.returncode, "stdout": res.stdout.strip(), "stderr": res.stderr.strip()}

def get_cpu_usage():
    try:
        with open('/proc/stat', 'r') as f:
            lines = f.readlines()
        for line in lines:
            if line.startswith('cpu '):
                fields = [float(x) for x in line.split()[1:]]
                idle = fields[3] + fields[4]
                total = sum(fields)
                return {"idle": idle, "total": total}
    except Exception:
        pass
    return {"idle": 0, "total": 100}

_prev_cpu = get_cpu_usage()

def handle_api_sysinfo():
    global _prev_cpu
    curr = get_cpu_usage()
    diff_total = curr["total"] - _prev_cpu["total"]
    diff_idle = curr["idle"] - _prev_cpu["idle"]
    _prev_cpu = curr

    cpu_pct = 0.0
    if diff_total > 0:
        cpu_pct = round(100.0 * (1.0 - (diff_idle / diff_total)), 1)

    mem_used_pct = 0.0
    mem_total_gb = 0.0
    try:
        with open('/proc/meminfo', 'r') as f:
            mem = {}
            for line in f:
                parts = line.split(':')
                if len(parts) == 2:
                    k = parts[0].strip()
                    v = parts[1].strip().split()[0]
                    if v.isdigit():
                        mem[k] = int(v)
            total = mem.get("MemTotal", 1)
            avail = mem.get("MemAvailable", mem.get("MemFree", 0))
            mem_used_pct = round(100.0 * (total - avail) / total, 1)
            mem_total_gb = round(total / 1048576.0, 1)
    except Exception:
        pass

    temp_c = 0.0
    try:
        for tpath in ["/sys/class/thermal/thermal_zone0/temp", "/sys/class/hwmon/hwmon0/temp1_input"]:
            if os.path.exists(tpath):
                with open(tpath, 'r') as f:
                    temp_c = round(int(f.read().strip()) / 1000.0, 1)
                break
    except Exception:
        pass

    brightness_pct = 100
    try:
        res = subprocess.run("brightnessctl g", shell=True, capture_output=True, text=True)
        res_m = subprocess.run("brightnessctl m", shell=True, capture_output=True, text=True)
        if res.returncode == 0 and res_m.returncode == 0:
            cur_b = float(res.stdout.strip())
            max_b = float(res_m.stdout.strip())
            if max_b > 0:
                brightness_pct = round(100.0 * cur_b / max_b)
    except Exception:
        pass

    fan_rpm = 0
    try:
        if os.path.exists('/proc/acpi/ibm/fan'):
            with open('/proc/acpi/ibm/fan', 'r') as f:
                for line in f:
                    if line.startswith('speed:'):
                        fan_rpm = int(line.split()[1])
                        break
    except Exception:
        pass

    cpu_mhz = 0
    try:
        freqs = []
        for line in open('/proc/cpuinfo'):
            if line.startswith('cpu MHz'):
                freqs.append(float(line.split(':')[1].strip()))
        if freqs:
            cpu_mhz = int(sum(freqs) / len(freqs))
    except Exception:
        pass

    power_w = 0.0
    battery_pct = 0
    battery_status = "Unknown"
    battery_energy_now_wh = 0.0
    battery_energy_full_wh = 0.0
    battery_energy_full_design_wh = 0.0
    battery_cycle_count = 0
    
    try:
        if os.path.exists('/sys/class/power_supply/BAT0/status'):
            with open('/sys/class/power_supply/BAT0/status', 'r') as f:
                battery_status = f.read().strip()
            
            if os.path.exists('/sys/class/power_supply/BAT0/power_now'):
                with open('/sys/class/power_supply/BAT0/power_now', 'r') as f:
                    power_w = round(int(f.read().strip()) / 1000000.0, 1)
            
            if os.path.exists('/sys/class/power_supply/BAT0/capacity'):
                with open('/sys/class/power_supply/BAT0/capacity', 'r') as f:
                    battery_pct = int(f.read().strip())
                    
            if os.path.exists('/sys/class/power_supply/BAT0/energy_now'):
                with open('/sys/class/power_supply/BAT0/energy_now', 'r') as f:
                    battery_energy_now_wh = round(int(f.read().strip()) / 1000000.0, 1)

            if os.path.exists('/sys/class/power_supply/BAT0/energy_full'):
                with open('/sys/class/power_supply/BAT0/energy_full', 'r') as f:
                    battery_energy_full_wh = round(int(f.read().strip()) / 1000000.0, 1)

            if os.path.exists('/sys/class/power_supply/BAT0/energy_full_design'):
                with open('/sys/class/power_supply/BAT0/energy_full_design', 'r') as f:
                    battery_energy_full_design_wh = round(int(f.read().strip()) / 1000000.0, 1)

            if os.path.exists('/sys/class/power_supply/BAT0/cycle_count'):
                with open('/sys/class/power_supply/BAT0/cycle_count', 'r') as f:
                    battery_cycle_count = int(f.read().strip())

    except Exception:
        pass

    return {
        "cpu_pct": cpu_pct,
        "mem_pct": mem_used_pct,
        "mem_total_gb": mem_total_gb,
        "temp_c": temp_c,
        "brightness_pct": brightness_pct,
        "fan_rpm": fan_rpm,
        "cpu_mhz": cpu_mhz,
        "power_w": power_w,
        "battery_pct": battery_pct,
        "battery_status": battery_status,
        "battery_health_pct": round((battery_energy_full_wh / battery_energy_full_design_wh * 100), 1) if battery_energy_full_design_wh else 0.0,
        "battery_energy_now_wh": battery_energy_now_wh,
        "battery_energy_full_wh": battery_energy_full_wh,
        "battery_energy_full_design_wh": battery_energy_full_design_wh,
        "battery_cycle_count": battery_cycle_count
    }

def handle_api_hardware_fan(level):
    try:
        res = subprocess.run(f"sudo /home/super/.local/bin/battery-tui-helper set-fan {level}", shell=True, capture_output=True, text=True)
        if res.returncode == 0:
            return {"status": "ok", "level": level}
        return {"status": "error", "error": res.stderr}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_hardware_cpu(governor):
    try:
        res = subprocess.run(f"sudo /home/super/.local/bin/battery-tui-helper set-governor {governor}", shell=True, capture_output=True, text=True)
        if res.returncode == 0:
            return {"status": "ok", "governor": governor}
        return {"status": "error", "error": res.stderr}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_brightness(pct):
    pct = max(1, min(100, int(pct)))
    subprocess.run(f"brightnessctl set {pct}%", shell=True)
    return {"status": "ok", "brightness_pct": pct}

def handle_api_bus_status():
    info = syscontrol_backend.get_system_info() if syscontrol_backend else {}
    sessions = syscontrol_backend.list_waypipe_sessions() if syscontrol_backend else []
    active_prof = None
    if ProfileManager:
        try:
            pm = ProfileManager()
            active_prof = pm.get_active_profile().to_dict()
        except Exception:
            pass
    wo_count = 0
    if list_work_orders:
        try:
            wo_count = len(list_work_orders())
        except Exception:
            pass
    bridge_sock = f"/run/user/{os.getuid()}/waypipe-portal-bridge.sock"
    portal_status = "online" if os.path.exists(bridge_sock) else "offline"
    return {
        "status": "online",
        "system": info,
        "portal_bridge": portal_status,
        "active_account": active_prof,
        "sessions_count": len(sessions),
        "sessions": sessions,
        "work_orders_count": wo_count,
    }

def handle_api_bus_accounts():
    if not ProfileManager:
        return {"error": "ProfileManager unavailable", "status": "error"}
    try:
        pm = ProfileManager()
        return {
            "status": "ok",
            "active": pm.get_active_profile().to_dict(),
            "profiles": [p.to_dict() for p in pm.list_profiles()]
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_accounts_switch(account):
    if not ProfileManager:
        return {"error": "ProfileManager unavailable", "status": "error"}
    try:
        pm = ProfileManager()
        pm.set_active_profile(account)
        return {"status": "ok", "success": True, "active": account}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_accounts_vault(account, vault_dir):
    if not ProfileManager:
        return {"error": "ProfileManager unavailable", "status": "error"}
    try:
        pm = ProfileManager()
        prof = pm.update_profile_vault(account, vault_dir)
        return {"status": "ok", "success": True, "profile": prof.to_dict()}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_accounts_category(account, category):
    if not ProfileManager:
        return {"error": "ProfileManager unavailable", "status": "error"}
    try:
        pm = ProfileManager()
        prof = pm.update_profile_category(account, category)
        return {"status": "ok", "success": True, "profile": prof.to_dict()}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_work_orders():
    if not list_work_orders:
        return {"error": "WorkOrder engine unavailable", "status": "error"}
    try:
        wos = list_work_orders()
        dispatched = list_dispatched_work_orders() if list_dispatched_work_orders else []
        return {"status": "ok", "work_orders": wos, "dispatched": dispatched}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_work_orders_launch(wo_id, node="local", account="", dry_run=False):
    if not get_work_order:
        return {"error": "WorkOrder engine unavailable", "status": "error"}
    wo = get_work_order(wo_id)
    if not wo:
        return {"error": f"Work order '{wo_id}' not found.", "status": "error"}

    bus_bin = os.path.expanduser("~/.local/bin/bus")
    if not os.path.exists(bus_bin):
        bus_bin = os.path.join(PIXOS_DIR, "cli", "bin", "bus")
    if not os.path.exists(bus_bin):
        bus_bin = os.path.join(PIXOS_DIR, "cli", "src", "bus", "bus.py")

    cmd = [sys.executable, bus_bin, "work-order", "run", wo_id, "--node", node]
    if account:
        cmd.extend(["--account", account])
    if dry_run:
        cmd.append("--dry-run")
    env = os.environ.copy()
    pypath = f"{PIXOS_CLI_SRC}:{os.path.join(PIXOS_DIR, 'cli')}"
    env["PYTHONPATH"] = f"{pypath}:{env.get('PYTHONPATH', '')}"
    if os.path.isdir("/home/super"):
        env["HOME"] = "/home/super"

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10, env=env)
        return {
            "status": "ok" if res.returncode == 0 else "error",
            "success": res.returncode == 0,
            "returncode": res.returncode,
            "stdout": res.stdout.strip(),
            "stderr": res.stderr.strip()
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_work_orders_dispatch(wo_id, node="local", all_nodes=False, cmd=None, account="", auto_fetch=False):
    if not dispatch_remote_work_order:
        return {"error": "WorkOrder dispatch engine unavailable", "status": "error"}
    try:
        if all_nodes:
            try:
                from remote.remote import discover_hosts
                nodes = [h["hostname"] for h in discover_hosts(refresh_cache=False) if h.get("online") and not h.get("is_self")]
            except Exception:
                nodes = ["bl", "zb", "inspiron"]
            res = dispatch_fanout_work_orders(wo_id, nodes, cmd=cmd, account=account, auto_fetch=auto_fetch)
            return {"status": "ok" if res.get("ok") else "error", "data": res}
        else:
            nodes = [n.strip() for n in node.split(",") if n.strip()]
            if len(nodes) > 1:
                res = dispatch_fanout_work_orders(wo_id, nodes, cmd=cmd, account=account, auto_fetch=auto_fetch)
            else:
                target = nodes[0] if nodes else "local"
                res = dispatch_remote_work_order(wo_id, target, cmd=cmd, account=account, auto_fetch=auto_fetch)
            return {"status": "ok" if res.get("ok") else "error", "data": res}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_work_orders_status(wo_id, node=None):
    if not poll_remote_work_order_status:
        return {"error": "WorkOrder engine unavailable", "status": "error"}
    try:
        wo = get_work_order(wo_id) if get_work_order else None
        remote_res = poll_remote_work_order_status(wo_id, node=node)
        return {"status": "ok", "id": wo_id, "work_order": wo, "remote": remote_res}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_work_orders_logs(wo_id, node=None, tail_lines=50):
    if not tail_remote_work_order_logs:
        return {"error": "WorkOrder engine unavailable", "status": "error"}
    try:
        rc, out = tail_remote_work_order_logs(wo_id, node=node, follow=False, tail_lines=tail_lines)
        return {"status": "ok" if rc == 0 else "error", "exit_code": rc, "logs": out}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_work_orders_fetch(wo_id, node=None, dest=None):
    if not fetch_remote_work_order_artifacts:
        return {"error": "WorkOrder engine unavailable", "status": "error"}
    try:
        from pathlib import Path
        dest_p = Path(dest) if dest else None
        res = fetch_remote_work_order_artifacts(wo_id, node=node, dest_dir=dest_p)
        return {"status": "ok" if res.get("ok") else "error", "data": res}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_work_orders_cancel(wo_id, node=None):
    if not cancel_remote_work_order:
        return {"error": "WorkOrder engine unavailable", "status": "error"}
    try:
        res = cancel_remote_work_order(wo_id, node=node)
        return {"status": "ok" if res.get("ok") else "error", "data": res}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_portal():
    sock = f"/run/user/{os.getuid()}/waypipe-portal-bridge.sock"
    drops_dir = os.path.expanduser("~/Downloads/WaypipeDrops")
    drop_files = os.listdir(drops_dir) if os.path.isdir(drops_dir) else []
    active = False
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", "waypipe-portal-bridge.service"],
            capture_output=True, text=True, timeout=1.5
        )
        active = (res.stdout.strip() == "active")
    except Exception:
        pass
    return {
        "status": "ok",
        "socket": sock,
        "socket_exists": os.path.exists(sock),
        "service_active": active,
        "drops_directory": drops_dir,
        "staged_files_count": len(drop_files),
        "staged_files": sorted(drop_files)
    }

def handle_api_bus_portal_restart():
    try:
        res = subprocess.run(
            ["systemctl", "--user", "restart", "waypipe-portal-bridge.service"],
            capture_output=True, text=True, timeout=5
        )
        return {
            "status": "ok" if res.returncode == 0 else "error",
            "success": res.returncode == 0,
            "output": res.stdout.strip() or res.stderr.strip()
        }
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_bus_swarms():
    """List all registered DAG swarms with node hops, wave progress, and active worker statuses."""
    try:
        from agent import swarm
        swarms_list = swarm.list_swarms()
        res = []
        for s in swarms_list:
            total_nodes = len(s.nodes)
            completed_nodes = sum(1 for n in s.nodes.values() if n.status == "completed")
            running_nodes = sum(1 for n in s.nodes.values() if n.status == "running")
            stalled_nodes = sum(1 for n in s.nodes.values() if n.status == "stalled")
            pct = int((completed_nodes / total_nodes * 100)) if total_nodes > 0 else 0

            nodes_data = []
            distinct_nodes = set()
            for nid, n in s.nodes.items():
                nd = n.to_dict()
                node_host = nd.get("node", "local")
                distinct_nodes.add(node_host)
                nodes_data.append(nd)

            res.append({
                "id": s.id,
                "title": s.title,
                "status": s.status,
                "target_repo": s.target_repo,
                "target_branch": s.target_branch,
                "integration_branch": s.integration_branch,
                "max_parallel": s.max_parallel,
                "created_at": s.created_at,
                "updated_at": s.updated_at,
                "progress": {
                    "total": total_nodes,
                    "completed": completed_nodes,
                    "running": running_nodes,
                    "stalled": stalled_nodes,
                    "percentage": pct,
                },
                "nodes": nodes_data,
                "cross_node_hosts": sorted(list(distinct_nodes)),
            })
        return {"status": "ok", "swarms": res, "count": len(res)}
    except Exception as e:
        return {"status": "error", "error": str(e), "swarms": []}


def handle_api_bus_swarm_action(swarm_id: str, action: str, **kwargs):
    """Execute collective control action (pause, resume, reap, merge, monitor, steer) on a DAG swarm."""
    try:
        from agent import swarm
        sw = swarm.load_swarm(swarm_id)
        if not sw:
            return {"status": "error", "error": f"Swarm '{swarm_id}' not found"}

        if action == "pause":
            ok = swarm.pause_swarm(sw)
            return {"status": "ok", "success": ok, "swarm_id": swarm_id, "action": "pause", "swarm_status": sw.status}

        elif action == "resume":
            ok = swarm.resume_swarm(sw)
            return {"status": "ok", "success": ok, "swarm_id": swarm_id, "action": "resume", "swarm_status": sw.status}

        elif action == "reap":
            force = bool(kwargs.get("force", False))
            archive = bool(kwargs.get("archive_diff", False))
            res = swarm.reap_swarm(sw, force=force, archive_diff=archive)
            return {"status": "ok" if res.get("success") else "error", **res}

        elif action == "merge":
            res = swarm.merge_swarm_to_target(sw)
            return {"status": "ok" if res.get("success") else "error", **res}

        elif action == "monitor":
            res = swarm.launch_swarm_grid_monitor(sw, dry_run=bool(kwargs.get("dry_run", False)))
            return {"status": "ok" if res.get("success") else "error", **res}

        elif action == "steer":
            node_id = kwargs.get("node_id")
            if not node_id or node_id not in sw.nodes:
                return {"status": "error", "error": f"Node '{node_id}' not found in swarm"}
            target_node = sw.nodes[node_id]
            cmd = f"pix attach {target_node.session} --gui"
            return {"status": "ok", "swarm_id": swarm_id, "node_id": node_id, "command": cmd}

        else:
            return {"status": "error", "error": f"Unknown action: '{action}'"}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_worktrees():
    """List all worktrees with their git metadata and agent execution status."""
    try:
        import sys
        sys_src = "/home/super/pixos/cli/src"
        if sys_src not in sys.path:
            sys.path.insert(0, sys_src)
        import common.workspaces as ws

        all_wts = []
        seen = set()
        for repo_dir in [Path("/home/super/pixos"), Path("/home/super")]:
            if repo_dir.exists():
                try:
                    for w in ws.list_worktrees(repo_dir=repo_dir, include_diffstat=False):
                        wp = w.get("path")
                        if wp and wp not in seen:
                            seen.add(wp)
                            slug = w.get("slug") or Path(wp).name
                            ast = ws.get_worktree_agent_status(wp, slug)
                            w["agent"] = ast
                            all_wts.append(w)
                except Exception:
                    pass
        return {"status": "ok", "worktrees": all_wts, "count": len(all_wts)}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_worktree_agent_status(slug, path=None):
    """Retrieve agent status and subtasks for a worktree."""
    try:
        import sys
        sys_src = "/home/super/pixos/cli/src"
        if sys_src not in sys.path:
            sys.path.insert(0, sys_src)
        import common.workspaces as ws

        wt_path = path or f"/home/super/pixos/wt/{slug}"
        if not os.path.exists(wt_path):
            for repo_dir in [Path("/home/super/pixos"), Path("/home/super")]:
                try:
                    for w in ws.list_worktrees(repo_dir=repo_dir, include_diffstat=False):
                        if w.get("slug") == slug:
                            wt_path = w.get("path")
                            break
                except Exception:
                    pass

        ast = ws.get_worktree_agent_status(wt_path, slug)
        return {"status": "ok", "slug": slug, "path": wt_path, "agent": ast}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_worktree_agent_logs(slug, lines=50):
    """Stream live terminal output from agent tmux session."""
    try:
        import sys
        sys_src = "/home/super/pixos/cli/src"
        if sys_src not in sys.path:
            sys.path.insert(0, sys_src)
        import common.workspaces as ws

        logs = ws.capture_worktree_agent_logs(slug, lines=lines)
        return {"status": "ok", "slug": slug, "logs": logs}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_worktree_agent_dispatch(slug, path=None, role="coder", prompt=None, task_id=None):
    """Dispatch an autonomous agent to a worktree."""
    try:
        wt_path = path or f"/home/super/pixos/wt/{slug}"
        if not os.path.exists(wt_path):
            return {"status": "error", "error": f"Worktree path '{wt_path}' does not exist"}

        role_name = role.strip() if role else "coder"
        prompt_txt = prompt.strip() if prompt else f"Work on wt/{slug}"
        session_name = f"pixos-agent-{slug}"

        context_dir = Path(wt_path) / ".pixos"
        context_dir.mkdir(parents=True, exist_ok=True)
        context_data = {
            "task_id": task_id,
            "project": Path(wt_path).parent.name,
            "slug": slug,
            "branch": f"wt/{slug}",
            "role": role_name,
            "dispatched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        (context_dir / "context.json").write_text(json.dumps(context_data, indent=2), encoding="utf-8")

        env_args = ["-e", f"PIXOS_WORKTREE_SLUG={slug}"]
        if task_id:
            env_args.extend(["-e", f"PIXOS_TASK_ID={task_id}"])

        cmd = f"pixos hat spawn '{role_name}' --dir '{wt_path}' --name-ref '{slug}' --auto --task {shlex.quote(prompt_txt)}"
        tmux_cmd = ["tmux", "new-session", "-d", "-s", session_name, "-c", wt_path] + env_args + [cmd]
        subprocess.run(tmux_cmd, check=False)

        try:
            import common.workspaces as ws
            ws.notify_waybar_worktree()
        except Exception:
            subprocess.run(["pkill", "-RTMIN+24", "waybar"], check=False)

        return {"status": "ok", "dispatched": True, "session": session_name, "slug": slug}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_worktree_agent_action(slug, action, **kwargs):
    """Perform action on worktree agent: stop, tick, finish, block."""
    try:
        session_name = f"pixos-agent-{slug}"
        wt_path = kwargs.get("path") or f"/home/super/pixos/wt/{slug}"

        if action == "stop":
            subprocess.run(["tmux", "kill-session", "-t", session_name], check=False)
            try:
                subprocess.run(["pkill", "-RTMIN+24", "waybar"], check=False)
            except Exception:
                pass
            return {"status": "ok", "action": "stop", "session": session_name}

        elif action == "tick":
            subtask_idx = kwargs.get("subtask_idx") or kwargs.get("index") or 1
            cmd = ["pixos", "task", "tick", str(subtask_idx)]
            res = subprocess.run(cmd, cwd=wt_path, capture_output=True, text=True, timeout=5, check=False)
            return {
                "status": "ok" if res.returncode == 0 else "error",
                "output": res.stdout.strip() or res.stderr.strip()
            }

        elif action == "block":
            reason = kwargs.get("reason", "Blocked by user from mobile PWA")
            cmd = ["pixos", "task", "block", "--reason", reason]
            res = subprocess.run(cmd, cwd=wt_path, capture_output=True, text=True, timeout=5, check=False)
            return {
                "status": "ok" if res.returncode == 0 else "error",
                "output": res.stdout.strip() or res.stderr.strip()
            }

        elif action == "finish":
            summary = kwargs.get("summary", "Resolved via mobile PWA")
            cmd = ["pixos", "task", "finish", "--summary", summary]
            res = subprocess.run(cmd, cwd=wt_path, capture_output=True, text=True, timeout=10, check=False)
            return {
                "status": "ok" if res.returncode == 0 else "error",
                "output": res.stdout.strip() or res.stderr.strip()
            }

        else:
            return {"status": "error", "error": f"Unknown action '{action}'"}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_waypipe_sessions():
    if not syscontrol_backend:
        return []
    return syscontrol_backend.list_waypipe_sessions()


def handle_api_slot_tiers(limit=50):
    if not syscontrol_backend:
        return {"slots": [], "latency": {}, "recent": []}
    return syscontrol_backend.get_slot_tier_status(limit=limit)


def handle_api_tmux_health():
    """Latest tmux socket health sample per socket (telemetry DB)."""
    try:
        from telemetry.tmux_telemetry import latest_per_socket
    except ImportError:
        try:
            from tmux_telemetry import latest_per_socket
        except ImportError:
            return {"status": "unavailable", "sockets": []}
    try:
        rows = latest_per_socket()
    except Exception:
        return {"status": "unavailable", "sockets": []}
    sockets = [{
        "name": r.get("socket_name"),
        "latency_ms": round((r.get("latency_s") or 0.0) * 1000),
        "ok": bool(r.get("ok")),
        "degraded": bool(r.get("degraded")),
        "sessions": r.get("sessions") or 0,
        "panes": r.get("panes") or 0,
        "hook_children": r.get("hook_children") or 0,
        "rss_kb": r.get("server_rss_kb"),
        "wchan": r.get("server_wchan"),
        "age_s": round(max(0.0, time.time() - (r.get("ts") or 0.0))),
    } for r in rows]
    degraded = sorted(s["name"] for s in sockets if s["degraded"])
    down = sorted(s["name"] for s in sockets if not s["ok"])
    return {"status": "ok", "sockets": sockets,
            "degraded": degraded, "down": down}


def handle_api_tmux_tiers(limit=50):
    """Socket lifecycle tiers + recent tier transitions (telemetry DB)."""
    try:
        from telemetry.tmux_telemetry import socket_tier_status
    except ImportError:
        try:
            from tmux_telemetry import socket_tier_status
        except ImportError:
            return {"status": "unavailable", "sockets": [], "transitions": []}
    try:
        data = socket_tier_status(limit=limit)
    except Exception:
        return {"status": "unavailable", "sockets": [], "transitions": []}
    data["status"] = "ok"
    return data

def handle_api_waypipe_apps():
    if not syscontrol_backend:
        return {}
    return syscontrol_backend.get_all_fleet_apps()

def handle_api_waypipe_terminate(session_id):
    if not syscontrol_backend:
        return {"status": "error", "error": "Backend unavailable"}
    ok, msg = syscontrol_backend.terminate_waypipe_session(session_id)
    return {"status": "ok" if ok else "error", "success": ok, "message": msg}

def handle_api_waypipe_audio(session_id, enable_audio):
    if not syscontrol_backend:
        return {"status": "error", "error": "Backend unavailable"}
    ok, msg = syscontrol_backend.set_waypipe_session_audio(session_id, enable_audio)
    return {"status": "ok" if ok else "error", "success": ok, "message": msg}

def handle_api_waypipe_launch(host, command, video=True, audio=False, compression="auto"):
    if not host:
        host = "localhost"
    if not command:
        return {"status": "error", "error": "Command is required"}
    try:
        import dbus
        bus = dbus.SessionBus()
        obj = bus.get_object("org.syscontrol.Waypipe", "/org/syscontrol/Waypipe")
        iface = dbus.Interface(obj, "org.syscontrol.Waypipe1")
        if audio:
            code, sess_id, sock_path = iface.LaunchApplicationWithAudio(host, command, video, compression, True)
        else:
            code, sess_id, sock_path = iface.LaunchApplication(host, command, video, compression)
        return {
            "status": "ok" if code == 0 else "error",
            "success": code == 0,
            "session_id": str(sess_id),
            "socket_path": str(sock_path)
        }
    except Exception as e:
        # Fallback to local launcher script
        cmd = f"/home/super/.local/bin/waypipe-launch.sh {host} {command}"
        try:
            proc = subprocess.Popen(cmd, shell=True)
            return {"status": "ok", "host": host, "command": command, "pid": proc.pid}
        except Exception as e2:
            return {"status": "error", "error": f"D-Bus launch failed ({e}), fallback failed ({e2})"}



MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".json": "application/manifest+json; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml"
}

PWA_HEAD = r"""
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no, viewport-fit=cover">
    <link rel="manifest" href="/manifest.json">
    <meta name="theme-color" content="#000000">
    <meta name="mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-capable" content="yes">
    <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
    <meta name="apple-mobile-web-app-title" content="SysControl">
    <script>
        (function() {
            window.toggleFabDrawer = window.toggleFabDrawer || function() {
                if (document.activeElement) document.activeElement.blur();
                document.body.classList.toggle('fab-expanded');
            };
            window.sendTerminalEscapeKey = window.sendTerminalEscapeKey || function(e) {
                if (typeof window.triggerAction === 'function') return window.triggerAction('key-esc');
            };
            window.sendTerminalEscKey = window.sendTerminalEscapeKey;
            window.sendTerminalCtrlUKey = window.sendTerminalCtrlUKey || function(e) {
                if (typeof window.triggerAction === 'function') return window.triggerAction('key-ctrl-u');
            };
            window.triggerAction = window.triggerAction || function(actionName) {};
            window.testScrollFunc = window.testScrollFunc || function(mode) {};
            window.resetFabActivityTimer = window.resetFabActivityTimer || function() {};
            window.triggerMobileKeyboard = window.triggerMobileKeyboard || function(e) {
                if (typeof openMobileKeyboard === 'function') return openMobileKeyboard(e);
                const input = document.querySelector('.xterm-helper-textarea') || document.getElementById('hidden-keyboard-trigger');
                if (input) { try { input.focus(); } catch(err){} }
            };
            window.openMobileKeyboard = window.openMobileKeyboard || function(e) {
                const input = document.querySelector('.xterm-helper-textarea') || document.getElementById('hidden-keyboard-trigger');
                if (input) { try { input.focus(); } catch(err){} }
            };
            window.toggleSpeechRecognition = window.toggleSpeechRecognition || function() {};

            let _Term = window.Terminal;
            Object.defineProperty(window, 'Terminal', {
                get: function() { return _Term; },
                set: function(val) {
                    if (typeof val === 'function') {
                        try {
                            _Term = class extends val {
                                constructor(...args) {
                                    super(...args);
                                    window.term = this;
                                    window.terminal = this;
                                }
                            };
                            Object.setPrototypeOf(_Term, val);
                        } catch (e) {
                            _Term = val;
                        }
                    } else {
                        _Term = val;
                    }
                },
                configurable: true
            });
        })();
    </script>

    <style>
        /* Hard-Fit Flexbox Viewport Lock & Expanding Fill Engine */
        html, body {
            display: flex !important;
            flex-direction: column !important;
            position: fixed !important;
            top: 0 !important;
            left: 0 !important;
            right: 0 !important;
            bottom: 0 !important;
            width: 100vw !important;
            height: 100vh !important;
            height: 100dvh !important;
            margin: 0 !important;
            padding: 0 !important;
            overflow: hidden !important;
            touch-action: manipulation;
            overscroll-behavior: none !important;
            -webkit-user-select: none;
            user-select: none;
            background: #000000 !important;
        }

        /* Bottom-Right Floating Menu FAB Button (Lucide Sliders Icon) */
        #fab-btn {
            position: fixed;
            bottom: calc(38px + env(safe-area-inset-bottom, 0px));
            right: 14px;
            z-index: 9999;
            background: linear-gradient(135deg, rgba(2, 132, 199, 0.9), rgba(3, 105, 161, 0.9));
            backdrop-filter: blur(8px);
            -webkit-backdrop-filter: blur(8px);
            color: #ffffff;
            border: 1px solid rgba(56, 189, 248, 0.6);
            border-radius: 50%;
            width: 42px;
            height: 42px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 4px 14px rgba(0, 0, 0, 0.5);
            touch-action: manipulation;
            transition: bottom 0.2s ease, transform 0.15s ease;
        }

        #fab-btn svg {
            width: 20px;
            height: 20px;
            stroke: #ffffff;
        }

        #fab-btn:active {
            transform: scale(0.90);
            background: #38bdf8;
        }

        body.dock-hidden #fab-btn {
            bottom: max(12px, env(safe-area-inset-bottom, 0px)) !important;
        }

        /* Floating Kill Pane FAB Button (Positioned Directly Above Menu FAB) */
        #kill-pane-btn {
            position: fixed;
            bottom: 84px;
            right: 20px;
            z-index: 9999;
            background: linear-gradient(135deg, #991b1b, #7f1d1d);
            color: #ffffff;
            border: 1px solid #fca5a5;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(153, 27, 27, 0.4);
            touch-action: manipulation;
            transition: transform 0.15s ease;
        }

        #kill-pane-btn svg {
            width: 24px;
            height: 24px;
            stroke: #ffffff;
        }

        #kill-pane-btn:active {
            transform: scale(0.90);
            background: #dc2626;
        }

        /* Floating Split Horizontal FAB Button (Right - bottom: 148px) */
        #split-h-btn {
            position: fixed;
            bottom: 148px;
            right: 20px;
            z-index: 9999;
            background: linear-gradient(135deg, #000000, #0369a1);
            color: #ffffff;
            border: 1px solid #38bdf8;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(2, 132, 199, 0.4);
            touch-action: manipulation;
            transition: transform 0.15s ease;
        }

        #split-h-btn svg {
            width: 24px;
            height: 24px;
            stroke: #ffffff;
        }

        #split-h-btn:active {
            transform: scale(0.90);
            background: #0284c7;
        }

        /* Floating Split Vertical FAB Button (Down - bottom: 212px) */
        #split-v-btn {
            position: fixed;
            bottom: 212px;
            right: 20px;
            z-index: 9999;
            background: linear-gradient(135deg, #000000, #0369a1);
            color: #ffffff;
            border: 1px solid #38bdf8;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(2, 132, 199, 0.4);
            touch-action: manipulation;
            transition: transform 0.15s ease;
        }

        #split-v-btn svg {
            width: 24px;
            height: 24px;
            stroke: #ffffff;
        }

        #split-v-btn:active {
            transform: scale(0.90);
            background: #0284c7;
        }

        /* Floating Mic Voice Dictation FAB Button (bottom: 276px) */
        #mic-fab-btn {
            position: fixed;
            bottom: 276px;
            right: 20px;
            z-index: 9999;
            background: linear-gradient(135deg, #7c3aed, #4338ca);
            color: #ffffff;
            border: 1px solid #c084fc;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(124, 58, 237, 0.4);
            touch-action: manipulation;
            transition: transform 0.15s ease;
        }

        #mic-fab-btn svg {
            width: 24px;
            height: 24px;
            stroke: #ffffff;
        }

        #mic-fab-btn:active {
            transform: scale(0.90);
            background: #9333ea;
        }

        /* Floating ESC FAB Button (Positioned Directly Above Mic FAB - bottom: 340px) */
        #esc-fab-btn {
            position: fixed;
            bottom: 340px;
            right: 20px;
            z-index: 9999;
            background: linear-gradient(135deg, #d97706, #92400e);
            color: #ffffff;
            border: 1.5px solid #fcd34d;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(217, 119, 6, 0.45);
            touch-action: manipulation;
            transition: transform 0.15s ease;
            font-family: monospace;
            font-weight: 800;
            font-size: 14px;
            letter-spacing: -0.05em;
        }

        #esc-fab-btn:active {
            transform: scale(0.90);
            background: #f59e0b;
            color: #000000;
        }

        /* Disable xterm.js Web Link Layer & "Jump To" Link Interceptions */
        .xterm-link-layer, .xterm-hover, [class*="xterm-link"] {
            pointer-events: none !important;
            display: none !important;
        }

        /* Floating Side-by-Side Zoom Arrow Pair (Positioned Directly Above ESC - bottom: 404px) */
        #zoom-btn-pair {
            position: fixed;
            bottom: 404px;
            right: 20px;
            z-index: 9999;
            display: flex;
            gap: 6px;
        }

        .zoom-arrow-btn {
            background: linear-gradient(135deg, #1e293b, #000000);
            color: #38bdf8;
            border: 1.5px solid #38bdf8;
            border-radius: 10px;
            width: 44px;
            height: 38px;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 4px 14px rgba(0, 0, 0, 0.5);
            touch-action: manipulation;
            transition: transform 0.15s ease, background 0.15s ease;
            font-family: monospace;
            font-weight: 700;
            font-size: 13px;
        }

        .zoom-arrow-btn svg {
            width: 18px;
            height: 18px;
            stroke: #38bdf8;
        }

        .zoom-arrow-btn:active {
            transform: scale(0.90);
            background: #0284c7;
            color: #ffffff;
        }

        .zoom-arrow-btn:active svg {
            stroke: #ffffff;
        }

        #left-fab-column {
            position: fixed;
            left: 14px;
            bottom: calc(42px + env(safe-area-inset-bottom, 0px));
            z-index: 10030;
            display: flex;
            flex-direction: column-reverse;
            gap: 10px;
            align-items: center;
            transition: bottom 0.25s cubic-bezier(0.16, 1, 0.3, 1), transform 0.25s ease !important;
        }

        #keyboard-fab-btn, #tab-left-fab-btn, #enter-left-fab-btn {
            position: static !important;
            bottom: auto !important;
            left: auto !important;
            width: 48px !important;
            height: 48px !important;
        }

        #keyboard-fab-btn {
            background: linear-gradient(135deg, #0284c7, #000000);
            color: #ffffff;
            border: 1.5px solid #38bdf8;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(2, 132, 199, 0.45);
            touch-action: manipulation;
        }

        #keyboard-fab-btn svg {
            width: 22px;
            height: 22px;
            stroke: #ffffff;
        }

        #keyboard-fab-btn:active {
            transform: scale(0.90);
            background: #38bdf8;
        }

        #tab-left-fab-btn {
            background: linear-gradient(135deg, #06b6d4 0%, #0891b2 100%);
            color: #ffffff;
            border: 1.5px solid #67e8f9;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 17px;
            font-weight: 800;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(6, 182, 212, 0.45);
            touch-action: manipulation;
        }

        #tab-left-fab-btn:active {
            transform: scale(0.90);
            background: #0284c7;
        }

        #enter-left-fab-btn {
            background: linear-gradient(135deg, #10b981 0%, #059669 100%);
            color: #ffffff;
            border: 1.5px solid #6ee7b7;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 17px;
            font-weight: 800;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(16, 185, 129, 0.45);
            touch-action: manipulation;
        }

        #enter-left-fab-btn:active {
            transform: scale(0.90);
            background: #047857;
        }

        /* Transparent Floating D-Pad (Top Left, Centered under Number Row) */
        #elevated-dpad {
            position: fixed;
            top: calc(env(safe-area-inset-top, 0px) + 145px);
            left: 144px; /* Centered relative to the 212px wide number row starting at 76px */
            right: auto;
            z-index: 10010;
            width: 76px;
            height: 76px;
            border-radius: 50%;
            background: rgba(0, 0, 0, 0.25);
            backdrop-filter: blur(8px);
            border: 1px solid rgba(56, 189, 248, 0.2);
            box-shadow: 0 4px 16px rgba(0, 0, 0, 0.3), inset 0 0 8px rgba(56, 189, 248, 0.1);
            display: none;
            grid-template-columns: repeat(3, 1fr);
            grid-template-rows: repeat(3, 1fr);
            align-items: center;
            justify-items: center;
            touch-action: manipulation;
        }

        body.keyboard-open #elevated-dpad,
        body.dpad-pinned #elevated-dpad {
            display: grid !important;
        }

        /* Floating Number Row (Appears just above D-Pad) */
        #floating-number-row {
            position: fixed;
            top: calc(env(safe-area-inset-top, 0px) + 65px);
            left: 76px; /* Clears the left FABs */
            right: auto;
            z-index: 10010;
            display: none;
            flex-direction: row;
            justify-content: flex-start;
            gap: 4px;
            padding: 6px;
            background: rgba(0, 0, 0, 0.4);
            backdrop-filter: blur(12px);
            border: 1px solid rgba(56, 189, 248, 0.3);
            border-radius: 12px;
            box-shadow: 0 4px 16px rgba(0, 0, 0, 0.4), inset 0 0 8px rgba(56, 189, 248, 0.15);
        }

        body.keyboard-open #floating-number-row,
        body.dpad-pinned #floating-number-row {
            display: flex !important;
        }

        .float-num-btn {
            width: 30px;
            height: 36px;
            border-radius: 6px;
            background: rgba(56, 189, 248, 0.15);
            border: 1px solid rgba(56, 189, 248, 0.4);
            color: #fff;
            font-weight: 600;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 15px;
            touch-action: manipulation;
        }
        .float-num-btn:active {
            background: rgba(56, 189, 248, 0.4);
        }

        .dpad-btn {
            background: transparent;
            border: none;
            color: #38bdf8;
            font-size: 16px;
            font-weight: 800;
            width: 100%;
            height: 100%;
            display: flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            touch-action: manipulation;
            user-select: none;
            -webkit-user-select: none;
        }

        .dpad-btn:active {
            color: #ffffff;
            background: rgba(56, 189, 248, 0.35);
            border-radius: 50%;
            transform: scale(0.90);
        }

        /* Futuristic Glassmorphic Multi-View TTY Window Pill Bar */
        #tmux-window-pill-bar {
            position: fixed;
            top: 52px;
            left: 50%;
            transform: translateX(-50%);
            z-index: 10020;
            display: flex;
            align-items: center;
            gap: 6px;
            background: rgba(0, 0, 0, 0.88);
            backdrop-filter: blur(20px) saturate(180%);
            -webkit-backdrop-filter: blur(20px) saturate(180%);
            border: 1.5px solid rgba(56, 189, 248, 0.45);
            border-radius: 9999px;
            padding: 4px 10px;
            max-width: 92vw;
            overflow-x: auto;
            white-space: nowrap;
            box-shadow: 0 10px 32px rgba(2, 132, 199, 0.35), inset 0 0 15px rgba(56, 189, 248, 0.15);
            touch-action: pan-x;
            -webkit-overflow-scrolling: touch;
            scrollbar-width: none;
            transition: top 0.2s cubic-bezier(0.16, 1, 0.3, 1), transform 0.2s ease;
        }

        #tmux-window-pill-bar::-webkit-scrollbar {
            display: none;
        }

        .tty-window-pill {
            background: rgba(30, 41, 59, 0.55);
            color: #94a3b8;
            border: 1px solid rgba(148, 163, 184, 0.25);
            border-radius: 9999px;
            padding: 5px 12px;
            font-size: 11px;
            font-weight: 700;
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            cursor: pointer;
            display: flex;
            align-items: center;
            gap: 6px;
            user-select: none;
            -webkit-user-select: none;
            transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1);
        }

        .tty-window-pill.active {
            background: linear-gradient(135deg, #0284c7 0%, #7c3aed 100%);
            color: #ffffff;
            border: 1.2px solid #38bdf8;
            box-shadow: 0 4px 18px rgba(56, 189, 248, 0.6);
            transform: scale(1.03);
        }

        .tty-window-pill.pane-btn {
            background: linear-gradient(135deg, #b45309 0%, #d97706 100%);
            color: #ffffff;
            border: 1.2px solid #fde047;
            box-shadow: 0 4px 14px rgba(245, 158, 11, 0.4);
        }

        .tty-window-pill.close-btn {
            background: linear-gradient(135deg, #991b1b 0%, #dc2626 100%);
            color: #ffffff;
            border: 1.2px solid #fca5a5;
            box-shadow: 0 4px 14px rgba(239, 68, 68, 0.4);
        }

        .tty-window-pill.session-btn {
            background: linear-gradient(135deg, #000000 0%, #1e1b4b 100%);
            color: #38bdf8;
            border: 1.5px solid #38bdf8;
            box-shadow: 0 4px 16px rgba(56, 189, 248, 0.4);
            font-weight: 800;
        }

        .tty-window-pill.session-btn:hover {
            background: linear-gradient(135deg, #1e293b 0%, #312e81 100%);
            box-shadow: 0 4px 20px rgba(56, 189, 248, 0.6);
        }

        .tty-window-pill.session-tab {
            background: rgba(0, 0, 0, 0.85);
            color: #94a3b8;
            border: 1px solid rgba(56, 189, 248, 0.35);
        }

        .tty-window-pill.session-tab:hover {
            background: rgba(30, 41, 59, 0.95);
            color: #38bdf8;
            border-color: #38bdf8;
        }

        .tty-window-pill.session-tab.active {
            background: linear-gradient(135deg, #0284c7 0%, #2563eb 100%);
            color: #ffffff;
            border: 1.5px solid #38bdf8;
            box-shadow: 0 0 14px rgba(56, 189, 248, 0.55);
            font-weight: 800;
        }

        .tty-window-pill.add-btn {
            background: rgba(0, 0, 0, 0.7);
            color: #38bdf8;
            border: 1px dashed rgba(56, 189, 248, 0.6);
        }

        .tty-window-pill.add-btn:hover {
            background: rgba(56, 189, 248, 0.25);
        }

        .tty-window-pill:active {
            transform: scale(0.92);
        }

        /* Mission Control Visual Workspace Switcher CSS */
        #mission-control-modal {
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(10, 15, 29, 0.94);
            backdrop-filter: blur(20px);
            -webkit-backdrop-filter: blur(20px);
            z-index: 10090;
            flex-direction: column;
            overflow: hidden;
            animation: mcFadeIn 0.25s cubic-bezier(0.16, 1, 0.3, 1);
        }

        @keyframes mcFadeIn {
            from { opacity: 0; transform: scale(0.97); }
            to { opacity: 1; transform: scale(1); }
        }

        .mc-card {
            background: #000000;
            border: 1.5px solid #334155;
            border-radius: 14px;
            padding: 16px;
            display: flex;
            flex-direction: column;
            justify-content: space-between;
            gap: 12px;
            cursor: pointer;
            transition: all 0.22s cubic-bezier(0.16, 1, 0.3, 1);
            position: relative;
            overflow: hidden;
        }

        .mc-card:hover {
            border-color: #38bdf8;
            transform: translateY(-3px);
            box-shadow: 0 12px 28px rgba(56, 189, 248, 0.25);
        }

        .mc-card.active-workspace {
            border: 2px solid #38bdf8;
            background: linear-gradient(145deg, #000000 0%, #1e1b4b 100%);
            box-shadow: 0 0 26px rgba(56, 189, 248, 0.45);
        }

        .mc-preview-box {
            background: #020617;
            border: 1px solid #1e293b;
            border-radius: 8px;
            padding: 10px 12px;
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            font-size: 11px;
            color: #38bdf8;
            min-height: 64px;
            display: flex;
            flex-direction: column;
            justify-content: center;
            gap: 4px;
        }

        /* Floating Right-Side Scrollable Action Drawer Container */
        #fab-column-container {
            position: fixed;
            right: 14px;
            bottom: calc(var(--kb-offset, 0px) + 20px);
            max-height: calc(100vh - var(--kb-offset, 0px) - 60px);
            overflow-y: auto;
            overflow-x: hidden;
            display: flex;
            flex-direction: column-reverse;
            gap: 10px;
            align-items: center;
            padding: 4px;
            z-index: 9999;
            scrollbar-width: none;
            -ms-overflow-style: none;
            touch-action: pan-y;
            -webkit-overflow-scrolling: touch;
            transition: bottom 0.2s cubic-bezier(0.16, 1, 0.3, 1), max-height 0.2s ease;
        }

        #fab-column-container::-webkit-scrollbar {
            display: none;
        }

        #fab-column-container button, #zoom-btn-pair {
            position: static !important;
            flex-shrink: 0;
        }

        /* Floating Enter / Send FAB Button (Appears ONLY when Keyboard is OPEN) */
        #enter-fab-btn {
            background: linear-gradient(135deg, #10b981, #059669);
            color: #ffffff;
            border: 1.5px solid #6ee7b7;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: none;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(16, 185, 129, 0.45);
            touch-action: manipulation;
        }

        body.keyboard-open #enter-fab-btn {
            display: flex !important;
        }

        #enter-fab-btn svg {
            width: 24px;
            height: 24px;
            stroke: #ffffff;
        }

        #enter-fab-btn:active {
            transform: scale(0.90);
            background: #34d399;
        }

        /* Floating Ctrl-C (^C) FAB Button */
        #ctrl-c-fab-btn {
            background: linear-gradient(135deg, #ef4444 0%, #b91c1c 100%);
            color: #ffffff;
            border: 1.5px solid #fca5a5;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: none;
            align-items: center;
            justify-content: center;
            font-size: 15px;
            font-family: monospace;
            font-weight: 800;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(239, 68, 68, 0.45);
            touch-action: manipulation;
        }

        #ctrl-c-fab-btn:active {
            transform: scale(0.90);
            background: #dc2626;
        }

        /* Floating Tab (⇥) FAB Button */
        #tab-fab-btn {
            background: linear-gradient(135deg, #06b6d4 0%, #0891b2 100%);
            color: #ffffff;
            border: 1.5px solid #67e8f9;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: none;
            align-items: center;
            justify-content: center;
            font-size: 18px;
            font-weight: 800;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(6, 182, 212, 0.45);
            touch-action: manipulation;
        }

        #tab-fab-btn:active {
            transform: scale(0.90);
            background: #0284c7;
        }

        /* Floating Image Clipboard Paste (Image SVG) FAB Button */
        #image-fab-btn {
            background: linear-gradient(135deg, #a855f7 0%, #7e22ce 100%);
            color: #ffffff;
            border: 1.5px solid #e9d5ff;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: none;
            align-items: center;
            justify-content: center;
            font-size: 20px;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(168, 85, 247, 0.45);
            touch-action: manipulation;
        }

        #image-fab-btn:active {
            transform: scale(0.90);
            background: #9333ea;
        }

        /* Floating Ctrl-U (^U / Clear Field) FAB Button */
        #ctrl-u-fab-btn {
            background: linear-gradient(135deg, #f59e0b 0%, #d97706 100%);
            color: #ffffff;
            border: 1.5px solid #fde68a;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: none;
            align-items: center;
            justify-content: center;
            font-size: 15px;
            font-family: monospace;
            font-weight: 800;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(245, 158, 11, 0.45);
            touch-action: manipulation;
        }

        #ctrl-u-fab-btn:active {
            transform: scale(0.90);
            background: #b45309;
        }

        /* Floating Clipboard Paste (iPhone / System) FAB Button */
        #paste-fab-btn {
            background: linear-gradient(135deg, #0284c7 0%, #0369a1 100%);
            color: #ffffff;
            border: 1.5px solid #38bdf8;
            border-radius: 50%;
            width: 54px;
            height: 54px;
            display: none;
            align-items: center;
            justify-content: center;
            font-size: 15px;
            font-family: monospace;
            font-weight: 800;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(2, 132, 199, 0.45);
            touch-action: manipulation;
        }

        #paste-fab-btn:active {
            transform: scale(0.90);
            background: #0369a1;
        }

        /* Collapsed Resting State: Hide secondary buttons when keyboard is closed & drawer collapsed */
        #tab-left-fab-btn,
        #enter-left-fab-btn,
        #kill-pane-btn,
        #split-h-btn,
        #split-v-btn,
        #mic-fab-btn,
        #esc-fab-btn,
        #ctrl-c-fab-btn,
        #ctrl-u-fab-btn,
        #paste-fab-btn,
        #image-fab-btn,
        #zoom-btn-pair {
            display: none;
        }

        /* Expanding Fill Terminal Viewport Logic - Zero out ttyd 10px default padding & margin */
        #terminal-container, .terminal-container, #terminal, body > iframe, #term-frame {
            position: relative !important;
            flex: 1 1 auto !important;
            min-height: 0 !important;
            width: 100% !important;
            height: 100% !important;
            max-height: 100% !important;
            top: 0 !important;
            bottom: 0 !important;
            left: 0 !important;
            right: 0 !important;
            margin: 0 !important;
            padding: 0 !important;
            box-sizing: border-box !important;
            background: #000000 !important;
            border: none !important;
            overflow: hidden !important;
        }

        #terminal-container {
            height: 100% !important;
            min-height: 100px !important;
            padding: 0 !important;
            margin: 0 !important;
            box-sizing: border-box !important;
        }

        body.dock-hidden #terminal-container {
            padding-bottom: max(2px, env(safe-area-inset-bottom, 0px)) !important;
        }

        body.fullsize-mode #terminal-container {
            padding-top: env(safe-area-inset-top, 0px) !important;
            padding-bottom: max(2px, env(safe-area-inset-bottom, 0px)) !important;
        }

        #terminal-container .terminal, #terminal-container div.xterm, .terminal-container, .terminal {
            height: 100% !important;
            width: 100% !important;
            padding: 0 !important;
            margin: 0 !important;
            position: relative !important;
            touch-action: none !important;
        }

        #terminal-container canvas, .xterm-screen canvas {
            position: absolute !important;
            top: 0 !important;
            left: 0 !important;
        }

        /* Full Size (Immersive Edge-to-Edge) Zero-Margin Terminal Mode */
        body.fullsize-mode #terminal-container, 
        body.fullsize-mode .terminal-container, 
        body.fullsize-mode #terminal, 
        body.fullsize-mode body > iframe, 
        body.fullsize-mode #term-frame {
            position: relative !important;
            flex: 1 1 auto !important;
            min-height: 0 !important;
            width: 100% !important;
            max-width: 100% !important;
            height: 100% !important;
            top: 0 !important;
            bottom: 0 !important;
            left: 0 !important;
            right: 0 !important;
            margin: 0 !important;
            padding: 0 !important;
        }

        body.fullsize-mode #top-app-header,
        body.fullsize-mode #bottom-app-dock {
            display: none !important;
        }

        /* Zero-Dependency Cross-Platform Inline Vector SVG Icons */
        .nav-icon {
            width: 14px;
            height: 14px;
            stroke: currentColor;
            stroke-width: 2.2;
            fill: none;
            stroke-linecap: round;
            stroke-linejoin: round;
            display: inline-block;
            vertical-align: -2px;
            flex-shrink: 0;
            margin-right: 3px;
        }

        .menu-icon {
            width: 16px;
            height: 16px;
            stroke: currentColor;
            stroke-width: 2.2;
            fill: none;
            stroke-linecap: round;
            stroke-linejoin: round;
            display: inline-block;
            vertical-align: -3px;
            margin-right: 8px;
            flex-shrink: 0;
        }

        .chip-icon {
            width: 13px;
            height: 13px;
            stroke: currentColor;
            stroke-width: 2.2;
            fill: none;
            stroke-linecap: round;
            stroke-linejoin: round;
            display: inline-block;
            vertical-align: -2px;
            flex-shrink: 0;
            margin-right: 4px;
        }

        .btn-icon {
            width: 15px;
            height: 15px;
            stroke: currentColor;
            stroke-width: 2.2;
            fill: none;
            stroke-linecap: round;
            stroke-linejoin: round;
            display: inline-block;
            vertical-align: -3px;
            flex-shrink: 0;
            margin-right: 5px;
        }

        svg, svg *, .menu-icon, .btn-icon, .chip-icon, .nav-icon {
            pointer-events: none !important;
        }

        .run-icon-svg {
            width: 10px;
            height: 10px;
            fill: currentColor;
            stroke: none;
            display: inline-block;
            vertical-align: middle;
        }

        .status-dot {
            width: 7px;
            height: 7px;
            border-radius: 50%;
            display: inline-block;
            flex-shrink: 0;
            margin-right: 4px;
        }

        .status-dot.-active {
            background-color: #22c55e;
            box-shadow: 0 0 6px #22c55e;
        }

        .status-dot.-idle {
            background-color: #eab308;
            box-shadow: 0 0 6px #eab308;
        }

        /* Floating Full Size Mode Toggle Pill Button (Left-Aligned, Fullsize Mode Only) */
        #fullsize-toggle-floating-btn {
            position: fixed;
            top: calc(6px + env(safe-area-inset-top, 0px));
            left: 8px;
            right: auto !important;
            z-index: 10040;
            background: rgba(0, 0, 0, 0.88);
            backdrop-filter: blur(12px);
            -webkit-backdrop-filter: blur(12px);
            border: 1.5px solid rgba(56, 189, 248, 0.5);
            color: #38bdf8;
            padding: 4px 10px;
            border-radius: 16px;
            font-size: 11px;
            font-weight: 700;
            cursor: pointer;
            box-shadow: 0 4px 14px rgba(0, 0, 0, 0.6);
            display: none;
            align-items: center;
            gap: 4px;
            transition: all 0.2s ease;
        }
        #fullsize-toggle-floating-btn:active {
            transform: scale(0.92);
        }

        body.fullsize-mode #fullsize-toggle-floating-btn {
            display: flex !important;
        }

        /* Floating Left-Side Dock Restore Circular Button (Stacked Above Keyboard Icon) */
        #dock-restore-floating-btn {
            position: static !important;
            bottom: auto !important;
            left: auto !important;
            width: 42px !important;
            height: 42px !important;
            border-radius: 50% !important;
            background: rgba(0, 0, 0, 0.9) !important;
            backdrop-filter: blur(12px) !important;
            -webkit-backdrop-filter: blur(12px) !important;
            border: 1.5px solid #38bdf8 !important;
            color: #38bdf8 !important;
            cursor: pointer;
            box-shadow: 0 6px 20px rgba(0, 0, 0, 0.6), 0 0 12px rgba(56, 189, 248, 0.3);
            display: none;
            align-items: center;
            justify-content: center;
            padding: 0 !important;
            user-select: none;
            touch-action: manipulation;
            transition: transform 0.15s cubic-bezier(0.16, 1, 0.3, 1), background 0.15s ease, border-color 0.15s ease !important;
        }

        #dock-restore-floating-btn:active {
            transform: scale(0.85) !important;
            background: #38bdf8 !important;
            color: #000000 !important;
        }

        body.dock-hidden #dock-restore-floating-btn,
        body.keyboard-open #dock-restore-floating-btn,
        [data-keyboard-active="true"] #dock-restore-floating-btn {
            display: flex !important;
        }

        #dock-restore-floating-btn.is-hidden-state {
            border-color: #f59e0b !important;
            color: #f59e0b !important;
            box-shadow: 0 0 12px rgba(245, 158, 11, 0.4) !important;
        }
        /* Intelligent Auto-Dim Idle UI System */
        #left-fab-column, 
        #fab-column-container, 
        #fullsize-toggle-floating-btn, 
        #elevated-dpad, 
        #zoom-btn-pair, 
        #fzf-nav-bar {
            transition: opacity 0.4s ease, transform 0.2s ease !important;
        }

        body.ui-idle:not(.keyboard-open):not(.fab-expanded) #left-fab-column,
        body.ui-idle:not(.keyboard-open):not(.fab-expanded) #fab-column-container,
        body.ui-idle:not(.keyboard-open):not(.fab-expanded) #fullsize-toggle-floating-btn,
        body.ui-idle:not(.keyboard-open):not(.fab-expanded) #elevated-dpad,
        body.ui-idle:not(.keyboard-open):not(.fab-expanded) #zoom-btn-pair {
            opacity: 0.15 !important;
            pointer-events: auto !important;
        }

        body.ui-idle #left-fab-column:hover,
        body.ui-idle #fab-column-container:hover,
        body.ui-idle #fullsize-toggle-floating-btn:hover,
        body.ui-idle #elevated-dpad:hover,
        body.ui-idle #zoom-btn-pair:hover {
            opacity: 1 !important;
        }

        /* Restored Floating Action Buttons Styling with Glassmorphism */
        #fab-btn, #keyboard-fab-btn {
            display: flex !important;
            visibility: visible !important;
            opacity: 1 !important;
            pointer-events: auto !important;
        }

        #left-fab-column {
            position: fixed;
            bottom: calc(42px + env(safe-area-inset-bottom, 0px));
            left: 12px;
            z-index: 10030;
            display: flex;
            flex-direction: column-reverse;
            gap: 8px;
            transition: bottom 0.25s cubic-bezier(0.16, 1, 0.3, 1), transform 0.25s ease !important;
        }

        #fab-column-container {
            position: fixed;
            bottom: calc(42px + env(safe-area-inset-bottom, 0px));
            right: 12px;
            max-height: calc(100vh - var(--kb-offset, 0px) - 60px);
            overflow-y: auto;
            overflow-x: hidden;
            z-index: 10030;
            display: flex;
            flex-direction: column-reverse;
            align-items: flex-end;
            gap: 8px;
            padding: 4px;
            scrollbar-width: none;
            -ms-overflow-style: none;
            touch-action: pan-y;
            -webkit-overflow-scrolling: touch;
            transition: bottom 0.25s cubic-bezier(0.16, 1, 0.3, 1), max-height 0.25s ease !important;
        }

        body.dock-hidden:not(.keyboard-open):not([data-keyboard-active="true"]) #left-fab-column,
        body.dock-hidden:not(.keyboard-open):not([data-keyboard-active="true"]) #fab-column-container {
            bottom: calc(12px + env(safe-area-inset-bottom, 0px)) !important;
        }

        /* Resting State: Hide secondary buttons when keyboard is closed & drawer collapsed */
        #tab-left-fab-btn,
        #enter-left-fab-btn,
        #kill-pane-btn,
        #split-h-btn,
        #split-v-btn,
        #mic-fab-btn,
        #esc-fab-btn,
        #ctrl-c-fab-btn,
        #ctrl-u-fab-btn,
        #paste-fab-btn,
        #image-fab-btn,
        #zoom-btn-pair {
            display: none;
        }

        /* Open Keyboard / Expanded State: Show primary quick terminal buttons */
        body.keyboard-open[data-keyboard-active="true"] #tab-left-fab-btn,
        body.keyboard-open[data-keyboard-active="true"] #enter-left-fab-btn,
        body.keyboard-open[data-keyboard-active="true"] #mic-fab-btn,
        body.keyboard-open[data-keyboard-active="true"] #esc-fab-btn,
        body.keyboard-open[data-keyboard-active="true"] #ctrl-c-fab-btn,
        body.keyboard-open[data-keyboard-active="true"] #ctrl-u-fab-btn,
        body.keyboard-open[data-keyboard-active="true"] #paste-fab-btn,
        body.keyboard-open[data-keyboard-active="true"] #image-fab-btn,
        body.fab-expanded #tab-left-fab-btn,
        body.fab-expanded #enter-left-fab-btn,
        body.fab-expanded #kill-pane-btn,
        body.fab-expanded #split-h-btn,
        body.fab-expanded #split-v-btn,
        body.fab-expanded #mic-fab-btn,
        body.fab-expanded #esc-fab-btn,
        body.fab-expanded #ctrl-c-fab-btn,
        body.fab-expanded #ctrl-u-fab-btn,
        body.fab-expanded #paste-fab-btn,
        body.fab-expanded #image-fab-btn,
        body.fab-expanded #zoom-btn-pair {
            display: flex !important;
        }

        /* Raised position for keyboard open state - Goldilocks Sweet Spot clearance top & bottom */
        body.keyboard-open[data-keyboard-active="true"] #left-fab-column,
        body.keyboard-open[data-keyboard-active="true"] #fab-column-container,
        body.fab-expanded #left-fab-column,
        body.fab-expanded #fab-column-container {
            bottom: calc(var(--kb-offset, 0px) + 6px) !important;
            max-height: calc(100vh - var(--kb-offset, 0px) - 20px) !important;
            gap: 4px !important;
        }

        body.keyboard-open[data-keyboard-active="true"] #fab-column-container button,
        body.keyboard-open[data-keyboard-active="true"] #left-fab-column button,
        body.fab-expanded #fab-column-container button,
        body.fab-expanded #left-fab-column button {
            width: 42px !important;
            height: 42px !important;
            font-size: 11px !important;
        }

        body.keyboard-open[data-keyboard-active="true"] #elevated-dpad,
        body.fab-expanded #elevated-dpad {
            display: grid !important;
            bottom: calc(var(--kb-offset, 0px) - 16px) !important;
        }

        body.keyboard-open[data-keyboard-active="true"] #sidebar,
        body.fab-expanded #sidebar {
            max-height: calc(100vh - var(--kb-offset, 0px));
            padding-bottom: calc(var(--kb-offset, 0px) - 10px);
        }

        /* Ultra-Compact Flexbox Docked Header & Dock Footer Layout System (30px) */
        #top-app-header {
            position: relative !important;
            top: auto !important;
            left: auto !important;
            right: auto !important;
            flex-shrink: 0 !important;
            height: auto !important;
            min-height: 32px !important;
            width: 100% !important;
            box-sizing: border-box !important;
            z-index: 10020;
            background: rgba(0, 0, 0, 0.94) !important;
            backdrop-filter: blur(12px) !important;
            -webkit-backdrop-filter: blur(12px) !important;
            border-bottom: 1px solid rgba(56, 189, 248, 0.25) !important;
            display: flex !important;
            align-items: center !important;
            justify-content: flex-start !important;
            gap: 6px !important;
            padding: 3px 6px !important;
            padding-top: max(3px, env(safe-area-inset-top, 0px)) !important;
            overflow-x: auto !important;
            overflow-y: hidden !important;
            white-space: nowrap !important;
            -webkit-overflow-scrolling: touch !important;
            scrollbar-width: none !important;
            box-shadow: 0 4px 14px rgba(0, 0, 0, 0.6);
            order: -1 !important; /* CRITICAL: Places header at TOP of flexbox viewport */
        }

        #top-app-header::-webkit-scrollbar {
            display: none !important;
            width: 0 !important;
            height: 0 !important;
        }

        #bottom-app-dock {
            position: relative !important;
            bottom: auto !important;
            left: auto !important;
            right: auto !important;
            flex-shrink: 0 !important;
            height: auto !important;
            min-height: 34px !important;
            width: 100% !important;
            box-sizing: border-box !important;
            z-index: 10020;
            background: rgba(0, 0, 0, 0.94) !important;
            backdrop-filter: blur(12px) !important;
            -webkit-backdrop-filter: blur(12px) !important;
            border-top: 1px solid rgba(56, 189, 248, 0.25) !important;
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 3px 6px !important;
            padding-bottom: max(4px, env(safe-area-inset-bottom, 0px)) !important;
            box-shadow: 0 -4px 14px rgba(0, 0, 0, 0.6);
            order: 99 !important; /* CRITICAL: Places dock at VERY BOTTOM of flexbox viewport */
            transition: transform 0.2s ease, opacity 0.2s ease;
        }

        body.dock-hidden #bottom-app-dock {
            display: none !important;
        }

        @media (max-width: 520px) {
            .btn-text-responsive {
                display: none !important;
            }
            .top-handle-btn {
                padding: 2px 6px !important;
                font-size: 10px !important;
                justify-content: center !important;
            }
            .top-handle-btn .nav-icon {
                margin-right: 0 !important;
            }
            #tmux-window-pill-bar {
                max-width: 32vw !important;
            }
            #bottom-app-dock {
                padding-left: 4px !important;
                padding-right: 4px !important;
            }
            .quick-keys-row {
                gap: 3px !important;
            }
            .key-btn {
                padding: 3px 5px !important;
                font-size: 10px !important;
            }
        }

        #tmux-window-pill-bar {
            position: relative !important;
            top: auto !important;
            left: auto !important;
            transform: none !important;
            max-width: 45vw;
            overflow-x: auto;
            white-space: nowrap;
            display: flex;
            align-items: center;
            gap: 4px;
            background: transparent !important;
            border: none !important;
            box-shadow: none !important;
            padding: 0 !important;
        }

        .top-handle-btn {
            background: rgba(30, 41, 59, 0.85);
            color: #38bdf8;
            border: 1px solid rgba(56, 189, 248, 0.3);
            border-radius: 8px;
            padding: 3px 8px;
            font-size: 11px;
            font-weight: 700;
            cursor: pointer;
            touch-action: manipulation;
            user-select: none;
            transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1);
            white-space: nowrap;
            box-shadow: 0 2px 6px rgba(0, 0, 0, 0.3);
        }

        .top-handle-btn:hover {
            border-color: #38bdf8;
            box-shadow: 0 0 10px rgba(56, 189, 248, 0.4);
            transform: translateY(-1px);
        }

        .top-handle-btn.-highlight {
            background: linear-gradient(135deg, #0284c7 0%, #0369a1 100%);
            color: #ffffff;
            border-color: #38bdf8;
            box-shadow: 0 2px 10px rgba(2, 132, 199, 0.5);
        }

        .top-handle-btn.-active-node {
            background: rgba(34, 197, 94, 0.15);
            color: #4ade80;
            border: 1px solid rgba(34, 197, 94, 0.5);
            font-weight: 700;
            box-shadow: 0 0 10px rgba(34, 197, 94, 0.25);
        }

        .top-handle-btn.-active-node:hover {
            background: rgba(34, 197, 94, 0.3);
            border-color: #4ade80;
            box-shadow: 0 0 14px rgba(34, 197, 94, 0.45);
        }

        .header-scope-select {
            background: rgba(0, 0, 0, 0.85);
            color: #38bdf8;
            border: 1px solid rgba(56, 189, 248, 0.45);
            border-radius: 6px;
            height: 22px;
            padding: 0 6px;
            font-size: 10px;
            font-weight: 700;
            cursor: pointer;
            outline: none;
            transition: all 0.2s ease;
            box-shadow: 0 2px 6px rgba(0, 0, 0, 0.3);
        }

        .header-scope-select:focus, .header-scope-select:hover {
            border-color: #38bdf8;
            box-shadow: 0 0 10px rgba(56, 189, 248, 0.5);
        }

        .top-handle-btn:active {
            background: #38bdf8;
            color: #000000;
        }

        /* --- 1. Top Text Entry Buffer Overlay (Keyboard-Safe Cyan Slate Theme) --- */
        #top-text-buffer-bar {
            position: fixed;
            top: 44px;
            left: 10px;
            right: 10px;
            transform: translateY(-250%);
            width: auto;
            max-width: 920px;
            margin: 0 auto;
            z-index: 10050;
            background: #000000;
            border: 2px solid #38bdf8;
            border-radius: 14px;
            padding: 12px 14px;
            box-shadow: 0 16px 40px rgba(0, 0, 0, 0.85), 0 0 30px rgba(56, 189, 248, 0.4);
            transition: transform 0.25s cubic-bezier(0.16, 1, 0.3, 1);
            color: #f8fafc;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        }

        #top-text-buffer-bar.active {
            transform: translateY(0);
        }

        .live-pulse-badge {
            background: rgba(100, 116, 139, 0.2);
            color: #94a3b8;
            border: 1px solid #64748b;
            border-radius: 12px;
            padding: 2px 8px;
            font-size: 10px;
            font-weight: 700;
            display: inline-flex;
            align-items: center;
            gap: 4px;
            transition: all 0.2s ease;
        }

        .buffer-bar-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 8px;
            gap: 6px;
        }

        .buffer-bar-title {
            color: #38bdf8;
            font-size: 13px;
            font-weight: 700;
            display: inline-flex;
            align-items: center;
            gap: 6px;
            white-space: nowrap !important;
            flex-shrink: 0;
        }

        .buffer-bar-row {
            display: flex;
            gap: 10px;
            align-items: flex-start;
        }

        .buffer-bar-input {
            flex: 1;
            background: #1e293b;
            color: #f8fafc;
            border: 1.5px solid #38bdf8;
            border-radius: 10px;
            padding: 12px 14px;
            font-size: 16px !important; /* Prevents iOS WebKit Auto-Zoom on Focus */
            outline: none;
            font-family: monospace;
            min-height: 48px;
            max-height: 200px;
            resize: none;
            line-height: 1.4;
            overflow-y: auto;
            box-sizing: border-box;
        }

        .buffer-bar-input:focus {
            border-color: #818cf8;
            box-shadow: 0 0 12px rgba(129, 140, 248, 0.5);
        }

        /* --- Captured Unsent Draft Buffers Styling --- */
        .drafts-box {
            background: rgba(0, 0, 0, 0.6);
            border: 1px solid #78350f;
            border-radius: 8px;
            padding: 8px 10px;
            margin-bottom: 8px;
        }

        .draft-chip {
            background: #451a03;
            color: #fbbf24;
            border: 1px dashed #f59e0b;
            border-radius: 6px;
            padding: 4px 8px;
            font-size: 11px;
            font-family: monospace;
            cursor: pointer;
            display: inline-flex;
            align-items: center;
            gap: 4px;
            flex-shrink: 0;
            user-select: none;
            touch-action: manipulation;
            transition: all 0.15s ease;
        }

        /* Mobile Optimization for Node & Fleet Management Modal */
        @media (max-width: 640px) {
            #node-view-modal > div {
                width: 100vw !important;
                max-width: 100vw !important;
                height: 100dvh !important;
                max-height: 100dvh !important;
                border-radius: 0 !important;
                border: none !important;
            }
            .node-table-wrapper {
                overflow-x: auto !important;
                -webkit-overflow-scrolling: touch !important;
                width: 100% !important;
            }
            .node-table-wrapper table {
                min-width: 540px !important;
            }
            .node-table-wrapper th,
            .node-table-wrapper td {
                white-space: nowrap !important;
                padding: 6px 8px !important;
                font-size: 11px !important;
            }
        }

        .draft-chip:active {
            background: #d97706;
            color: #ffffff;
            border-style: solid;
        }

        .draft-chip .draft-send-btn {
            font-size: 10px;
            background: rgba(251, 191, 36, 0.25);
            color: #fef08a;
            padding: 1px 5px;
            border-radius: 4px;
            margin-left: 2px;
            font-weight: 700;
        }

        .draft-chip .draft-send-btn:hover {
            background: #f59e0b;
            color: #000000;
        }

        /* --- 2. Voice Dictation Overlay Bar (Distinct Purple Voice Theme) --- */
        #voice-overlay-bar {
            position: fixed;
            top: 44px;
            left: 10px;
            right: 10px;
            transform: translateY(-250%);
            width: auto;
            max-width: 920px;
            margin: 0 auto;
            z-index: 10040;
            background: #1e1b4b;
            border: 2px solid #c084fc;
            border-radius: 14px;
            padding: 12px 14px;
            box-shadow: 0 16px 40px rgba(0, 0, 0, 0.85), 0 0 30px rgba(192, 132, 252, 0.35);
            transition: transform 0.25s cubic-bezier(0.16, 1, 0.3, 1);
            color: #f8fafc;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        }

        #voice-overlay-bar.active {
            transform: translateY(0);
        }

        .voice-bar-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 10px;
        }

        .voice-bar-title {
            color: #c084fc;
            font-size: 14px;
            font-weight: 700;
            display: flex;
            align-items: center;
            gap: 6px;
        }

        .voice-bar-input {
            flex: 1;
            background: #000000;
            color: #f8fafc;
            border: 1.5px solid #c084fc;
            border-radius: 10px;
            padding: 14px 16px;
            font-size: 16px !important;
            outline: none;
        }

        .voice-bar-input:focus {
            border-color: #e879f9;
            box-shadow: 0 0 12px rgba(232, 121, 249, 0.5);
        }

        /* Drawer Overlay */
        #overlay {
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            background: rgba(0, 0, 0, 0.6);
            backdrop-filter: blur(4px);
            z-index: 10000;
            opacity: 0;
            pointer-events: none;
            transition: opacity 0.25s ease;
        }

        #overlay.active {
            opacity: 1;
            pointer-events: auto;
        }

        /* Slide-out Sidebar Drawer */
        #sidebar {
            position: fixed;
            top: 0;
            left: -360px;
            width: 330px;
            height: 100%;
            background: #1e293b;
            border-right: 1px solid #334155;
            z-index: 10050;
            display: flex;
            flex-direction: column;
            padding: 16px;
            box-shadow: 6px 0 24px rgba(0, 0, 0, 0.5);
            transition: left 0.25s cubic-bezier(0.16, 1, 0.3, 1);
            overflow-y: auto;
            color: #f8fafc;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
        }

        #sidebar.active {
            left: 0;
        }

        body.keyboard-open #sidebar {
            max-height: calc(100vh - var(--kb-offset, 0px));
            padding-bottom: calc(var(--kb-offset, 0px) + 20px);
        }

        .sidebar-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding-bottom: 14px;
            border-bottom: 1px solid #334155;
            margin-bottom: 12px;
        }

        .sidebar-title {
            color: #38bdf8;
            font-size: 16px;
            font-weight: 700;
        }

        .close-btn {
            background: none;
            border: none;
            color: #94a3b8;
            font-size: 22px;
            cursor: pointer;
        }

        .section-label {
            color: #94a3b8;
            font-size: 11px;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            font-weight: 700;
            margin: 14px 0 8px 0;
        }

        .btn-grid {
            display: grid;
            grid-template-columns: 1fr;
            gap: 8px;
        }

        .btn-grid-2 {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 8px;
        }

        .action-btn {
            background: #000000;
            color: #f1f5f9;
            border: 1px solid #334155;
            border-radius: 8px;
            padding: 10px 14px;
            font-size: 13px;
            font-weight: 600;
            display: flex;
            align-items: center;
            gap: 8px;
            cursor: pointer;
            text-align: left;
            touch-action: manipulation;
        }

        .action-btn:active {
            background: #0284c7;
            color: #ffffff;
            border-color: #38bdf8;
        }

        .action-btn.-highlight {
            background: #0284c7;
            color: #ffffff;
            border-color: #38bdf8;
        }

        /* --- Expanded tmux Command Drawer & Presets Styling --- */
        .cmd-drawer-box {
            margin-top: 14px;
            padding-top: 14px;
            border-top: 1px solid #334155;
        }

        .drawer-tabs {
            display: flex;
            gap: 4px;
            margin-bottom: 10px;
            border-bottom: 1px solid #334155;
            padding-bottom: 6px;
            overflow-x: auto;
        }

        .drawer-tab {
            background: #000000;
            color: #94a3b8;
            border: 1px solid #334155;
            border-radius: 6px;
            padding: 4px 9px;
            font-size: 11px;
            font-weight: 600;
            cursor: pointer;
            white-space: nowrap;
            touch-action: manipulation;
        }

        .drawer-tab.active {
            background: #0284c7;
            color: #ffffff;
            border-color: #38bdf8;
        }

        .cmd-preset-grid {
            display: flex;
            flex-wrap: wrap;
            gap: 6px;
            margin-bottom: 12px;
            max-height: 180px;
            overflow-y: auto;
            padding-right: 2px;
        }

        .cmd-chip {
            background: #000000;
            color: #38bdf8;
            border: 1px solid #0284c7;
            border-radius: 6px;
            padding: 5px 8px;
            font-size: 11px;
            font-family: monospace;
            font-weight: 600;
            display: inline-flex;
            align-items: center;
            gap: 4px;
            cursor: pointer;
            touch-action: manipulation;
            transition: all 0.15s ease;
            user-select: none;
        }

        .cmd-chip:active {
            background: #0284c7;
            color: #ffffff;
            border-color: #38bdf8;
        }

        .cmd-chip.-tmux {
            border-color: #818cf8;
            color: #c7d2fe;
            background: #1e1b4b;
        }

        .cmd-chip.-tmux:active {
            background: #4f46e5;
            color: #ffffff;
        }

        .cmd-chip.-shell {
            border-color: #059669;
            color: #a7f3d0;
            background: #064e3b;
        }

        .cmd-chip.-shell:active {
            background: #10b981;
            color: #ffffff;
        }

        .cmd-chip.-pane {
            border-color: #d97706;
            color: #fde68a;
            background: #451a03;
        }

        .cmd-chip.-pane:active {
            background: #f59e0b;
            color: #ffffff;
        }

        .cmd-chip .run-icon {
            font-size: 10px;
            opacity: 0.8;
            margin-left: 3px;
            background: rgba(255,255,255,0.15);
            padding: 1px 4px;
            border-radius: 3px;
        }

        .cmd-chip .run-icon:hover {
            opacity: 1;
            background: #38bdf8;
            color: #000000;
        }

        .quick-keys-row {
            display: flex !important;
            align-items: center !important;
            justify-content: flex-start !important;
            gap: 4px !important;
            margin: 0 4px !important;
            flex: 1 1 auto !important;
            min-width: 0 !important;
            height: 26px !important;
            max-height: 26px !important;
            flex-wrap: nowrap !important;
            white-space: nowrap !important;
            overflow-x: auto !important;
            overflow-y: hidden !important;
            -webkit-overflow-scrolling: touch !important;
            scrollbar-width: none !important;
            -ms-overflow-style: none !important;
        }

        .quick-keys-row::-webkit-scrollbar {
            display: none !important;
            width: 0 !important;
            height: 0 !important;
        }

        #bottom-options-drawer.active {
            transform: translateY(0) !important;
        }

        .key-btn {
            flex: 0 0 auto;
            height: 26px;
            min-width: 32px;
            padding: 0 7px;
            line-height: 26px;
            text-align: center;
            background: #000000;
            color: #e2e8f0;
            border: 1px solid #334155;
            border-radius: 6px;
            font-size: 11px;
            font-family: monospace;
            font-weight: bold;
            cursor: pointer;
            touch-action: manipulation;
            box-sizing: border-box;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            white-space: nowrap;
        }

        .key-btn:active {
            background: #0284c7;
            color: #ffffff;
            border-color: #38bdf8;
        }

        .key-btn.-accent {
            border-color: #818cf8;
            color: #a5b4fc;
        }

        .key-btn.-danger {
            border-color: #ef4444;
            color: #fca5a5;
        }

        .key-btn.-confirming {
            background: rgba(239, 68, 68, 0.3) !important;
            border-color: #f87171 !important;
            color: #ffffff !important;
            animation: pulse-danger-btn 0.6s infinite alternate;
        }

        @keyframes pulse-danger-btn {
            0% { transform: scale(1); box-shadow: 0 0 4px rgba(239, 68, 68, 0.4); }
            100% { transform: scale(1.05); box-shadow: 0 0 10px rgba(239, 68, 68, 0.8); }
        }

        .recent-cmds-box {
            margin-bottom: 8px;
        }

        .recent-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 4px;
        }

        .recent-title {
            color: #94a3b8;
            font-size: 10px;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            font-weight: 700;
        }

        .recent-cmds {
            display: flex;
            gap: 6px;
            overflow-x: auto;
            padding-bottom: 4px;
            white-space: nowrap;
        }

        .recent-chip {
            background: #000000;
            color: #cbd5e1;
            border: 1px dashed #475569;
            border-radius: 5px;
            padding: 3px 7px;
            font-size: 11px;
            font-family: monospace;
            cursor: pointer;
            flex-shrink: 0;
        }

        .recent-chip:active {
            background: #0284c7;
            color: #ffffff;
        }

        .dictation-box {
            margin-top: 10px;
        }

        .dictation-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 8px;
        }

        .dictation-actions {
            display: flex;
            gap: 6px;
        }

        .small-btn {
            background: #334155;
            color: #cbd5e1;
            border: 1px solid #475569;
            border-radius: 6px;
            padding: 3px 8px;
            font-size: 11px;
            font-weight: 600;
            cursor: pointer;
            touch-action: manipulation;
        }

        .small-btn.-primary {
            background: #0284c7;
            color: #ffffff;
            border-color: #38bdf8;
        }

        .small-btn.-danger {
            background: #7f1d1d;
            color: #fca5a5;
            border-color: #991b1b;
        }

        .dictation-input {
            width: 100%;
            background: #000000;
            color: #f8fafc;
            border: 1px solid #38bdf8;
            border-radius: 8px;
            padding: 10px 12px;
            font-size: 15px;
            outline: none;
            margin-bottom: 8px;
        }

        /* Floating FZF Touch Navigation Control Bar */
        #fzf-nav-bar {
            position: fixed;
            top: 12px;
            left: 50%;
            transform: translateX(-50%) translateY(-140%);
            z-index: 10005;
            background: rgba(0, 0, 0, 0.96);
            backdrop-filter: blur(16px);
            -webkit-backdrop-filter: blur(16px);
            border: 1.5px solid #38bdf8;
            border-radius: 30px;
            padding: 6px 14px;
            display: flex;
            align-items: center;
            gap: 8px;
            box-shadow: 0 10px 32px rgba(0, 0, 0, 0.8), 0 0 20px rgba(56, 189, 248, 0.35);
            transition: transform 0.25s cubic-bezier(0.16, 1, 0.3, 1);
            touch-action: manipulation;
        }

        #fzf-nav-bar.active {
            transform: translateX(-50%) translateY(0);
        }

        .fzf-btn {
            background: #1e293b;
            color: #f8fafc;
            border: 1px solid #475569;
            border-radius: 20px;
            padding: 8px 14px;
            font-size: 13px;
            font-weight: 700;
            cursor: pointer;
            display: flex;
            align-items: center;
            gap: 4px;
            touch-action: manipulation;
            user-select: none;
            -webkit-user-select: none;
        }

        .fzf-btn:active {
            background: #0284c7;
            color: #ffffff;
            border-color: #38bdf8;
            transform: scale(0.95);
        }

        .fzf-btn.-enter {
            background: #065f46;
            color: #a7f3d0;
            border-color: #059669;
        }

        .fzf-btn.-enter:active {
            background: #10b981;
            color: #ffffff;
        }

        .fzf-btn.-esc {
            background: #7f1d1d;
            color: #fca5a5;
            border-color: #991b1b;
        }

        .fzf-btn.-esc:active {
            background: #dc2626;
            color: #ffffff;
        }

        /* Ambient OLED / System-Themed Lock Screen Idle Overlay */
        #idle-ambient-overlay {
            position: fixed;
            top: 0;
            left: 0;
            width: 100vw;
            height: 100vh;
            height: 100dvh;
            background: var(--theme-bg-gradient, radial-gradient(circle at center, rgba(0, 0, 0, 0.94), #020617));
            z-index: 100000;
            opacity: 0;
            pointer-events: none;
            transition: opacity 0.8s ease-in-out, background 0.4s ease;
            display: flex;
            flex-direction: column;
            justify-content: center;
            align-items: center;
            user-select: none;
            -webkit-user-select: none;
            backdrop-filter: blur(10px);
            -webkit-backdrop-filter: blur(10px);
        }

        #idle-ambient-overlay.active {
            opacity: 0.96;
            pointer-events: auto;
            cursor: pointer;
        }

        .idle-clock {
            font-size: 56px;
            font-weight: 800;
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            color: var(--theme-accent, #38bdf8);
            text-shadow: 0 0 32px var(--theme-accent-glow, rgba(56, 189, 248, 0.45)), 0 0 12px var(--theme-accent-glow, rgba(56, 189, 248, 0.3));
            transition: color 0.35s ease, text-shadow 0.35s ease;
            letter-spacing: -1px;
        }

        .idle-status-pill {
            margin-top: 16px;
            background: var(--theme-surface, rgba(0, 0, 0, 0.85));
            border: 1.5px solid var(--theme-border, rgba(56, 189, 248, 0.35));
            color: var(--theme-text, #94a3b8);
            padding: 8px 22px;
            border-radius: 24px;
            font-size: 13px;
            font-weight: 600;
            display: flex;
            align-items: center;
            gap: 8px;
            backdrop-filter: blur(14px);
            -webkit-backdrop-filter: blur(14px);
            box-shadow: 0 10px 30px rgba(0, 0, 0, 0.6), 0 0 20px var(--theme-accent-glow, rgba(56, 189, 248, 0.2));
            transition: all 0.35s ease;
        }
    </style>
"""

PWA_BODY = r"""
    <!-- Ambient OLED / System-Themed Lock Screen Overlay -->
    <div id="idle-ambient-overlay" onclick="wakeFromIdleAmbient()">
        <div id="idle-clock-display" class="idle-clock">00:00</div>
        <div class="idle-status-pill">
            <span style="color: var(--theme-accent, #38bdf8); font-weight: 700;">SysControl OS</span>
            <span style="opacity: 0.5;">•</span>
            <span id="idle-theme-name-badge" style="color: var(--theme-text, #f8fafc); font-weight: 600;">Cyan Slate Mode</span>
            <span style="opacity: 0.5;">•</span>
            <span style="color: var(--theme-accent, #38bdf8); font-weight: 700;">Tap to Wake</span>
        </div>
    </div>

    <!-- Floating FZF Navigation & Universal Touch Control Bar -->
    <div id="fzf-nav-bar">
        <button class="fzf-btn" onclick="sendTerminalArrow('Up', event)">▲ Up</button>
        <button class="fzf-btn" onclick="sendTerminalArrow('Down', event)">▼ Down</button>
        <button class="fzf-btn -enter" onclick="triggerAction('key-enter')">↵ Select</button>
        <button class="fzf-btn" onclick="openMobileKeyboard()">Search</button>
        <button class="fzf-btn -esc" onclick="toggleFzfNavBar(false); triggerAction('close-popup'); sendTerminalEscKey(event);" style="background: #dc2626; border-color: #ef4444; color: white; font-weight: 800;">✕ EXIT FZF</button>
    </div>

    <!-- Left-Side Vertical Floating Stack Container (Keyboard, Show Dock, Tab, Enter) -->
    <div id="left-fab-column">
        <button id="keyboard-fab-btn" onclick="triggerMobileKeyboard(event)" title="Toggle Soft Keyboard">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <rect x="2" y="4" width="20" height="16" rx="2.18" ry="2.18"/>
                <line x1="6" y1="8" x2="6" y2="8.01"/>
                <line x1="10" y1="8" x2="10" y2="8.01"/>
                <line x1="14" y1="8" x2="14" y2="8.01"/>
                <line x1="18" y1="8" x2="18" y2="8.01"/>
                <line x1="6" y1="12" x2="6" y2="12.01"/>
                <line x1="10" y1="12" x2="10" y2="12.01"/>
                <line x1="14" y1="12" x2="14" y2="12.01"/>
                <line x1="18" y1="12" x2="18" y2="12.01"/>
                <line x1="8" y1="16" x2="16" y2="16"/>
            </svg>
        </button>
        <!-- Floating Left-Side Dock Restore Eye Button (Stacked Directly Above Keyboard FAB) -->
        <button id="dock-restore-floating-btn" onclick="toggleBottomDock(false)" title="Restore Bottom Dock Bar">
            <svg class="nav-icon" viewBox="0 0 24 24" style="margin-right: 0; width: 22px; height: 22px;"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>
        </button>
        <button id="tab-left-fab-btn" onclick="sendTerminalTabKey(event)" title="Send Tab (Auto-Complete)">
            ⇥
        </button>
        <button id="enter-left-fab-btn" onclick="sendTerminalEnterKey(event)" title="Send Enter / Return Key">
            ↵
        </button>
    </div>



    <!-- Centered Transparent Floating D-Pad (Elevated State with Pane Resize Toggle) -->
    <div id="elevated-dpad">
        <div></div>
        <button class="dpad-btn" onclick="handleDPadDirection('Up', event)" title="Up Arrow / Resize Up (▲)">▲</button>
        <div></div>
        <button class="dpad-btn" onclick="handleDPadDirection('Left', event)" title="Left Arrow / Resize Left (◄)">◄</button>
        <button id="dpad-center-btn" class="dpad-btn" onclick="toggleDPadResizeMode()" title="Toggle Arrow vs Pane Resize Mode" style="font-size: 11px; color: #38bdf8; font-weight: 800; background: rgba(2, 132, 199, 0.25); border: 1px solid rgba(56, 189, 248, 0.5); border-radius: 50%;">┼</button>
        <button class="dpad-btn" onclick="handleDPadDirection('Right', event)" title="Right Arrow / Resize Right (►)">►</button>
        <div></div>
        <button class="dpad-btn" onclick="handleDPadDirection('Down', event)" title="Down Arrow / Resize Down (▼)">▼</button>
        <div></div>
    </div>

    <!-- Floating Number Row 1-5 (tied to D-Pad visibility via CSS) -->
    <div id="floating-number-row">
        <button class="float-num-btn" id="dpad-pin-btn" onclick="toggleDPadPin(); event.stopPropagation();" title="Pin D-Pad Open" style="font-size: 14px; background: rgba(14, 165, 233, 0.2);">📌</button>
        <button class="float-num-btn" onclick="sendTextToTerminal('1'); event.stopPropagation();">1</button>
        <button class="float-num-btn" onclick="sendTextToTerminal('2'); event.stopPropagation();">2</button>
        <button class="float-num-btn" onclick="sendTextToTerminal('3'); event.stopPropagation();">3</button>
        <button class="float-num-btn" onclick="sendTextToTerminal('4'); event.stopPropagation();">4</button>
        <button class="float-num-btn" onclick="sendTextToTerminal('5'); event.stopPropagation();">5</button>
    </div>

    <!-- Clean Fixed Top App Header Bar -->
    <div id="top-app-header">
        <div id="top-left-quick-switch" style="display: inline-flex; align-items: center; gap: 4px; flex-shrink: 0; margin-right: 4px; padding-right: 6px; border-right: 1px solid rgba(56, 189, 248, 0.35);">
            <div id="top-left-node-buttons" style="display: inline-flex; align-items: center; gap: 3px;">
                <button class="top-handle-btn" onclick="cycleTrixLevel('prev', 'node'); event.stopPropagation();" title="Previous Node" style="padding: 4px 7px; border-color: #22c55e; color: #4ade80;">◀</button>
                <button id="top-left-node-cur-btn" class="top-handle-btn -highlight" onclick="openNodeViewModal(); event.stopPropagation();" title="Active Node (Tap for Node Manager)" style="padding: 4px 8px; border-color: #22c55e; color: #4ade80; font-weight: 800;">🖥 local</button>
                <button class="top-handle-btn" onclick="cycleTrixLevel('next', 'node'); event.stopPropagation();" title="Next Node" style="padding: 4px 7px; border-color: #22c55e; color: #4ade80;">▶</button>
            </div>
            <div id="top-left-socket-buttons" style="display: inline-flex; align-items: center; gap: 3px;">
                <button class="top-handle-btn" onclick="cycleTrixLevel('prev', 'socket'); event.stopPropagation();" title="Previous Socket" style="padding: 4px 7px; border-color: #38bdf8; color: #38bdf8;">◀</button>
                <button id="top-left-sock-cur-btn" class="top-handle-btn -highlight" onclick="cycleTrixLevel('next', 'socket'); event.stopPropagation();" title="Active Socket (Tap to Cycle)" style="padding: 4px 8px; border-color: #38bdf8; color: #7dd3fc; font-weight: 800;">🔌 default</button>
                <button class="top-handle-btn" onclick="cycleTrixLevel('next', 'socket'); event.stopPropagation();" title="Next Socket" style="padding: 4px 7px; border-color: #38bdf8; color: #38bdf8;">▶</button>
            </div>
        </div>
        <button class="top-handle-btn" onclick="toggleFullSizeMode(); event.stopPropagation();" title="Toggle Full Size vs Bounded Layout"><svg class="nav-icon" viewBox="0 0 24 24"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg> Full</button>
        <button id="network-status-badge" class="top-handle-btn" onclick="openNetworkStatusModal(); event.stopPropagation();" title="Network Connection Status"><span class="status-dot -active"></span> Online</button>
        <button class="top-handle-btn -highlight" onclick="toggleTopBufferOverlay(true)"><svg class="nav-icon" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><line x1="6" y1="8" x2="6" y2="8.01"/><line x1="10" y1="8" x2="10" y2="8.01"/><line x1="18" y1="8" x2="18" y2="8.01"/><line x1="6" y1="12" x2="6" y2="12.01"/><line x1="10" y1="12" x2="10" y2="12.01"/><line x1="14" y1="12" x2="14" y2="12.01"/><line x1="18" y1="12" x2="18" y2="12.01"/><line x1="8" y1="16" x2="16" y2="16"/></svg> Buffer ▼</button>
        <button id="agent-inbox-status-badge" class="top-handle-btn" onclick="updateAgentInboxBadge(); event.stopPropagation();"><span class="status-dot -idle"></span> Idle</button>
        <div id="tmux-window-pill-bar"></div>
        <button id="active-node-badge" class="top-handle-btn -active-node" onclick="openNodeViewModal(); event.stopPropagation();" title="Active Computer Node Manager"><span class="status-dot -active"></span> tp (local)</button>
        <select id="header-node-scope-select" onchange="changeNodeScope(this.value); event.stopPropagation();" class="header-scope-select" title="Set Node & Socket Scope">
            <option value="all">[ALL]</option>
            <option value="local">[Local]</option>
            <option value="tailnet">[Fleet]</option>
            <option value="selected">[Scope Set]</option>
        </select>
        <button class="top-handle-btn -highlight" onclick="window.location.href='/hub/'; event.stopPropagation();" title="Open Tailnet Hub (/hub/)">🌐 Hub</button>
        <button class="top-handle-btn -highlight" onclick="var n=(typeof activeRemoteNode!=='undefined'&&activeRemoteNode)?activeRemoteNode:''; window.open(n?('/tailnet/'+encodeURIComponent(n)+'/syscontrol/'):'/tailnet/syscontrol/','_blank'); event.stopPropagation();" title="Open SysControl Waypipe & Fleet Dashboard (:7683)">🪟 Waypipe</button>
        <button class="top-handle-btn -highlight" onclick="triggerAction('fzf-tailscale'); event.stopPropagation();" title="Launch Tailscale Fleet Node Picker (FZF)"><svg class="nav-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><circle cx="19" cy="5" r="2"/><circle cx="5" y="5" r="2"/><circle cx="19" cy="19" r="2"/><circle cx="5" y="19" r="2"/><line x1="10" y1="10" x2="6.5" y2="6.5"/><line x1="14" y1="10" x2="17.5" y2="6.5"/><line x1="10" y1="14" x2="6.5" y2="17.5"/><line x1="14" y1="14" x2="17.5" y2="17.5"/></svg> Fleet</button>
        <button class="top-handle-btn -highlight" onclick="openFzfSuiteModal(); event.stopPropagation();" title="FZF OS Suite & Quick Tools Drawer">⚡ FZF Suite</button>
        <button class="top-handle-btn -highlight" onclick="triggerAction('fzf-projects'); event.stopPropagation();" title="Launch Projects & Repos Picker (FZF)"><svg class="nav-icon" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg> Projects</button>
        <button class="top-handle-btn -highlight" onclick="triggerAction('fzf-history'); event.stopPropagation();" title="Launch Shell Command History Picker (FZF)"><svg class="nav-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg> History</button>
        <button class="top-handle-btn" onclick="toggleBottomDock(); event.stopPropagation();" title="Toggle Bottom Dock Bar"><svg class="nav-icon" viewBox="0 0 24 24"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg> <span class="btn-text-responsive">Dock</span></button>
        <button class="top-handle-btn -highlight" onclick="openCommandPaletteModal(); event.stopPropagation();" title="Search Windows & Commands (Ctrl+K)"><svg class="nav-icon" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg> ⌘K</button>
        <button class="top-handle-btn -highlight" onclick="openMissionControlModal(); event.stopPropagation();" title="Open Mission Control Workspaces Grid (Alt+M)"><svg class="nav-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/></svg> Mission</button>
        <button class="top-handle-btn" onclick="openLayoutModal(); event.stopPropagation();"><svg class="nav-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="9" y1="21" x2="9" y2="9"/></svg> Layouts</button>
        <button class="top-handle-btn" onclick="toggleSidebar(); event.stopPropagation();"><svg class="nav-icon" viewBox="0 0 24 24"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg> Drawer</button>
    </div>

    <!-- Floating Full Size Toggle Handle (Visible when in Full Size or hover) -->
    <button id="fullsize-toggle-floating-btn" onclick="toggleFullSizeMode()" title="Toggle Full Size vs Bounded Layout">
        <svg class="nav-icon" viewBox="0 0 24 24"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg> Full Size
    </button>

    <!-- Clean Fixed Bottom App Dock Bar -->
    <div id="bottom-app-dock">
        <div style="display: flex; align-items: center; gap: 4px; flex-shrink: 0;">
            <button id="dock-key-btn" class="top-handle-btn -highlight" onclick="handleKeyBtnClick(event)" title="Click: Toggle Keyboard | Double-Click: Keyboard + Elevated Drawer"><svg class="nav-icon" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><line x1="6" y1="8" x2="6" y2="8.01"/><line x1="10" y1="8" x2="10" y2="8.01"/><line x1="14" y1="8" x2="14" y2="8.01"/><line x1="18" y1="8" x2="18" y2="8.01"/><line x1="6" y1="12" x2="6" y2="12.01"/><line x1="10" y1="12" x2="10" y2="12.01"/><line x1="14" y1="12" x2="14" y2="12.01"/><line x1="18" y1="12" x2="18" y2="12.01"/><line x1="8" y1="16" x2="16" y2="16"/></svg> <span class="btn-text-responsive">Key</span></button>
            <button class="top-handle-btn" onclick="toggleVoiceOverlay(true)" title="Toggle Voice Dictation"><svg class="nav-icon" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/></svg> <span class="btn-text-responsive">Voice</span></button>
        </div>
        <div id="quick-keys-bar-container" class="quick-keys-row" style="margin: 0 4px; display: flex; align-items: center; justify-content: flex-start; gap: 4px; flex: 1 1 auto; min-width: 0; flex-wrap: nowrap !important; overflow-x: auto; scrollbar-width: none; -ms-overflow-style: none;">
            <button class="key-btn -accent" onclick="pasteClipboardToTerminal()" title="Paste Clipboard Text"><svg class="chip-icon" viewBox="0 0 24 24" style="margin-right:2px; vertical-align:-1px;"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg> Paste</button>
            <button class="key-btn -success" onclick="uploadFileToBackend()" title="Upload File to Server"><svg class="chip-icon" viewBox="0 0 24 24" style="margin-right:2px; vertical-align:-1px;"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg> Upload</button>
            <select id="gesture-mode-select" class="key-btn" onchange="setGestureModeSetting(this.value)" style="background: #000000; color: #38bdf8; border: 1.5px solid #38bdf8; font-size: 12px; font-weight: 700; outline: none; cursor: pointer; padding: 4px 8px; border-radius: 8px;">
                <option value="tree">Swipe: Tree Nav</option>
                <option value="node">Swipe: Node</option>
                <option value="socket">Swipe: Socket</option>
                <option value="session">Swipe: Session</option>
                <option value="window">Swipe: Window</option>
                <option value="pane">Swipe: Pane</option>
                <option value="tui_pass">Swipe: TUI Pass</option>
            </select>
            <button class="key-btn -accent" onclick="triggerAction('tmux-split-h')" title="Split Pane Side-by-Side (Horizontal)"><svg class="nav-icon" style="margin-right:2px;" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="12" y1="3" x2="12" y2="21"/></svg> Split H</button>
            <button class="key-btn -tmux" onclick="triggerAction('tmux-zoom')" title="Toggle Maximize Active Pane (Zoom)" style="padding: 10px; width: 38px; display: flex; align-items: center; justify-content: center;"><svg class="chip-icon" viewBox="0 0 24 24" style="margin: 0;"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg></button>
            <button class="key-btn -accent" onclick="triggerAction('tmux-split-v')" title="Split Pane Top-and-Bottom (Vertical)"><svg class="nav-icon" style="margin-right:2px;" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="12" x2="21" y2="12"/></svg> Split V</button>
            <button id="dock-kill-pane-btn" class="key-btn -danger" onclick="confirmKillPane()" title="Close Active tmux Pane (Tap twice to confirm)"><svg class="chip-icon" viewBox="0 0 24 24" style="margin-right:2px; vertical-align:-1px;"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg> Kill Pane</button>
            <button class="key-btn -danger" onclick="triggerAction('key-ctrl-c')" title="Send Ctrl+C">^C</button>
            <button class="key-btn -accent" onclick="triggerAction('key-ctrl-d')" title="Send Ctrl+D">^D</button>
            <button class="key-btn -accent" onclick="triggerAction('key-ctrl-l')" title="Clear Screen">^L</button>
            <button class="key-btn" onclick="triggerAction('key-esc')" title="Send Escape">Esc</button>
            <button class="key-btn" onclick="triggerAction('key-tab')" title="Send Tab Key">Tab ↹</button>
            <button class="key-btn" onclick="triggerAction('key-up')" title="Up Arrow"><svg class="nav-icon" style="margin-right:0;" viewBox="0 0 24 24"><polyline points="18 15 12 9 6 15"/></svg></button>
            <button class="key-btn" onclick="triggerAction('key-down')" title="Down Arrow"><svg class="nav-icon" style="margin-right:0;" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg></button>
            <button class="key-btn -success" onclick="triggerAction('key-enter')" title="Send Enter Key"><svg class="nav-icon" style="margin-right:0;" viewBox="0 0 24 24"><polyline points="9 10 4 15 9 20"/><path d="M20 4v7a4 4 0 0 1-4 4H4"/></svg></button>
            <button class="key-btn" onclick="openAwesomuxModal()" title="Open Tmux Grid">Grid</button>
            <button class="key-btn" onclick="openNodeViewModal()" title="Node Fleet">Nodes</button>
            <button class="key-btn" onclick="toggleFullSizeMode()" title="Full Size Mode">Full</button>
        </div>
        <div style="display: flex; align-items: center; gap: 4px; flex-shrink: 0;">
            <button id="dock-toggle-btn" class="top-handle-btn" onclick="toggleBottomDock(); event.stopPropagation();" title="Toggle / Hide Bottom Dock"><svg class="nav-icon" viewBox="0 0 24 24"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg> <span class="btn-text-responsive">Hide</span></button>
            <button class="top-handle-btn" onclick="toggleBottomOptionsDrawer(); event.stopPropagation();" title="Toggle Sliding Options Drawer"><svg class="nav-icon" viewBox="0 0 24 24"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg> <span class="btn-text-responsive">Menu</span></button>
        </div>
    </div>

    <!-- Sliding Bottom Options Drawer (Bottom Sheet) -->
    <div id="bottom-options-overlay" onclick="toggleBottomOptionsDrawer(false)" style="position: fixed; inset: 0; background: rgba(0, 0, 0, 0.6); backdrop-filter: blur(6px); -webkit-backdrop-filter: blur(6px); z-index: 10025; opacity: 0; pointer-events: none; transition: opacity 0.25s ease;"></div>

    <div id="bottom-options-drawer" style="position: fixed; bottom: 0; left: 0; right: 0; z-index: 10030; background: rgba(0, 0, 0, 0.96); backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px); border-top: 1.5px solid #38bdf8; border-radius: 20px 20px 0 0; max-height: 75vh; overflow-y: auto; transform: translateY(100%); transition: transform 0.28s cubic-bezier(0.16, 1, 0.3, 1); box-shadow: 0 -10px 40px rgba(0,0,0,0.8);">
        <div style="width: 36px; height: 4px; background: #475569; border-radius: 2px; margin: 8px auto 10px auto; opacity: 0.8;"></div>
        <div style="display: flex; justify-content: space-between; align-items: center; padding: 0 16px 10px 16px; border-bottom: 1px solid #334155;">
            <div style="display: flex; align-items: center; gap: 8px; font-weight: 800; font-size: 15px; color: #38bdf8;">
                <svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8; width: 20px; height: 20px;"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>
                <span>Sliding Terminal Options Drawer</span>
            </div>
            <button onclick="toggleBottomOptionsDrawer(false)" style="background: none; border: none; color: #94a3b8; font-size: 20px; font-weight: bold; cursor: pointer; padding: 2px 8px;">✕</button>
        </div>

        <div style="padding: 14px 16px 24px 16px; display: flex; flex-direction: column; gap: 14px;">
            <!-- Section 1: Quick Actions & Presets -->
            <div style="font-size: 11px; font-weight: 700; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.5px;">Quick Terminal Shortcuts</div>
            <div style="display: flex; gap: 6px; overflow-x: auto; padding-bottom: 4px; scrollbar-width: none;">
                <button class="key-btn -accent" onclick="pasteClipboardToTerminal(); toggleBottomOptionsDrawer(false);"><svg class="chip-icon" viewBox="0 0 24 24" style="margin-right:2px;"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg> Paste</button>
                <button class="key-btn -danger" onclick="triggerAction('key-ctrl-c'); toggleBottomOptionsDrawer(false);">^C</button>
                <button class="key-btn -accent" onclick="triggerAction('key-ctrl-d'); toggleBottomOptionsDrawer(false);">^D</button>
                <button class="key-btn -accent" onclick="triggerAction('key-ctrl-l'); toggleBottomOptionsDrawer(false);">^L Clear</button>
                <button class="key-btn" onclick="triggerAction('key-esc'); toggleBottomOptionsDrawer(false);">Esc</button>
                <button class="key-btn" onclick="triggerAction('key-tab'); toggleBottomOptionsDrawer(false);">Tab ↹</button>
                <button class="key-btn" onclick="triggerAction('key-up'); toggleBottomOptionsDrawer(false);">▲ Up</button>
                <button class="key-btn" onclick="triggerAction('key-down'); toggleBottomOptionsDrawer(false);">▼ Down</button>
                <button class="key-btn -success" onclick="triggerAction('key-enter'); toggleBottomOptionsDrawer(false);">↵ Enter</button>
            </div>

            <!-- Section 2: Tmux Split & Layout Controls -->
            <div style="font-size: 11px; font-weight: 700; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.5px;">Tmux Split & View Controls</div>
            <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;">
                <button class="action-btn -highlight" style="padding: 10px 12px; font-size: 12px; display: flex; align-items: center; gap: 8px;" onclick="triggerAction('tmux-split-h'); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="12" y1="3" x2="12" y2="21"/></svg> Split Right (Side-by-Side)
                </button>
                <button class="action-btn -highlight" style="padding: 10px 12px; font-size: 12px; display: flex; align-items: center; gap: 8px;" onclick="triggerAction('tmux-split-v'); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="12" x2="21" y2="12"/></svg> Split Down (Top/Bottom)
                </button>
                <button class="action-btn" style="padding: 10px 12px; font-size: 12px; display: flex; align-items: center; gap: 8px;" onclick="triggerAction('tmux-zoom'); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg> Zoom Active Pane
                </button>
                <button class="action-btn" style="padding: 10px 12px; font-size: 12px; display: flex; align-items: center; gap: 8px;" onclick="triggerAction('tmux-new-window'); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="12" y1="8" x2="12" y2="16"/><line x1="8" y1="12" x2="16" y2="12"/></svg> New Tmux Window
                </button>
                <button class="action-btn" style="padding: 10px 12px; font-size: 12px; display: flex; align-items: center; gap: 8px;" onclick="triggerAction('tmux-next-layout'); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg> Cycle Layout
                </button>
                <button class="action-btn" style="padding: 10px 12px; font-size: 12px; display: flex; align-items: center; gap: 8px;" onclick="triggerAction('tmux-sync-panes'); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg> Sync Panes
                </button>
                <button class="action-btn" style="padding: 10px 12px; font-size: 12px; display: flex; align-items: center; gap: 8px;" onclick="triggerAction('tmux-break-pane'); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 2 22 9"/><line x1="11" y1="13" x2="2" y2="22"/></svg> Break Pane
                </button>
                <button class="action-btn" style="padding: 10px 12px; font-size: 12px; display: flex; align-items: center; gap: 8px;" onclick="triggerAction('tmux-display-panes'); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="12" cy="12" r="3"/></svg> Identify Panes
                </button>
            </div>

            <!-- Section 3: Navigation & Workspaces -->
            <div style="font-size: 11px; font-weight: 700; color: #94a3b8; text-transform: uppercase; letter-spacing: 0.5px;">Navigation & Workspaces</div>
            <div style="display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px;">
                <button class="action-btn" style="padding: 8px; font-size: 11px; justify-content: center;" onclick="openAwesomuxModal(); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24" style="margin-right: 4px;"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg> Tmux Grid
                </button>
                <button class="action-btn" style="padding: 8px; font-size: 11px; justify-content: center;" onclick="openNodeViewModal(); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24" style="margin-right: 4px;"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/></svg> Node Fleet
                </button>
                <button class="action-btn" style="padding: 8px; font-size: 11px; justify-content: center;" onclick="openLayoutModal(); toggleBottomOptionsDrawer(false);">
                    <svg class="menu-icon" viewBox="0 0 24 24" style="margin-right: 4px;"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="9" y1="21" x2="9" y2="9"/></svg> Layouts
                </button>
            </div>
        </div>
    </div>

    <!-- Custom Key Macro Manager Modal -->
    <div id="macro-editor-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(10px); z-index: 10015; padding: 20px; overflow-y: auto;">
        <div style="max-width: 520px; margin: 0 auto; background: #1e293b; border: 1.5px solid #38bdf8; border-radius: 16px; padding: 20px; box-shadow: 0 20px 50px rgba(0,0,0,0.8); color: #f8fafc;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h2 style="color: #38bdf8; font-size: 18px; margin: 0; display: flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg> Custom Key Shortcuts Manager</h2>
                <button onclick="closeMacroEditorModal()" style="background: none; border: none; color: #94a3b8; font-size: 24px; cursor: pointer;">✕</button>
            </div>
            
            <p style="color: #94a3b8; font-size: 13px; margin-bottom: 14px;">Customize, add, or color-code quick key shortcuts for mobile terminal navigation.</p>

            <div id="macro-items-list" style="display: flex; flex-direction: column; gap: 8px; max-height: 260px; overflow-y: auto; margin-bottom: 16px; padding-right: 4px;">
                <!-- List items rendered dynamically -->
            </div>

            <div style="border-top: 1px solid #334155; padding-top: 14px;">
                <h3 style="font-size: 14px; color: #38bdf8; margin-bottom: 10px;">Add New Shortcut</h3>
                <div style="display: flex; flex-direction: column; gap: 8px;">
                    <input type="text" id="macro-input-label" class="dictation-input" placeholder="Button Label (e.g. git status, ^Z, htop)" style="margin-bottom:0; font-size:13px;">
                    <input type="text" id="macro-input-action" class="dictation-input" placeholder="Command or Action (e.g. cmd:git status, key-ctrl-c)" style="margin-bottom:0; font-size:13px;">
                    <div style="display: flex; gap: 8px; align-items: center;">
                        <select id="macro-input-color" class="header-scope-select" style="flex:1; padding:8px;">
                            <option value="-accent">Blue (-accent)</option>
                            <option value="-danger">Red (-danger)</option>
                            <option value="-success">Green (-success)</option>
                            <option value="-primary">Cyan (-primary)</option>
                            <option value="">Neutral</option>
                        </select>
                        <button class="small-btn -primary" onclick="addNewMacroItem()" style="padding: 8px 16px; font-weight:700;">+ Add Key</button>
                    </div>
                </div>
            </div>

            <div style="display:flex; justify-content:space-between; margin-top:16px; padding-top:12px; border-top:1px solid #334155;">
                <button class="small-btn" onclick="openHapticTestModal()">📳 Test Haptics</button>
                <div style="display:flex; gap:8px;">
                    <button class="small-btn -danger" onclick="resetDefaultMacros()">Reset Defaults</button>
                    <button class="small-btn -primary" onclick="closeMacroEditorModal()">Done</button>
                </div>
            </div>
        </div>
    </div>

    <!-- Haptic Diagnostic & Test Bench Modal -->
    <div id="haptic-test-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(10px); z-index: 10020; padding: 20px; overflow-y: auto;">
        <div style="max-width: 500px; margin: 0 auto; background: #1e293b; border: 1.5px solid #38bdf8; border-radius: 16px; padding: 20px; box-shadow: 0 20px 50px rgba(0,0,0,0.8); color: #f8fafc;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h2 style="color: #38bdf8; font-size: 18px; margin: 0; display: flex; align-items: center; gap: 8px;">📳 Mobile Haptics Test Bench</h2>
                <button onclick="closeHapticTestModal()" style="background: none; border: none; color: #94a3b8; font-size: 24px; cursor: pointer;">✕</button>
            </div>
            
            <p style="color: #94a3b8; font-size: 13px; margin-bottom: 12px;">Test tactile physical vibrations live on your phone.</p>

            <div id="haptic-compat-info-badge" style="font-size: 11px; color: #38bdf8; background: #000000; border: 1px solid #334155; border-radius: 8px; padding: 8px 12px; margin-bottom: 16px; display: flex; align-items: center; gap: 8px;">
                <!-- Dynamically populated by updateHapticCompatBadge() -->
            </div>

            <!-- Test Trigger Buttons -->
            <div style="margin-bottom: 20px;">
                <label style="color: #38bdf8; font-size: 12px; font-weight: bold; text-transform: uppercase; display: block; margin-bottom: 8px;">Live Test Triggers:</label>
                <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 10px;">
                    <button class="cmd-chip -tmux" style="padding: 12px; font-size: 13px; font-weight: bold;" onclick="triggerHaptic('tap')">⚡ Key Tap (10ms)</button>
                    <button class="cmd-chip -tmux" style="padding: 12px; font-size: 13px; font-weight: bold;" onclick="triggerHaptic('drawer')">📂 Drawer Pop (25ms)</button>
                    <button class="cmd-chip -tmux" style="padding: 12px; font-size: 13px; font-weight: bold; border-color: #f87171; color: #f87171;" onclick="triggerHaptic('danger')">🚨 Danger Thud</button>
                    <button class="cmd-chip -tmux" style="padding: 12px; font-size: 13px; font-weight: bold;" onclick="testPhysicalVibrateOnly()">📳 Physical Vibrate Only</button>
                </div>
            </div>

            <!-- Configuration & Mode Settings -->
            <div style="border-top: 1px solid #334155; padding-top: 14px; margin-bottom: 16px;">
                <label style="color: #38bdf8; font-size: 12px; font-weight: bold; text-transform: uppercase; display: block; margin-bottom: 8px;">Haptic Feedback Mode:</label>
                <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 6px; margin-bottom: 14px;">
                    <button class="small-btn -primary" id="hm-btn-vibrate" onclick="setHapticMode('vibrate')">Vibrate</button>
                    <button class="small-btn -danger" id="hm-btn-none" onclick="setHapticMode('none')">Off</button>
                </div>
            </div>

            <div style="display: flex; justify-content: space-between; border-top: 1px solid #334155; padding-top: 12px;">
                <button class="small-btn" onclick="openGestureApiTestModal()" style="background: #0284c7; color: white;">📡 Gesture & API Test Panel</button>
                <button class="small-btn -primary" onclick="closeHapticTestModal()">Done</button>
            </div>
        </div>
    </div>

    <!-- Touch Gestures & Python API Communication Test Bench Modal -->
    <div id="gesture-api-test-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.88); backdrop-filter: blur(12px); z-index: 10025; padding: 16px; overflow-y: auto;">
        <div style="max-width: 650px; margin: 0 auto; background: #1e293b; border: 1.5px solid #38bdf8; border-radius: 16px; padding: 20px; box-shadow: 0 25px 60px rgba(0,0,0,0.9); color: #f8fafc; font-family: system-ui, -apple-system, sans-serif;">
            
            <!-- Modal Header -->
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; border-bottom: 1px solid #334155; padding-bottom: 12px;">
                <div>
                    <h2 style="color: #38bdf8; font-size: 18px; margin: 0; display: flex; align-items: center; gap: 8px; font-weight: 800;">
                        <span>📡 Touch Gestures & Python API Test Panel</span>
                    </h2>
                    <p style="color: #94a3b8; font-size: 12px; margin: 4px 0 0 0;">Interactive gesture telemetry sandbox & Python API endpoint test bench.</p>
                </div>
                <button onclick="closeGestureApiTestModal()" style="background: none; border: none; color: #94a3b8; font-size: 24px; cursor: pointer; padding: 4px 8px;">✕</button>
            </div>

            <!-- Header Diagnostic Status Badges -->
            <div style="display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; background: #000000; border: 1px solid #334155; border-radius: 10px; padding: 10px 14px; font-size: 11px; font-family: monospace;">
                <span id="api-status-badge" style="color: #4ade80; background: rgba(74,222,128,0.1); border: 1px solid rgba(74,222,128,0.3); padding: 2px 8px; border-radius: 6px;">● API: UNCHECKED</span>
                <span id="api-latency-badge" style="color: #38bdf8; background: rgba(56,189,248,0.1); border: 1px solid rgba(56,189,248,0.3); padding: 2px 8px; border-radius: 6px;">⏱ Latency: --ms</span>
                <span id="gesture-mode-badge" style="color: #f6e05e; background: rgba(246,224,94,0.1); border: 1px solid rgba(246,224,94,0.3); padding: 2px 8px; border-radius: 6px;">Mode: SESSION</span>
                <span id="telemetry-badge" style="color: #a78bfa; background: rgba(167,139,250,0.1); border: 1px solid rgba(167,139,250,0.3); padding: 2px 8px; border-radius: 6px;">Telemetry: ON</span>
            </div>

            <!-- Tab Navigation Buttons -->
            <div style="display: flex; gap: 8px; margin-bottom: 16px; border-bottom: 1px solid #334155; padding-bottom: 8px;">
                <button class="small-btn -primary" id="gt-tab-sandbox" onclick="switchGestureTestTab('sandbox')">🎯 Gesture Sandbox</button>
                <button class="small-btn" id="gt-tab-api" onclick="switchGestureTestTab('api')">⚡ Python API Tester</button>
                <button class="small-btn" id="gt-tab-logs" onclick="switchGestureTestTab('logs')">📜 Network & Event Logs</button>
            </div>

            <!-- TAB 1: GESTURE SANDBOX -->
            <div id="gt-content-sandbox" style="display: block;">
                <div style="font-size: 12px; color: #94a3b8; margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center;">
                    <span>Perform touch gestures inside the pad below (Swipe, Pinch, Double-Tap, Long-Press):</span>
                    <label style="display: flex; align-items: center; gap: 6px; font-size: 11px; color: #38bdf8; cursor: pointer;">
                        <input type="checkbox" id="gt-auto-telemetry-chk" checked onchange="window.gtAutoTelemetry = this.checked"> Auto-Send Telemetry to Python API
                    </label>
                </div>

                <!-- Interactive Touch Pad Area -->
                <div id="gesture-sandbox-pad" style="position: relative; width: 100%; height: 220px; background: radial-gradient(circle at center, #1e293b 0%, #000000 100%); border: 2px dashed #0284c7; border-radius: 12px; overflow: hidden; display: flex; flex-direction: column; align-items: center; justify-content: center; user-select: none; touch-action: none; cursor: crosshair;">
                    <div id="sandbox-target-dot" style="position: absolute; width: 36px; height: 36px; border-radius: 50%; border: 2px solid #38bdf8; background: rgba(56,189,248,0.25); box-shadow: 0 0 15px rgba(56,189,248,0.6); pointer-events: none; transform: translate(-50%, -50%); display: none;"></div>
                    <div id="sandbox-gesture-toast" style="position: absolute; top: 12px; font-size: 13px; font-weight: 800; color: #38bdf8; background: rgba(15,23,42,0.85); border: 1px solid #38bdf8; padding: 4px 12px; border-radius: 20px; display: none;">READY</div>
                    
                    <div style="text-align: center; color: #64748b; pointer-events: none;">
                        <div style="font-size: 28px; margin-bottom: 4px;">👇 👆 👈 👉</div>
                        <div style="font-size: 12px; font-weight: 700; color: #94a3b8;">TOUCH & SWIPE GESTURE TEST AREA</div>
                        <div style="font-size: 10px; color: #475569; margin-top: 2px;">Single Tap | Double Tap | 1/2 Finger Swipe | Edge Swipe | Pinch Zoom | Long Press</div>
                    </div>
                </div>

                <!-- Sandbox Live Readout Grid -->
                <div style="display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin-top: 12px; background: #000000; border: 1px solid #334155; border-radius: 10px; padding: 10px; font-size: 11px; font-family: monospace;">
                    <div>
                        <span style="color: #64748b; display: block;">LAST GESTURE:</span>
                        <span id="sb-readout-type" style="color: #38bdf8; font-weight: 700;">NONE</span>
                    </div>
                    <div>
                        <span style="color: #64748b; display: block;">DELTA (X, Y):</span>
                        <span id="sb-readout-delta" style="color: #f8fafc; font-weight: 700;">0px, 0px</span>
                    </div>
                    <div>
                        <span style="color: #64748b; display: block;">SPEED / FINGERS:</span>
                        <span id="sb-readout-speed" style="color: #4ade80; font-weight: 700;">0 px/ms | 1f</span>
                    </div>
                    <div>
                        <span style="color: #64748b; display: block;">EDGE / PINCH:</span>
                        <span id="sb-readout-extra" style="color: #f6e05e; font-weight: 700;">NONE | 1.0x</span>
                    </div>
                </div>
            </div>

            <!-- TAB 2: PYTHON API TESTER -->
            <div id="gt-content-api" style="display: none;">
                <label style="color: #38bdf8; font-size: 12px; font-weight: bold; text-transform: uppercase; display: block; margin-bottom: 8px;">Direct Python API Triggers:</label>
                <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; margin-bottom: 16px;">
                    <button class="cmd-chip -tmux" style="padding: 10px; font-size: 12px;" onclick="testPythonApiEndpoint('/api/health', 'GET')">🟢 GET /api/health</button>
                    <button class="cmd-chip -tmux" style="padding: 10px; font-size: 12px;" onclick="testPythonApiEndpoint('/api/gesture/test', 'GET')">📡 GET /api/gesture/test</button>
                    <button class="cmd-chip -tmux" style="padding: 10px; font-size: 12px;" onclick="testPythonApiEndpoint('/api/tmux/hierarchy', 'GET')">🗺 GET /api/tmux/hierarchy</button>
                    <button class="cmd-chip -tmux" style="padding: 10px; font-size: 12px;" onclick="testPythonApiEndpoint('/api/nodes/sockets', 'GET')">🔌 GET /api/nodes/sockets</button>
                    <button class="cmd-chip -tmux" style="padding: 10px; font-size: 12px; border-color: #a78bfa; color: #a78bfa;" onclick="testPythonApiEndpoint('/api/gesture/test', 'POST', {gesture: 'swipe_right', deltaX: 140, deltaY: 5, mode: 'session'})">🧪 POST Gesture Telemetry</button>
                    <button class="cmd-chip -tmux" style="padding: 10px; font-size: 12px; border-color: #38bdf8; color: #38bdf8;" onclick="testPythonApiEndpoint('/api/action', 'POST', {action: 'tmux-next-window'})">⚡ POST Action: Next Window</button>
                </div>

                <!-- Custom Payload Request Form -->
                <div style="background: #000000; border: 1px solid #334155; border-radius: 12px; padding: 12px;">
                    <label style="color: #38bdf8; font-size: 12px; font-weight: bold; text-transform: uppercase; display: block; margin-bottom: 8px;">Custom Python API Payload:</label>
                    <div style="display: flex; gap: 8px; margin-bottom: 8px;">
                        <select id="gt-custom-method" style="background: #1e293b; color: #38bdf8; border: 1px solid #334155; border-radius: 6px; padding: 6px; font-size: 12px; font-weight: bold;">
                            <option value="POST">POST</option>
                            <option value="GET">GET</option>
                        </select>
                        <input type="text" id="gt-custom-url" value="/api/gesture/test" style="flex: 1; background: #1e293b; color: #f8fafc; border: 1px solid #334155; border-radius: 6px; padding: 6px 10px; font-family: monospace; font-size: 12px;">
                    </div>
                    <textarea id="gt-custom-body" style="width: 100%; height: 75px; background: #1e293b; color: #86efac; border: 1px solid #334155; border-radius: 6px; padding: 8px; font-family: monospace; font-size: 11px; box-sizing: border-box; resize: vertical;" placeholder='{"action": "custom_test"}'></textarea>
                    <div style="display: flex; justify-content: flex-end; margin-top: 8px;">
                        <button class="small-btn -primary" style="padding: 6px 14px; font-weight: 700;" onclick="executeCustomApiRequest()">🚀 Send Request</button>
                    </div>
                </div>
            </div>

            <!-- TAB 3: NETWORK & EVENT LOGS -->
            <div id="gt-content-logs" style="display: none;">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                    <span style="font-size: 12px; color: #94a3b8;">Real-Time Diagnostic Log Output:</span>
                    <div style="display: flex; gap: 6px;">
                        <button class="small-btn" style="font-size: 10px; padding: 3px 8px;" onclick="copyGestureApiLogs()">📋 Copy Log</button>
                        <button class="small-btn -danger" style="font-size: 10px; padding: 3px 8px;" onclick="clearGestureApiLogs()">✕ Clear</button>
                    </div>
                </div>
                <div id="gesture-api-console-log" style="width: 100%; height: 230px; background: #090d16; border: 1px solid #334155; border-radius: 10px; padding: 10px; font-family: monospace; font-size: 11px; color: #38bdf8; overflow-y: auto; box-sizing: border-box; white-space: pre-wrap; word-break: break-all;">
[SYSTEM] Touch Gestures & Python API Test Console Initialized.
                </div>
            </div>

            <!-- Modal Footer -->
            <div style="display: flex; justify-content: space-between; align-items: center; border-top: 1px solid #334155; padding-top: 14px; margin-top: 16px;">
                <button class="small-btn" style="font-size: 11px; padding: 6px 12px;" onclick="testPythonApiEndpoint('/api/health', 'GET')">🔄 Re-Ping Server</button>
                <button class="small-btn -primary" style="padding: 6px 16px; font-weight: 700;" onclick="closeGestureApiTestModal()">Done</button>
            </div>
        </div>
    </div>

    <!-- 1. Top Text Entry Buffer Overlay (Keyboard Safe - Cyan Slate Theme) -->
    <div id="top-text-buffer-bar">
        <div class="buffer-bar-header">
            <div style="display: flex; align-items: center; gap: 6px; min-width: 0; flex-shrink: 0;">
                <span class="buffer-bar-title" style="white-space: nowrap !important;"><svg class="menu-icon" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><line x1="6" y1="8" x2="6" y2="8.01"/><line x1="10" y1="8" x2="10" y2="8.01"/><line x1="14" y1="8" x2="14" y2="8.01"/><line x1="18" y1="8" x2="18" y2="8.01"/><line x1="6" y1="12" x2="6" y2="12.01"/><line x1="10" y1="12" x2="10" y2="12.01"/><line x1="14" y1="12" x2="14" y2="12.01"/><line x1="18" y1="12" x2="18" y2="12.01"/><line x1="8" y1="16" x2="16" y2="16"/></svg> Live Text Buffer</span>
                <span id="live-buffer-badge" class="live-pulse-badge"><span class="status-dot -idle"></span> IDLE</span>
            </div>
            <div class="dictation-actions" style="display: flex; align-items: center; gap: 4px; flex-shrink: 0;">
                <button class="small-btn -primary" onclick="pasteClipboardToInput('top-buffer-input')" title="Paste Clipboard Text"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg> Paste</button>
                <button class="small-btn -danger" onclick="clearTopBufferText()" title="Clear text">✕ Clear</button>
                <button class="small-btn" onclick="toggleTopBufferOverlay(false)" style="margin-left: 2px;" title="Close Top Buffer">✕</button>
            </div>
        </div>
        <!-- Quick Preset Pills inside Top Text Buffer -->
        <div style="display: flex; gap: 4px; overflow-x: auto; padding-bottom: 6px; margin-bottom: 6px; white-space: nowrap; align-items: center; scrollbar-width: none; -ms-overflow-style: none;">
            <span id="sys-telemetry-chip" style="font-size: 11px; font-family: monospace; background: #000000; color: #38bdf8; border: 1px solid #334155; padding: 3px 8px; border-radius: 6px; flex-shrink: 0; display: inline-flex; align-items: center; gap: 4px;"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg> CPU: --% | RAM: --%</span>
            <button class="cmd-chip -tmux" onclick="toggleServerIdleModal()"><svg class="chip-icon" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg> Server Idle</button>
            <button class="cmd-chip -tmux" onclick="toggleDisplayPower()"><svg class="chip-icon" viewBox="0 0 24 24"><rect x="2" y="3" width="20" height="14" rx="2" ry="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg> Toggle Screen</button>
            <button class="cmd-chip -tmux" onclick="toggleHardwareModal()"><svg class="chip-icon" viewBox="0 0 24 24"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg> Hardware & Power</button>
            <button class="cmd-chip -tmux" onclick="openAudioPatchbayModal()"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg> Audio Patchbay</button>
            <button class="cmd-chip -tmux" onclick="openWaypipeModal()"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Remote Apps</button>
            <button class="cmd-chip -tmux" onclick="openAwesomuxModal()"><svg class="chip-icon" viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg> Awesomux Grid</button>
            <button class="cmd-chip -tmux" onclick="openThemeModal()"><svg class="chip-icon" viewBox="0 0 24 24"><path d="M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg> Theme & Term</button>
            <button class="cmd-chip -tmux" onclick="insertPresetCmd('tmux ls', true)"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg> tmux ls</button>
            <button class="cmd-chip -tmux" onclick="triggerAction('tmux-zoom')"><svg class="chip-icon" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg> Zoom Pane</button>
            <button class="cmd-chip -tmux" onclick="triggerAction('tmux-resize-u')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="18 15 12 9 6 15"/></svg> Resize ▲</button>
            <button class="cmd-chip -tmux" onclick="triggerAction('tmux-resize-d')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg> Resize ▼</button>
            <button class="cmd-chip -tmux" onclick="triggerAction('tmux-resize-l')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="15 18 9 12 15 6"/></svg> Resize ◄</button>
            <button class="cmd-chip -tmux" onclick="triggerAction('tmux-resize-r')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></svg> Resize ►</button>
            <button class="cmd-chip -tmux" onclick="triggerAction('tmux-sync-panes')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg> Sync Panes</button>
            <button class="cmd-chip -shell" onclick="insertPresetCmd('git status', true)"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" y1="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg> git status</button>
            <button class="cmd-chip -shell" onclick="insertPresetCmd('git diff', true)"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" y1="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg> git diff</button>
            <button class="cmd-chip -shell" onclick="insertPresetCmd('tailscale status', true)"><svg class="chip-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><circle cx="19" cy="5" r="2"/><circle cx="5" cy="5" r="2"/><circle cx="19" cy="19" r="2"/><circle cx="5" cy="19" r="2"/></svg> tailscale</button>
            <button class="cmd-chip -shell" onclick="insertPresetCmd('clear', true)"><svg class="chip-icon" viewBox="0 0 24 24"><path d="M12 3v3m0 12v3M3 12h3m12 0h3m-2.5-6.5l-2.1 2.1m-8.8 8.8l-2.1 2.1m0-13l2.1 2.1m8.8 8.8l2.1 2.1"/></svg> clear</button>
            <button class="cmd-chip -shell" onclick="insertPresetCmd('ls -la', true)"><svg class="chip-icon" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg> ls -la</button>
            <button class="cmd-chip -shell" onclick="insertPresetCmd('btop', true)"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg> btop</button>
            <button class="cmd-chip -shell" onclick="insertPresetCmd('df -h', true)"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="22" y1="12" x2="2" y2="12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" y1="16" x2="6.01" y2="16"/><line x1="10" y1="16" x2="10.01" y2="16"/></svg> df -h</button>
            <button class="cmd-chip -shell" onclick="insertPresetCmd('docker ps', true)"><svg class="chip-icon" viewBox="0 0 24 24"><rect x="2" y="2" width="20" height="20" rx="4"/><line x1="8" y1="6" x2="8.01" y2="6"/><line x1="12" y1="6" x2="12.01" y2="6"/><line x1="16" y1="6" x2="16.01" y2="6"/><line x1="8" y1="10" x2="8.01" y2="10"/><line x1="12" y1="10" x2="12.01" y2="10"/><line x1="16" y1="16" x2="16.01" y2="16"/></svg> docker ps</button>
        </div>
        <!-- Captured Unsent Drafts Container inside Top Text Buffer -->
        <div id="top-drafts-box" class="drafts-box" style="display: none; margin-bottom: 6px; background: rgba(0, 0, 0, 0.8); border: 1px solid rgba(251, 191, 36, 0.3); border-radius: 8px; padding: 6px 10px;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                <span style="font-size: 10px; color: #fbbf24; font-weight: 700; text-transform: uppercase; display: inline-flex; align-items: center; gap: 4px;"><svg class="nav-icon" viewBox="0 0 24 24"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg> Captured Unsent Drafts</span>
                <span style="font-size: 10px; color: #94a3b8; cursor: pointer;" onclick="clearSavedDrafts()">Clear Drafts</span>
            </div>
            <div id="top-drafts-list" style="display: flex; gap: 6px; overflow-x: auto; padding-bottom: 2px; white-space: nowrap;"></div>
        </div>
        <div class="buffer-bar-row" style="display: flex; gap: 8px; align-items: stretch; margin-bottom: 8px;">
            <textarea 
                id="top-buffer-input" 
                class="buffer-bar-input" 
                placeholder="Type command or draft here..." 
                autocomplete="off" 
                autocorrect="off" 
                autocapitalize="none"
                spellcheck="false"
                rows="2"
                style="flex: 1; min-height: 44px; max-height: 120px; background: #020617; color: #f8fafc; border: 1.5px solid #38bdf8; border-radius: 8px; padding: 8px 10px; font-size: 13px; font-family: monospace; resize: none; box-shadow: inset 0 2px 4px rgba(0, 0, 0, 0.5);"
                oninput="autoResizeInput(this); liveInputBuffer = this.value; updateLiveBufferUI();"
                onkeydown="handleTopBufferKeyPress(event)"
            ></textarea>
            <button class="action-btn -highlight" style="padding: 0 16px; min-width: 80px; font-weight: 800; font-size: 13px; display: flex; align-items: center; justify-content: center; gap: 6px; border-radius: 8px; background: linear-gradient(135deg, #0284c7, #0369a1); border-color: #38bdf8; color: white;" onclick="sendTopBufferCommand()">
                Send <svg class="btn-icon" viewBox="0 0 24 24" style="width: 14px; height: 14px; margin-right: 0;"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg>
            </button>
        </div>
        <!-- Attached Quick Terminal Keys Strip inside Top Buffer -->
        <div class="quick-keys-row" style="margin: 0; display: flex; align-items: center; justify-content: center; gap: 4px; flex-wrap: nowrap !important; overflow-x: auto; scrollbar-width: none; -ms-overflow-style: none;">
            <button class="key-btn -danger" onclick="triggerAction('key-ctrl-c')" title="Send Ctrl+C">^C</button>
            <button class="key-btn -accent" onclick="triggerAction('key-ctrl-d')" title="Send Ctrl+D">^D</button>
            <button class="key-btn -accent" onclick="triggerAction('key-ctrl-l')" title="Send Ctrl+L">^L</button>
            <button class="key-btn" onclick="triggerAction('key-esc')" title="Send Escape">Esc</button>
            <button class="key-btn" onclick="triggerAction('key-up')" title="Send Up Arrow"><svg class="nav-icon" style="margin-right:0;" viewBox="0 0 24 24"><polyline points="18 15 12 9 6 15"/></svg></button>
            <button class="key-btn" onclick="triggerAction('key-down')" title="Send Down Arrow"><svg class="nav-icon" style="margin-right:0;" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg></button>
            <button class="key-btn -accent" onclick="sendTopBufferTab()" title="Send Tab">↹</button>
            <button class="key-btn -accent" onclick="sendTopBufferCommand()" title="Send Enter">↵</button>
        </div>
    </div>

    <!-- 2. Voice Dictation Overlay Bar (Distinct Purple Voice Console) -->
    <div id="voice-overlay-bar">
        <div class="voice-bar-header">
            <span class="voice-bar-title"><svg class="menu-icon" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/></svg> Voice Dictation Console</span>
            <div class="dictation-actions">
                <button class="small-btn -primary" onclick="pasteClipboardToInput('voice-dict-input')" title="Paste Clipboard Text to Dictation Input"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg> Paste</button>
                <button class="small-btn -primary" onclick="sendVoiceTab()" title="Send Tab key">↹ Tab</button>
                <button class="small-btn" onclick="clearVoiceWord()" title="Clear last word">⌫ Word</button>
                <button class="small-btn -danger" onclick="clearVoiceText()" title="Clear text">✕ Clear</button>
                <button class="small-btn" onclick="toggleVoiceOverlay(false)" style="margin-left: 4px;" title="Close Voice Overlay">✕</button>
            </div>
        </div>
        <!-- Captured Unsent Drafts Container inside Voice Console -->
        <div id="voice-drafts-box" class="drafts-box" style="display: none; margin-bottom: 6px;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                <span style="font-size: 10px; color: #fbbf24; font-weight: 700; text-transform: uppercase; display: inline-flex; align-items: center; gap: 4px;"><svg class="nav-icon" viewBox="0 0 24 24"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg> Captured Unsent Drafts</span>
                <span style="font-size: 10px; color: #94a3b8; cursor: pointer;" onclick="clearSavedDrafts()">Clear</span>
            </div>
            <div id="voice-drafts-list" style="display: flex; gap: 6px; overflow-x: auto; padding-bottom: 2px; white-space: nowrap;"></div>
        </div>
        <div class="overlay-dict-row" style="display: flex; gap: 6px; align-items: center;">
            <input 
                type="text" 
                id="voice-dict-input" 
                class="voice-bar-input" 
                placeholder="Speak or dictate command..." 
                autocomplete="off" 
                autocorrect="off" 
                autocapitalize="none"
                onkeypress="handleVoiceKeyPress(event)"
                style="flex: 1; min-width: 0;"
            >
            <button class="small-btn -primary" style="padding: 8px 12px; font-weight: 700; white-space: nowrap;" onclick="sendVoiceCommand(false)" title="Insert text to terminal cursor without Enter">
                <svg class="btn-icon" viewBox="0 0 24 24"><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> Inject
            </button>
            <button class="small-btn -primary" style="padding: 8px 12px; font-weight: 700; background: #2563eb; border-color: #60a5fa; white-space: nowrap;" onclick="sendVoiceCommand(true)" title="Send & Execute in terminal">
                <svg class="run-icon-svg" viewBox="0 0 24 24" style="margin-right: 2px;"><polygon points="5 3 19 12 5 21 5 3"/></svg> Send
            </button>
            <button id="voice-listen-toggle-btn" class="action-btn -highlight" style="padding: 8px 12px; background: #7c3aed; border-color: #c084fc; transition: all 0.25s ease; white-space: nowrap;" onclick="toggleSpeechRecognition()" title="Start Web Speech Voice Recognition">
                <span id="voice-listen-label" style="display: flex; align-items: center; gap: 4px;">
                    <svg class="btn-icon" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/></svg> 🎙️
                </span>
            </button>
        </div>
    </div>

    <!-- Floating Right-Side Scrollable Action Drawer Container -->
    <div id="fab-column-container">
        <!-- Floating Action Button (Master Menu) -->
        <button id="fab-btn" onclick="toggleFabDrawer()" title="Expand Drawer / Open System Controls">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <line x1="21" x2="14" y1="4" y2="4"/>
                <line x1="10" x2="3" y1="4" y2="4"/>
                <line x1="21" x2="12" y1="12" y2="12"/>
                <line x1="8" x2="3" y1="12" y2="12"/>
                <line x1="21" x2="16" y1="20" y2="20"/>
                <line x1="12" x2="3" y1="20" y2="20"/>
                <line x1="14" x2="14" y1="2" y2="6"/>
                <line x1="8" x2="8" y1="10" y2="14"/>
                <line x1="16" x2="16" y1="18" y2="22"/>
            </svg>
        </button>

        <!-- Floating Kill Pane Button -->
        <button id="kill-pane-btn" onclick="confirmKillPane()" title="Close Focused tmux Pane">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <circle cx="12" cy="12" r="10"/>
                <line x1="15" y1="9" x2="9" y2="15"/>
                <line x1="9" y1="9" x2="15" y2="15"/>
            </svg>
        </button>

        <!-- Floating Split Horizontal Button -->
        <button id="split-h-btn" onclick="triggerAction('tmux-split-h')" title="Split Pane Right (Horizontal)">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <rect x="3" y="3" width="18" height="18" rx="2"/>
                <line x1="12" y1="3" x2="12" y2="21"/>
            </svg>
        </button>

        <!-- Floating Split Vertical Button -->
        <button id="split-v-btn" onclick="triggerAction('tmux-split-v')" title="Split Pane Down (Vertical)">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <rect x="3" y="3" width="18" height="18" rx="2"/>
                <line x1="3" y1="12" x2="21" y2="12"/>
            </svg>
        </button>

        <!-- Floating Mic Voice Dictation Button -->
        <button id="mic-fab-btn" onclick="toggleVoiceOverlay()" title="Open Voice Dictation Bar">
            <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/>
                <path d="M19 10v2a7 7 0 0 1-14 0v-2"/>
                <line x1="12" y1="19" x2="12" y2="22"/>
            </svg>
        </button>

        <!-- Floating ESC Key Button -->
        <button id="esc-fab-btn" onclick="sendTerminalEscapeKey(event)" title="Send ESC / Cancel Prompt">
            ESC
        </button>

        <!-- Floating Ctrl-C Interrupt Button -->
        <button id="ctrl-c-fab-btn" onclick="sendTerminalCtrlCKey(event)" title="Send Ctrl+C (Interrupt Process)">
            ^C
        </button>

        <!-- Floating Ctrl-U Clear Field Button -->
        <button id="ctrl-u-fab-btn" onclick="sendTerminalCtrlUKey(event)" title="Send Ctrl+U (Clear Input Field / Line)">
            ^U
        </button>

        <!-- Floating Clipboard Paste (iPhone / System) FAB Button -->
        <button id="paste-fab-btn" onclick="pasteClipboardToTerminal()" title="Paste iPhone Clipboard Text to Terminal">
            <svg viewBox="0 0 24 24" style="width: 22px; height: 22px; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round;"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg>
        </button>

        <!-- Floating Image Clipboard Paste Button -->
        <button id="image-fab-btn" onclick="document.getElementById('image-clipboard-picker').click()" title="Paste iOS Screenshot / Image to Terminal">
            <svg viewBox="0 0 24 24" style="width: 24px; height: 24px; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round;"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
        </button>
        <input type="file" id="image-clipboard-picker" accept="image/*" style="display: none;" onchange="handleImageFileSelect(event)">

        <!-- Floating Side-by-Side Zoom Arrow Buttons -->
        <div id="zoom-btn-pair">
            <button class="zoom-arrow-btn" onclick="triggerAction('cmd:\x1f')" title="Zoom Out / Smaller (Ctrl + -)">
                <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
                    <circle cx="11" cy="11" r="8"/>
                    <line x1="21" y1="21" x2="16.65" y2="16.65"/>
                    <line x1="8" y1="11" x2="14" y2="11"/>
                </svg>
            </button>
            <button class="zoom-arrow-btn" onclick="triggerAction('cmd:\x1d')" title="Zoom In / Larger (Ctrl + =)">
                <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
                    <circle cx="11" cy="11" r="8"/>
                    <line x1="21" y1="21" x2="16.65" y2="16.65"/>
                    <line x1="11" y1="8" x2="11" y2="14"/>
                    <line x1="8" y1="11" x2="14" y2="11"/>
                </svg>
            </button>
        </div>
    </div>

    <!-- Background Overlay -->
    <div id="overlay" onclick="closeSidebar()"></div>

    <!-- Sidebar Drawer -->
    <div id="sidebar">
        <div class="sidebar-header">
            <span class="sidebar-title"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8; width: 18px; height: 18px;"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg> SysControl OS</span>
            <div style="display: flex; align-items: center; gap: 6px;">
                <button class="top-handle-btn" onclick="window.location.href='/?t=' + Date.now()" title="Hard Reload PWA & Clear Cache" style="padding: 2px 6px; font-size: 10px; color: #38bdf8; border-color: #38bdf8;">↻ Reload</button>
                <button class="close-btn" onclick="closeSidebar()">✕</button>
            </div>
        </div>

        <!-- Live Git Status & Untracked Files Telemetry Card -->
        <div class="sidebar-git-card">
            <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 6px;">
                <span style="font-size: 11px; font-weight: 800; color: #38bdf8; text-transform: uppercase; letter-spacing: 0.5px; display: flex; align-items: center; gap: 4px;">
                    <svg class="menu-icon" viewBox="0 0 24 24" style="color: #4ade80; width: 14px; height: 14px;"><line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" y1="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg>
                    Git: <span id="sidebar-git-branch" style="color: #4ade80; font-family: monospace;">main</span>
                </span>
                <button class="top-handle-btn" onclick="updateSidebarGitStatus();" style="padding: 1px 6px; font-size: 10px;">↻ Sync</button>
            </div>
            
            <div style="display: flex; gap: 4px; margin-bottom: 6px; flex-wrap: wrap;">
                <span id="git-badge-modified" class="git-status-badge -modified"><span class="status-dot -idle"></span> 0 Mod</span>
                <span id="git-badge-untracked" class="git-status-badge -untracked"><span class="status-dot -danger"></span> 0 Untracked</span>
                <span id="git-badge-staged" class="git-status-badge -staged"><span class="status-dot -active"></span> 0 Staged</span>
            </div>

            <!-- Recent Untracked / Modified File Changes List -->
            <div id="sidebar-git-files-list" style="display: flex; flex-direction: column; gap: 4px; max-height: 110px; overflow-y: auto;">
                <div style="font-size: 10px; color: #94a3b8; font-style: italic;">Syncing repo status...</div>
            </div>
        </div>

        <!-- Active Projects & Directories Card (1-Tap Launch & Pinned Workspaces) -->
        <div class="sidebar-project-card">
            <div style="font-size: 11px; font-weight: 800; color: #c084fc; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; display: flex; align-items: center; justify-content: space-between;">
                <span style="display: flex; align-items: center; gap: 4px;">
                    <svg class="menu-icon" viewBox="0 0 24 24" style="color: #c084fc; width: 14px; height: 14px;"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>
                    Active Projects (1-Tap Switch)
                </span>
                <button class="top-handle-btn -highlight" onclick="openProjectPickerModal();" style="padding: 1px 8px; font-size: 10px;">+ Pin / Manage</button>
            </div>
            <div id="sidebar-project-pill-grid" class="project-pill-grid"></div>
        </div>

        <!-- Section 1: OS & Node Management (Popup Overlays) -->
        <div class="section-label">Projects & Fleet Controls</div>
        <div class="btn-grid">
            <button class="action-btn -highlight" onclick="openNodeViewModal()">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg> Node & Socket Session Selector
            </button>
            <button class="action-btn" onclick="forceIdleAmbient()" style="border-color: #38bdf8; color: #38bdf8;">
                <svg class="menu-icon" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg> Force Ambient OLED Sleep Mode
            </button>
            <button class="action-btn -highlight" onclick="openProjectLauncherModal()">
                <svg class="menu-icon" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/><polygon points="12 10 13.5 13.5 17 14 14.5 16.5 15 20 12 18 9 20 9.5 16.5 7 14 10.5 13.5 12 10"/></svg> Smart Project Launcher & Favorites
            </button>
            <button class="action-btn" onclick="triggerAction('git-tree-tui')">
                <svg class="menu-icon" viewBox="0 0 24 24"><line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" y1="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg> Git Tree TUI Explorer
            </button>
            <button class="action-btn -highlight" onclick="triggerAction('tailnet-fleet')">
                <svg class="menu-icon" viewBox="0 0 24 24"><rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/></svg> Tailnet Fleet Dashboard
            </button>
            <button class="action-btn" onclick="triggerAction('syscontrol')">
                <svg class="menu-icon" viewBox="0 0 24 24"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg> SysControl TUI Dashboard
            </button>
            <button class="action-btn" onclick="triggerAction('fzf-menu')">
                <svg class="menu-icon" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg> Master FZF OS Menu
            </button>
            <button class="action-btn" onclick="triggerAction('fzf-tailscale')">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><circle cx="19" cy="5" r="2"/><circle cx="5" y="5" r="2"/><circle cx="19" cy="19" r="2"/><circle cx="5" y="19" r="2"/><line x1="10" y1="10" x2="6.5" y2="6.5"/><line x1="14" y1="10" x2="17.5" y2="6.5"/><line x1="10" y1="14" x2="6.5" y2="17.5"/><line x1="14" y1="14" x2="17.5" y2="17.5"/></svg> FZF Tailscale Picker
            </button>
            <button class="action-btn" onclick="triggerAction('fzf-services')">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg> FZF Systemd Controller
            </button>
            <button class="action-btn" onclick="triggerAction('fzf-history')">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg> FZF Command History
            </button>
            <button class="action-btn" onclick="triggerAction('fzf-git')">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><line x1="1.05" y1="12" x2="8" y2="12"/><line x1="16" y1="12" x2="22.95" y2="12"/></svg> FZF Git Commit Log
            </button>
            <button class="action-btn" onclick="triggerAction('fzf-ports')">
                <svg class="menu-icon" viewBox="0 0 24 24"><path d="M12 2v6"/><path d="M6 8h12"/><path d="M7 8v4a5 5 0 0 0 10 0V8"/><path d="M12 17v5"/></svg> FZF Open Network Ports
            </button>
        </div>

        <!-- Section 1.5: Dynamic Node TTY Switcher -->
        <div class="section-label"><svg class="menu-icon" viewBox="0 0 24 24"><path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9"/><path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5"/><circle cx="12" cy="12" r="2"/><path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5"/><path d="M19.1 4.9c3.9 3.9 3.9 10.3 0 14.2"/></svg> Node TTY Switcher (1-Tap Fleet Jump)</div>
        <div id="node-tty-grid" class="btn-grid-2">
            <button class="action-btn -highlight" onclick="switchNodeTTY('tp', '')"><span class="status-dot -active"></span> tp (This Host)</button>
        </div>

        <!-- Section 2: Quick System Monitoring Popups -->
        <div class="section-label">Monitoring Popups</div>
        <div class="btn-grid-2">
            <button class="action-btn" onclick="triggerAction('htop')">
                <svg class="menu-icon" viewBox="0 0 24 24"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg> htop
            </button>
            <button class="action-btn" onclick="triggerAction('docker-ps')">
                <svg class="menu-icon" viewBox="0 0 24 24"><rect x="2" y="2" width="20" height="20" rx="4"/><line x1="8" y1="6" x2="8.01" y2="6"/><line x1="12" y1="6" x2="12.01" y2="6"/><line x1="16" y1="6" x2="16.01" y2="6"/><line x1="8" y1="10" x2="8.01" y2="10"/><line x1="12" y1="10" x2="12.01" y2="10"/><line x1="16" y1="10" x2="16.01" y2="10"/></svg> Docker PS
            </button>
            <button class="action-btn" onclick="triggerAction('net-status')">
                <svg class="menu-icon" viewBox="0 0 24 24"><path d="M5 12.55a11 11 0 0 1 14.08 0"/><path d="M1.42 9a16 16 0 0 1 21.16 0"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/></svg> IP Status
            </button>
            <button class="action-btn" onclick="triggerAction('system-logs')">
                <svg class="menu-icon" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg> System Logs
            </button>
        </div>

        <!-- Section 3: tmux Workspace Window & Scroll -->
        <div class="section-label">tmux Workspace & Windows</div>
        <div class="btn-grid-2">
            <button class="action-btn -highlight" onclick="triggerAction('tmux-scroll-up')">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="16 12 12 8 8 12"/><line x1="12" y1="16" x2="12" y2="8"/></svg> Scroll Up
            </button>
            <button class="action-btn" onclick="triggerAction('tmux-scroll-down')">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="8 12 12 16 16 12"/><line x1="12" y1="8" x2="12" y2="16"/></svg> Scroll Down
            </button>
            <button class="action-btn -highlight" onclick="triggerAction('tmux-scroll-bottom')" title="Safe Jump to Live Prompt (Bottom of Buffer)">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="8 12 12 16 16 12"/><line x1="12" y1="8" x2="12" y2="16"/><line x1="6" y1="18" x2="18" y2="18"/></svg> Jump to Bottom
            </button>
            <button class="action-btn" onclick="triggerAction('tmux-scroll-cancel')">
                <svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><line x1="15" y1="9" x2="9" y2="15"/><line x1="9" y1="9" x2="15" y2="15"/></svg> Exit Scroll
            </button>
            <button class="action-btn" onclick="triggerAction('tmux-new-window')">
                <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="12" y1="8" x2="12" y2="16"/><line x1="8" y1="12" x2="16" y2="12"/></svg> New Window
            </button>
            <button class="action-btn" onclick="triggerAction('tmux-split-h')">
                <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="12" y1="3" x2="12" y2="21"/></svg> Split Right
            </button>
            <button class="action-btn" onclick="triggerAction('tmux-split-v')">
                <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="12" x2="21" y2="12"/></svg> Split Down
            </button>
            <button class="action-btn" onclick="confirmKillPane()">
                <svg class="menu-icon" viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg> Close Pane
            </button>
            <button class="action-btn" onclick="triggerAction('tmux-prev-window')">
                <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><polyline points="14 8 10 12 14 16"/></svg> Prev Window
            </button>
            <button class="action-btn" onclick="triggerAction('tmux-next-window')">
                <svg class="menu-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><polyline points="10 8 14 12 10 16"/></svg> Next Window
            </button>
        </div>

        <!-- Section 4: Expanded tmux Entry Commands & Terminal Input Drawer -->
        <div class="cmd-drawer-box">
            <div class="section-label" style="margin-top: 0;"><svg class="menu-icon" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg> tmux Commands & Entry Presets</div>
            
            <!-- Category Tabs -->
            <div class="drawer-tabs">
                <button class="drawer-tab active" onclick="filterCmdChips('all', this)">All</button>
                <button class="drawer-tab" onclick="filterCmdChips('tmux', this)">tmux</button>
                <button class="drawer-tab" onclick="filterCmdChips('pane', this)">Panes</button>
                <button class="drawer-tab" onclick="filterCmdChips('shell', this)">Shell</button>
            </div>

            <!-- Command Preset Chips Palette -->
            <div class="cmd-preset-grid" id="preset-grid">
                <!-- tmux Session & Info -->
                <button class="cmd-chip -tmux chip-cat-tmux" onclick="insertPresetCmd('tmux ls')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg> tmux ls <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('tmux ls', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -tmux chip-cat-tmux" onclick="insertPresetCmd('tmux attach')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg> attach <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('tmux attach', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -tmux chip-cat-tmux" onclick="insertPresetCmd('tmux new -s work')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg> new -s <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('tmux new -s work', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -tmux chip-cat-tmux" onclick="triggerAction('tmux-detach')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><polyline points="16 17 21 12 16 7"/><line x1="21" y1="12" x2="9" y2="12"/></svg> detach
                </button>


                <!-- tmux Pane & Layout Quick Actions -->
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-zoom')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg> Zoom Pane
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-sync-panes')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg> Sync Panes
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-next-layout')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg> Cycle Layout
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-rename-window')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg> Rename Win
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-rename-session')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><line x1="7" y1="7" x2="7.01" y2="7"/></svg> Rename Sess
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-choose-session')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg> Choose Sess
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-choose-window')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="9" y1="21" x2="9" y2="9"/></svg> Choose Win
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-swap-u')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><line x1="12" y1="19" x2="12" y2="5"/><polyline points="5 12 12 5 19 12"/></svg> Swap Up
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-swap-d')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><line x1="12" y1="5" x2="12" y2="19"/><polyline points="19 12 12 19 5 12"/></svg> Swap Down
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-break-pane')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><line x1="20" y1="4" x2="8.12" y2="15.88"/><line x1="14.47" y1="14.47" x2="20" y2="20"/><line x1="8.12" y1="8.12" x2="12" y2="12"/></svg> Break Pane
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-display-panes')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><line x1="4" y1="9" x2="20" y2="9"/><line x1="4" y1="15" x2="20" y2="15"/><line x1="10" y1="3" x2="8" y2="21"/><line x1="16" y1="3" x2="14" y2="21"/></svg> Show Nos
                </button>
                <button class="cmd-chip -pane chip-cat-pane" onclick="triggerAction('tmux-reload-config')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg> Reload Conf
                </button>

                <!-- Common Shell Commands -->
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('clear')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><path d="M12 3v3m0 12v3M3 12h3m12 0h3m-2.5-6.5l-2.1 2.1m-8.8 8.8l-2.1 2.1m0-13l2.1 2.1m8.8 8.8l2.1 2.1"/></svg> clear <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('clear', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('git status')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><line x1="6" y1="3" x2="6" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" y1="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg> git status <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('git status', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('git log --oneline -n 10')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg> git log <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('git log --oneline -n 10', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('ls -la')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg> ls -la <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('ls -la', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('btop')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg> btop <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('btop', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('df -h')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><line x1="22" y1="12" x2="2" y2="12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 1 2 2h16a2 2 0 0 1 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" y1="16" x2="6.01" y2="16"/><line x1="10" y1="16" x2="10.01" y2="16"/></svg> df -h <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('df -h', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('free -h')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><line x1="9" y1="1" x2="9" y2="4"/><line x1="15" y1="1" x2="15" y2="4"/><line x1="9" y1="20" x2="9" y2="23"/><line x1="15" y1="20" x2="15" y2="23"/><line x1="20" y1="9" x2="23" y2="9"/><line x1="20" y1="15" x2="23" y2="15"/><line x1="1" y1="9" x2="4" y2="9"/><line x1="1" y1="15" x2="4" y2="15"/></svg> free -h <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('free -h', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('docker ps')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><rect x="2" y="2" width="20" height="20" rx="4"/><line x1="8" y1="6" x2="8.01" y2="6"/><line x1="12" y1="6" x2="12.01" y2="6"/><line x1="16" y1="6" x2="16.01" y2="6"/><line x1="8" y1="10" x2="8.01" y2="10"/><line x1="12" y1="10" x2="12.01" y2="10"/><line x1="16" y1="16" x2="16.01" y2="16"/></svg> docker ps <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('docker ps', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
                <button class="cmd-chip -shell chip-cat-shell" onclick="insertPresetCmd('ip -brief addr')">
                    <svg class="chip-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg> ip addr <span class="run-icon" onclick="event.stopPropagation(); insertPresetCmd('ip -brief addr', true);" title="Execute directly"><svg class="run-icon-svg" viewBox="0 0 24 24"><polygon points="5 3 19 12 5 21 5 3"/></svg></span>
                </button>
            </div>

            <!-- Quick Terminal Keys Strip -->
            <div class="quick-keys-row">
                <button class="key-btn -danger" onclick="triggerAction('key-ctrl-c')" title="Send Ctrl+C">^C</button>
                <button class="key-btn -accent" onclick="triggerAction('key-ctrl-d')" title="Send Ctrl+D">^D</button>
                <button class="key-btn -accent" onclick="triggerAction('key-ctrl-l')" title="Send Ctrl+L">^L</button>
                <button class="key-btn" onclick="triggerAction('key-esc')" title="Send Escape">Esc</button>
                <button class="key-btn" onclick="triggerAction('key-up')" title="Send Up Arrow"><svg class="nav-icon" style="margin-right:0;" viewBox="0 0 24 24"><polyline points="18 15 12 9 6 15"/></svg></button>
                <button class="key-btn" onclick="triggerAction('key-down')" title="Send Down Arrow"><svg class="nav-icon" style="margin-right:0;" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg></button>
                <button class="key-btn -accent" onclick="sendTabCompletion()" title="Send Tab">↹</button>
                <button class="key-btn -accent" onclick="triggerAction('key-enter')" title="Send Enter"><svg class="nav-icon" style="margin-right:0;" viewBox="0 0 24 24"><polyline points="9 10 4 15 9 20"/><path d="M20 4v7a4 4 0 0 1-4 4H4"/></svg></button>
            </div>

            <!-- Recent Command History Stack -->
            <div class="recent-cmds-box">
                <div class="recent-header">
                    <span class="recent-title"><svg class="menu-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg> Recent History</span>
                    <span style="font-size: 10px; color: #64748b; cursor: pointer;" onclick="clearCmdHistory()">Clear</span>
                </div>
                <div class="recent-cmds" id="recent-cmds-list">
                    <span style="font-size: 11px; color: #64748b;">No recent commands</span>
                </div>
            </div>

            <!-- Custom Command & Dictation Input Field -->
            <div class="dictation-box">
                <div class="dictation-header">
                    <span class="section-label" style="margin: 0;"><svg class="menu-icon" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/></svg> Command Console</span>
                    <div class="dictation-actions">
                        <button class="small-btn -primary" onclick="pasteClipboardToInput('dict-input')" title="Paste Clipboard Text to Command Input"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1" ry="1"/></svg> Paste</button>
                        <button class="small-btn -primary" onclick="sendTabCompletion()" title="Auto-complete / Send Tab">↹ Tab</button>
                        <button class="small-btn" onclick="clearLastWord()" title="Clear last word">⌫ Word</button>
                        <button class="small-btn -danger" onclick="clearDictationText()" title="Clear text">✕ Clear</button>
                    </div>
                </div>
                <input 
                    type="text" 
                    id="dict-input" 
                    class="dictation-input" 
                    placeholder="Type or dictate command..." 
                    autocomplete="off" 
                    autocorrect="off" 
                    autocapitalize="none"
                    onkeypress="handleKeyPress(event)"
                >
                <div style="display: flex; gap: 8px;">
                    <button class="action-btn" style="flex: 1; justify-content: center; background: #334155; border-color: #475569;" onclick="injectDictatedCommandToTerminal()" title="Inject command to terminal cursor without Enter">
                        <svg class="btn-icon" viewBox="0 0 24 24"><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> Inject (No Enter)
                    </button>
                    <button class="action-btn -highlight" style="flex: 1; justify-content: center;" onclick="sendDictatedCommand()" title="Send & Execute command in terminal">
                        <svg class="btn-icon" viewBox="0 0 24 24"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Send to Session
                    </button>
                </div>
            </div>

            <!-- Section 4: Draft History & Device Storage Manager -->
            <div style="margin-top: 14px; padding-top: 14px; border-top: 1px solid #334155;">
                <div class="section-label" style="margin-top: 0; display: flex; justify-content: space-between; align-items: center;">
                    <span><svg class="menu-icon" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg> Saved Draft History & Storage</span>
                    <button class="small-btn -primary" onclick="exportDraftsFile()" title="Download JSON File to Device"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> Export</button>
                </div>
                
                <div style="display: flex; gap: 4px; margin-bottom: 8px;">
                    <input type="text" id="draft-search-input" class="dictation-input" placeholder="Search draft history..." style="margin-bottom: 0; padding: 6px 10px; font-size: 12px;" oninput="renderDraftHistoryMenu()">
                </div>

                <div class="drawer-tabs">
                    <button class="drawer-tab active" onclick="filterDraftHistory('all', this)">All</button>
                    <button class="drawer-tab" onclick="filterDraftHistory('drafts', this)"><svg class="nav-icon" viewBox="0 0 24 24"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg> Drafts</button>
                    <button class="drawer-tab" onclick="filterDraftHistory('sent', this)"><svg class="nav-icon" viewBox="0 0 24 24"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Sent</button>
                    <button class="drawer-tab" onclick="filterDraftHistory('pinned', this)"><svg class="nav-icon" viewBox="0 0 24 24"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg> Pinned</button>
                </div>

                <div id="draft-history-menu-list" style="max-height: 220px; overflow-y: auto; display: flex; flex-direction: column; gap: 6px;">
                    <span style="font-size: 11px; color: #64748b;">No saved drafts in history</span>
                </div>
            </div>
        </div>
    </div>

    <!-- FZF OS Suite & Quick Tools Drawer Modal -->
    <div id="fzf-suite-modal" style="display: none; position: fixed; inset: 0; background: rgba(0, 0, 0, 0.85); backdrop-filter: blur(12px); z-index: 10080; padding: 16px; overflow-y: auto; justify-content: center; align-items: center;">
        <div style="background: rgba(0, 0, 0, 0.95); border: 1.5px solid #38bdf8; border-radius: 20px; width: min(96vw, 540px); max-width: 100%; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 20px 50px rgba(0, 0, 0, 0.8); color: #f8fafc;">
            <div style="padding: 14px 18px; background: rgba(56, 189, 248, 0.15); border-bottom: 1px solid rgba(56, 189, 248, 0.2); display: flex; justify-content: space-between; align-items: center;">
                <div style="display: flex; align-items: center; gap: 8px;">
                    <span style="font-size: 16px; font-weight: 800; color: #38bdf8; display: flex; align-items: center; gap: 8px;">⚡ FZF OS Suite & Quick Tools</span>
                </div>
                <button style="background: none; border: none; color: #94a3b8; font-size: 20px; cursor: pointer;" onclick="closeFzfSuiteModal()">✕</button>
            </div>

            <div style="padding: 16px; display: flex; flex-direction: column; gap: 16px; max-height: calc(85dvh - 60px); overflow-y: auto;">
                <!-- Category 1: Files & Repos -->
                <div>
                    <div style="font-size: 11px; font-weight: 800; color: #38bdf8; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; display: flex; align-items: center; gap: 6px;">📁 Files, Repos & History</div>
                    <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;">
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start;" onclick="launchFzfTool('fzf-projects')">📂 fzf Projects & Repos</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start;" onclick="launchFzfTool('fzf-history')">📜 fzf Command History</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start;" onclick="launchFzfTool('git-tree-tui')">🌳 git-tree-tui Browser</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start;" onclick="launchFzfTool('fzf-git')">🌿 fzf Git Branches & Status</button>
                    </div>
                </div>

                <!-- Category 2: Network & Fleet -->
                <div>
                    <div style="font-size: 11px; font-weight: 800; color: #a855f7; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; display: flex; align-items: center; gap: 6px;">🌐 Network, Fleet & Ports</div>
                    <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;">
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start; border-color: rgba(168, 85, 247, 0.4);" onclick="launchFzfTool('tailnet-fleet')">🚀 Tailnet Fleet Explorer</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start; border-color: rgba(168, 85, 247, 0.4);" onclick="launchFzfTool('fzf-tailscale')">🔗 fzf Tailscale Peers</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start; border-color: rgba(168, 85, 247, 0.4);" onclick="launchFzfTool('fzf-ports')">🔌 fzf Listening Ports</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start; border-color: rgba(168, 85, 247, 0.4);" onclick="launchFzfTool('net-status')">📡 Network Interfaces</button>
                    </div>
                </div>

                <!-- Category 3: System & Monitoring -->
                <div>
                    <div style="font-size: 11px; font-weight: 800; color: #4ade80; text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 8px; display: flex; align-items: center; gap: 6px;">⚙️ System & Process Monitoring</div>
                    <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;">
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start; border-color: rgba(74, 222, 128, 0.4);" onclick="launchFzfTool('syscontrol')">🖥️ SysControl Admin TUI</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start; border-color: rgba(74, 222, 128, 0.4);" onclick="launchFzfTool('fzf-services')">⚙️ fzf Systemd Services</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start; border-color: rgba(74, 222, 128, 0.4);" onclick="launchFzfTool('htop')">📊 htop Monitor</button>
                        <button class="cmd-chip -tmux" style="padding: 10px 12px; font-size: 12px; font-weight: 700; text-align: left; justify-content: flex-start; border-color: rgba(74, 222, 128, 0.4);" onclick="launchFzfTool('docker-ps')">🐳 Docker Containers</button>
                    </div>
                </div>
            </div>

            <div style="padding: 12px 18px; background: rgba(0, 0, 0, 0.8); border-top: 1px solid rgba(56, 189, 248, 0.15); display: flex; justify-content: space-between; align-items: center;">
                <span style="font-size: 11px; color: #94a3b8;">✨ Touch ▲/▼/↵ nav bar appears automatically on tool launch</span>
                <button class="small-btn -primary" onclick="closeFzfSuiteModal()">Done</button>
            </div>
        </div>
    </div>

    <!-- Network Connection Status Diagnostic Modal -->
    <div id="network-status-modal" style="display: none; position: fixed; inset: 0; background: rgba(0, 0, 0, 0.85); backdrop-filter: blur(12px); z-index: 10085; padding: 16px; overflow-y: auto; justify-content: center; align-items: center;">
        <div style="background: rgba(0, 0, 0, 0.95); border: 1.5px solid #38bdf8; border-radius: 20px; width: min(96vw, 500px); max-width: 100%; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 20px 50px rgba(0, 0, 0, 0.8); color: #f8fafc;">
            <div style="padding: 14px 18px; background: rgba(56, 189, 248, 0.15); border-bottom: 1px solid rgba(56, 189, 248, 0.2); display: flex; justify-content: space-between; align-items: center;">
                <div style="display: flex; align-items: center; gap: 8px;">
                    <span style="font-size: 16px; font-weight: 800; color: #38bdf8; display: flex; align-items: center; gap: 8px;">📶 Network & Offline Sync Status</span>
                </div>
                <button style="background: none; border: none; color: #94a3b8; font-size: 20px; cursor: pointer;" onclick="closeNetworkStatusModal()">✕</button>
            </div>

            <div style="padding: 16px; display: flex; flex-direction: column; gap: 14px;">
                <div id="net-diag-badge-box" style="padding: 12px; border-radius: 12px; background: #000000; border: 1px solid #334155; font-size: 13px; font-weight: 700; display: flex; align-items: center; justify-content: space-between;">
                    <span id="net-diag-status-text">Status: 🟢 Online (Connected)</span>
                    <span id="net-diag-queue-text" style="font-size: 11px; color: #94a3b8;">0 Queued Drafts</span>
                </div>

                <div style="font-size: 12px; color: #94a3b8; line-height: 1.5;">
                    <p style="margin: 0 0 8px 0;">• <b>Service Worker:</b> Active Network-First caching strategy enabled.</p>
                    <p style="margin: 0 0 8px 0;">• <b>Offline Terminal Buffer:</b> Last 50 terminal output lines cached in localStorage.</p>
                    <p style="margin: 0;">• <b>Auto-Sync:</b> Drafts typed offline are queued locally and automatically synced to the server upon reconnection.</p>
                </div>

                <div style="display: flex; gap: 8px; margin-top: 6px;">
                    <button class="small-btn -primary" style="flex: 1; padding: 10px; font-weight: 700;" onclick="flushOfflineDraftQueue(); closeNetworkStatusModal();">🔄 Force Sync Drafts</button>
                    <button class="small-btn" style="padding: 10px 14px;" onclick="renderCachedOfflineTerminalBuffer(); closeNetworkStatusModal();">📺 View Cached Terminal</button>
                </div>
            </div>
        </div>
    </div>

    <script>
        function openFzfSuiteModal() {
            if (typeof triggerHaptic === 'function') triggerHaptic('modal');
            const modal = document.getElementById('fzf-suite-modal');
            if (modal) modal.style.display = 'flex';
        }

        function closeFzfSuiteModal() {
            if (typeof triggerHaptic === 'function') triggerHaptic('modal');
            const modal = document.getElementById('fzf-suite-modal');
            if (modal) modal.style.display = 'none';
        }

        function launchFzfTool(actionName) {
            if (typeof triggerHaptic === 'function') triggerHaptic('drawer');
            closeFzfSuiteModal();
            triggerAction(actionName);
            toggleFzfNavBar(true);
        }

        function openNetworkStatusModal() {
            if (typeof triggerHaptic === 'function') triggerHaptic('modal');
            const modal = document.getElementById('network-status-modal');
            if (!modal) return;
            
            const isOnline = navigator.onLine;
            const queue = getOfflineDraftQueue();
            const statusText = document.getElementById('net-diag-status-text');
            const queueText = document.getElementById('net-diag-queue-text');
            const box = document.getElementById('net-diag-badge-box');

            if (statusText) statusText.innerHTML = isOnline ? 'Status: 🟢 Online (Connected)' : 'Status: 🔴 Offline (Cached Mode)';
            if (queueText) queueText.textContent = `${queue.length} Queued Drafts`;
            if (box) box.style.borderColor = isOnline ? '#38bdf8' : '#fbbf24';

            modal.style.display = 'flex';
        }

        function closeNetworkStatusModal() {
            if (typeof triggerHaptic === 'function') triggerHaptic('modal');
            const modal = document.getElementById('network-status-modal');
            if (modal) modal.style.display = 'none';
        }

        function getOfflineDraftQueue() {
            try {
                return JSON.parse(localStorage.getItem('syscontrol_offline_queue') || '[]');
            } catch (e) {
                return [];
            }
        }

        function enqueueOfflineDraft(cmdText) {
            if (!cmdText) return;
            const queue = getOfflineDraftQueue();
            queue.push({
                text: cmdText,
                time: new Date().toISOString()
            });
            try {
                localStorage.setItem('syscontrol_offline_queue', JSON.stringify(queue));
            } catch (e) {}
            updateNetworkStatusBadgeUI();
        }

        async function flushOfflineDraftQueue() {
            const queue = getOfflineDraftQueue();
            if (!queue || queue.length === 0) return;

            try {
                const res = await fetch('/api/drafts', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(queue.map(q => q.text))
                });
                if (res.ok) {
                    localStorage.removeItem('syscontrol_offline_queue');
                    if (typeof showSwipeHUDToast === 'function') {
                        showSwipeHUDToast(`📶 Synced ${queue.length} offline drafts!`);
                    } else if (typeof showToast === 'function') {
                        showToast(`📶 Synced ${queue.length} offline drafts!`);
                    }
                    updateNetworkStatusBadgeUI();
                }
            } catch (err) {
                console.warn("Failed to sync offline draft queue:", err);
            }
        }

        let _lastPingLatency = null;
        let _pingTimer = null;

        async function pingLatencyCheck() {
            const badge = document.getElementById('network-status-badge');
            if (!badge) return;

            if (!navigator.onLine) {
                badge.innerHTML = '<span class="status-dot -idle" style="background:#f59e0b;"></span> 🔴 Offline';
                badge.className = 'top-handle-btn -highlight';
                badge.style.borderColor = '#fbbf24';
                badge.style.color = '#fbbf24';
                return;
            }

            const startTime = performance.now();
            try {
                const res = await fetch('/api/health', { cache: 'no-store' });
                if (res.ok) {
                    const latency = Math.round(performance.now() - startTime);
                    _lastPingLatency = latency;
                    const nodeName = window.activeNodeName || 'tp';
                    const queue = getOfflineDraftQueue();

                    if (queue.length > 0) {
                        badge.innerHTML = `<span class="status-dot -active"></span> Syncing (${queue.length})`;
                        badge.className = 'top-handle-btn -highlight';
                        flushOfflineDraftQueue();
                    } else {
                        let dotClass = '-active';
                        if (latency > 150) dotClass = '-idle';
                        if (latency > 400) dotClass = '-danger';
                        badge.innerHTML = `<span class="status-dot ${dotClass}"></span> ${latency}ms | ${nodeName}`;
                        badge.className = 'top-handle-btn';
                        badge.style.borderColor = '';
                        badge.style.color = '';
                    }
                } else {
                    badge.innerHTML = '<span class="status-dot -danger"></span> Error';
                }
            } catch(e) {
                badge.innerHTML = '<span class="status-dot -danger"></span> Offline';
            }
        }

        function startAdaptivePingTelemetry() {
            if (_pingTimer) clearInterval(_pingTimer);
            pingLatencyCheck();
            const intervalMs = document.hidden ? 15000 : 5000;
            _pingTimer = setInterval(pingLatencyCheck, intervalMs);
        }

        document.addEventListener('visibilitychange', startAdaptivePingTelemetry);

        function updateNetworkStatusBadgeUI() {
            pingLatencyCheck();
        }

        function handleOnlineReconnected() {
            startAdaptivePingTelemetry();
            if (typeof showSwipeHUDToast === 'function') {
                showSwipeHUDToast('📶 Connection Restored!');
            }
            flushOfflineDraftQueue();
        }

        function handleOfflineDisconnected() {
            updateNetworkStatusBadgeUI();
            if (typeof showSwipeHUDToast === 'function') {
                showSwipeHUDToast('🔴 Offline Mode Active - Caching Drafts');
            }
        }

        function cacheTerminalOutputLine(textLine) {
            if (!textLine) return;
            try {
                let cache = JSON.parse(localStorage.getItem('syscontrol_term_buffer_cache') || '[]');
                cache.push(textLine);
                if (cache.length > 50) cache = cache.slice(-50);
                localStorage.setItem('syscontrol_term_buffer_cache', JSON.stringify(cache));
            } catch (e) {}
        }

        function renderCachedOfflineTerminalBuffer() {
            try {
                const cache = JSON.parse(localStorage.getItem('syscontrol_term_buffer_cache') || '[]');
                if (!cache || cache.length === 0) {
                    alert('No cached terminal lines found.');
                    return;
                }
                const linesStr = cache.join('\n');
                alert('📡 Cached 50-Line Terminal Output (Offline Standby):\n\n' + linesStr);
            } catch (e) {
                alert('Failed to load cached terminal buffer.');
            }
        }

        if (typeof window !== 'undefined') {
            window.addEventListener('online', handleOnlineReconnected);
            window.addEventListener('offline', handleOfflineDisconnected);
            window.addEventListener('load', updateNetworkStatusBadgeUI);
        }
        // Contextual Haptic Feedback Engine
        let hapticVolume = 0.5;
        let hapticMode = 'vibrate';
        let cmdHistory = [];

        try {
            const savedVol = localStorage.getItem('syscontrol_haptic_vol');
            if (savedVol !== null) hapticVolume = parseFloat(savedVol);
            const savedMode = localStorage.getItem('syscontrol_haptic_mode');
            if (savedMode !== null) hapticMode = savedMode;
            cmdHistory = JSON.parse(localStorage.getItem('syscontrol_cmd_history') || '[]');
        } catch (e) {}

        function triggerHaptic(type = 'tap') {
            if (navigator.vibrate && hapticMode === 'vibrate') {
                try {
                    if (type === 'tap') navigator.vibrate(10);
                    else if (type === 'drawer' || type === 'modal') navigator.vibrate(25);
                    else if (type === 'danger' || type === 'alert') navigator.vibrate([15, 30, 15]);
                } catch (e) {}
            }
        }

        function updateHapticCompatBadge() {
            const badge = document.getElementById('haptic-compat-info-badge');
            if (!badge) return;

            const hasVibrate = !!(navigator && navigator.vibrate);
            if (hasVibrate) {
                badge.style.borderColor = '#38bdf8';
                badge.style.color = '#38bdf8';
                badge.innerHTML = '🟢 <b>Full Hardware Support:</b> Physical motor vibration active.';
            } else {
                badge.style.borderColor = '#fbbf24';
                badge.style.color = '#fbbf24';
                badge.innerHTML = 'ℹ️ <b>iOS Safari Policy:</b> Physical motor vibration is restricted by iOS.';
            }
        }

        function openHapticTestModal() {
            triggerHaptic('modal');
            const modal = document.getElementById('haptic-test-modal');
            if (!modal) return;

            const volRange = document.getElementById('haptic-volume-range');
            const volLabel = document.getElementById('haptic-vol-label');
            if (volRange) volRange.value = hapticVolume;
            if (volLabel) volLabel.textContent = Math.round(hapticVolume * 100) + '%';
            updateHapticModeButtonsUI();
            updateHapticCompatBadge();

            modal.style.display = 'flex';
        }

        function closeHapticTestModal() {
            triggerHaptic('modal');
            const modal = document.getElementById('haptic-test-modal');
            if (modal) modal.style.display = 'none';
        }


        // --- Touch Gesture Telemetry & Python API Test Panel Engine ---
        window.gtAutoTelemetry = true;
        let activeGestureTestTab = 'sandbox';

        function openGestureApiTestModal() {
            if (typeof triggerHaptic === 'function') triggerHaptic('modal');
            const modal = document.getElementById('gesture-api-test-modal');
            if (!modal) return;
            modal.style.display = 'flex';
            switchGestureTestTab(activeGestureTestTab || 'sandbox');
            pingPythonApiHealth();
            bindSandboxTouchEvents();
        }

        function closeGestureApiTestModal() {
            if (typeof triggerHaptic === 'function') triggerHaptic('modal');
            const modal = document.getElementById('gesture-api-test-modal');
            if (modal) modal.style.display = 'none';
        }

        function switchGestureTestTab(tabName) {
            activeGestureTestTab = tabName;
            ['sandbox', 'api', 'logs'].forEach(t => {
                const btn = document.getElementById('gt-tab-' + t);
                const cnt = document.getElementById('gt-content-' + t);
                if (btn) {
                    btn.className = (t === tabName) ? 'small-btn -primary' : 'small-btn';
                }
                if (cnt) {
                    cnt.style.display = (t === tabName) ? 'block' : 'none';
                }
            });
        }

        async function pingPythonApiHealth() {
            const statusBadge = document.getElementById('api-status-badge');
            const latencyBadge = document.getElementById('api-latency-badge');
            const modeBadge = document.getElementById('gesture-mode-badge');
            
            if (modeBadge) {
                const curMode = (window.gestureModeSetting || 'session').toUpperCase();
                modeBadge.textContent = `Mode: ${curMode}`;
            }

            const startTime = performance.now();
            try {
                const res = await fetch('/api/gesture/test?socket=' + encodeURIComponent(window.currentTmuxSocket || 'default'), { cache: 'no-store' });
                const duration = Math.round(performance.now() - startTime);
                if (res.ok) {
                    const data = await res.json();
                    if (statusBadge) {
                        statusBadge.style.color = '#4ade80';
                        statusBadge.style.background = 'rgba(74,222,128,0.1)';
                        statusBadge.textContent = '● API: OK (200)';
                    }
                    if (latencyBadge) latencyBadge.textContent = `⏱ Latency: ${duration}ms`;
                    logGestureApiEvent('API_RES', `GET /api/gesture/test -> 200 OK (${duration}ms)`, data);
                } else {
                    if (statusBadge) {
                        statusBadge.style.color = '#f87171';
                        statusBadge.style.background = 'rgba(248,113,113,0.1)';
                        statusBadge.textContent = `● API Error (${res.status})`;
                    }
                }
            } catch (err) {
                if (statusBadge) {
                    statusBadge.style.color = '#f87171';
                    statusBadge.style.background = 'rgba(248,113,113,0.1)';
                    statusBadge.textContent = '● API: Connection Failed';
                }
                logGestureApiEvent('ERR', `Python API ping failed: ${err.message}`);
            }
        }

        async function testPythonApiEndpoint(endpoint, method, bodyObj) {
            if (typeof triggerHaptic === 'function') triggerHaptic('tap');
            const startTime = performance.now();
            logGestureApiEvent('API_REQ', `${method} ${endpoint}`, bodyObj || null);
            
            try {
                const options = {
                    method: method || 'GET',
                    headers: { 'Content-Type': 'application/json' }
                };
                if (bodyObj && method !== 'GET') {
                    options.body = JSON.stringify(bodyObj);
                }
                const res = await fetch(endpoint, options);
                const duration = Math.round(performance.now() - startTime);
                let responseData;
                try { responseData = await res.json(); } catch(e) { responseData = await res.text(); }
                
                const latencyBadge = document.getElementById('api-latency-badge');
                if (latencyBadge) latencyBadge.textContent = `⏱ Latency: ${duration}ms`;

                logGestureApiEvent('API_RES', `${method} ${endpoint} -> ${res.status} (${duration}ms)`, responseData);
                if (typeof window.showSwipeHUDToast === 'function') {
                    window.showSwipeHUDToast(`API [${res.status}]: ${endpoint} (${duration}ms)`);
                }
            } catch (err) {
                logGestureApiEvent('ERR', `${method} ${endpoint} failed: ${err.message}`);
            }
        }

        async function executeCustomApiRequest() {
            const methodSelect = document.getElementById('gt-custom-method');
            const urlInput = document.getElementById('gt-custom-url');
            const bodyInput = document.getElementById('gt-custom-body');

            const method = methodSelect ? methodSelect.value : 'POST';
            const endpoint = urlInput ? urlInput.value.trim() : '/api/gesture/test';
            let bodyObj = null;

            if (method !== 'GET' && bodyInput && bodyInput.value.trim()) {
                try {
                    bodyObj = JSON.parse(bodyInput.value.trim());
                } catch (e) {
                    alert('Invalid JSON syntax in custom payload body: ' + e.message);
                    return;
                }
            }
            await testPythonApiEndpoint(endpoint, method, bodyObj);
        }

        async function sendGestureTestTelemetry(gesturePacket) {
            if (!window.gtAutoTelemetry) return;
            try {
                const payload = {
                    gesture: gesturePacket.type || 'unknown',
                    deltaX: gesturePacket.deltaX || 0,
                    deltaY: gesturePacket.deltaY || 0,
                    velocityX: gesturePacket.velocityX || 0,
                    velocityY: gesturePacket.velocityY || 0,
                    fingers: gesturePacket.fingers || 1,
                    edgeSwipe: !!gesturePacket.isEdge,
                    pinchScale: gesturePacket.pinchScale || 1.0,
                    mode: window.gestureModeSetting || 'session',
                    socket: window.currentTmuxSocket || 'default',
                    timestamp: Date.now()
                };
                logGestureApiEvent('GESTURE', `Telemetry packet sent to Python API: ${payload.gesture}`, payload);
                await fetch('/api/gesture/test', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
            } catch (err) {}
        }

        function logGestureApiEvent(category, message, details) {
            const consoleEl = document.getElementById('gesture-api-console-log');
            if (!consoleEl) return;
            const timeStr = new Date().toLocaleTimeString();
            let detailsStr = '';
            if (details) {
                try {
                    detailsStr = '\n' + JSON.stringify(details, null, 2);
                } catch (e) {
                    detailsStr = '\n' + String(details);
                }
            }
            const logLine = `[${timeStr}] [${category}] ${message}${detailsStr}\n`;
            consoleEl.textContent += logLine;
            consoleEl.scrollTop = consoleEl.scrollHeight;
        }

        function clearGestureApiLogs() {
            const consoleEl = document.getElementById('gesture-api-console-log');
            if (consoleEl) consoleEl.textContent = '[SYSTEM] Console cleared.\n';
        }

        function copyGestureApiLogs() {
            const consoleEl = document.getElementById('gesture-api-console-log');
            if (consoleEl && consoleEl.textContent) {
                navigator.clipboard.writeText(consoleEl.textContent).then(() => {
                    if (typeof showSwipeHUDToast === 'function') showSwipeHUDToast('📋 Log copied to clipboard');
                });
            }
        }

        let sandboxBound = false;
        function bindSandboxTouchEvents() {
            const pad = document.getElementById('gesture-sandbox-pad');
            if (!pad || sandboxBound) return;
            sandboxBound = true;

            let sbStartX = 0, sbStartY = 0, sbStartTime = 0;
            let sbPinchDist = 0;

            const dot = document.getElementById('sandbox-target-dot');
            const toast = document.getElementById('sandbox-gesture-toast');
            const typeEl = document.getElementById('sb-readout-type');
            const deltaEl = document.getElementById('sb-readout-delta');
            const speedEl = document.getElementById('sb-readout-speed');
            const extraEl = document.getElementById('sb-readout-extra');

            function showPadToast(text) {
                if (!toast) return;
                toast.textContent = text;
                toast.style.display = 'block';
            }

            pad.addEventListener('touchstart', (e) => {
                e.preventDefault();
                sbStartTime = Date.now();
                const rect = pad.getBoundingClientRect();
                
                if (e.touches.length === 1) {
                    const t = e.touches[0];
                    sbStartX = t.clientX;
                    sbStartY = t.clientY;
                    if (dot) {
                        dot.style.left = (t.clientX - rect.left) + 'px';
                        dot.style.top = (t.clientY - rect.top) + 'px';
                        dot.style.display = 'block';
                    }
                    const isEdge = (t.clientX - rect.left < 25 || rect.right - t.clientX < 25);
                    if (typeEl) typeEl.textContent = 'TOUCH_START';
                    if (deltaEl) deltaEl.textContent = '0px, 0px';
                    if (speedEl) speedEl.textContent = `0 px/ms | 1f`;
                    if (extraEl) extraEl.textContent = isEdge ? 'EDGE: YES' : 'EDGE: NO';
                } else if (e.touches.length === 2) {
                    const t1 = e.touches[0], t2 = e.touches[1];
                    sbPinchDist = Math.hypot(t2.clientX - t1.clientX, t2.clientY - t1.clientY);
                    if (typeEl) typeEl.textContent = 'PINCH_START';
                    if (speedEl) speedEl.textContent = `0 px/ms | 2f`;
                    showPadToast('🔍 2-FINGER PINCH');
                }
            }, { passive: false });

            pad.addEventListener('touchmove', (e) => {
                e.preventDefault();
                const rect = pad.getBoundingClientRect();
                const duration = Date.now() - sbStartTime || 1;

                if (e.touches.length === 1) {
                    const t = e.touches[0];
                    const dX = Math.round(t.clientX - sbStartX);
                    const dY = Math.round(t.clientY - sbStartY);
                    const dist = Math.hypot(dX, dY);
                    const speed = (dist / duration).toFixed(2);

                    if (dot) {
                        dot.style.left = (t.clientX - rect.left) + 'px';
                        dot.style.top = (t.clientY - rect.top) + 'px';
                    }

                    if (typeEl) typeEl.textContent = dist > 20 ? (Math.abs(dX) > Math.abs(dY) ? (dX > 0 ? 'SWIPE_RIGHT' : 'SWIPE_LEFT') : (dY > 0 ? 'SWIPE_DOWN' : 'SWIPE_UP')) : 'DRAG';
                    if (deltaEl) deltaEl.textContent = `${dX}px, ${dY}px`;
                    if (speedEl) speedEl.textContent = `${speed} px/ms | 1f`;
                } else if (e.touches.length === 2) {
                    const t1 = e.touches[0], t2 = e.touches[1];
                    const newDist = Math.hypot(t2.clientX - t1.clientX, t2.clientY - t1.clientY);
                    const scale = sbPinchDist > 0 ? (newDist / sbPinchDist).toFixed(2) : '1.0';
                    if (typeEl) typeEl.textContent = 'PINCHING';
                    if (extraEl) extraEl.textContent = `PINCH: ${scale}x`;
                    showPadToast(`🔍 PINCH ZOOM: ${scale}x`);
                }
            }, { passive: false });

            pad.addEventListener('touchend', (e) => {
                const duration = Date.now() - sbStartTime;
                if (dot) dot.style.display = 'none';

                if (e.changedTouches && e.changedTouches.length > 0) {
                    const t = e.changedTouches[0];
                    const dX = Math.round(t.clientX - sbStartX);
                    const dY = Math.round(t.clientY - sbStartY);
                    const absX = Math.abs(dX), absY = Math.abs(dY);
                    const dist = Math.hypot(dX, dY);

                    let detectedGesture = 'TAP';
                    if (dist < 10 && duration < 300) {
                        detectedGesture = 'TAP';
                        showPadToast('⚡ TAP DETECTED');
                    } else if (dist < 15 && duration >= 350) {
                        detectedGesture = 'LONG_PRESS';
                        showPadToast('📐 LONG PRESS DETECTED');
                    } else if (absX > absY && absX > 30) {
                        detectedGesture = dX > 0 ? 'SWIPE_RIGHT' : 'SWIPE_LEFT';
                        showPadToast(dX > 0 ? '▶ SWIPE RIGHT' : '◀ SWIPE LEFT');
                    } else if (absY > absX && absY > 30) {
                        detectedGesture = dY > 0 ? 'SWIPE_DOWN' : 'SWIPE_UP';
                        showPadToast(dY > 0 ? '▼ SWIPE DOWN' : '▲ SWIPE UP');
                    }

                    if (typeEl) typeEl.textContent = detectedGesture;
                    
                    const telemetryPacket = {
                        type: detectedGesture,
                        deltaX: dX,
                        deltaY: dY,
                        velocityX: parseFloat((dX / (duration || 1)).toFixed(2)),
                        velocityY: parseFloat((dY / (duration || 1)).toFixed(2)),
                        fingers: e.touches.length + 1,
                        isEdge: (sbStartX - pad.getBoundingClientRect().left < 25)
                    };
                    sendGestureTestTelemetry(telemetryPacket);
                }
            }, { passive: true });
        }

        function setHapticMode(mode) {
            hapticMode = mode;
            try { localStorage.setItem('syscontrol_haptic_mode', mode); } catch (e) {}
            updateHapticModeButtonsUI();
            triggerHaptic('tap');
        }

        function updateHapticModeButtonsUI() {
            ['vibrate', 'none'].forEach(m => {
                const btn = document.getElementById('hm-btn-' + m);
                if (btn) {
                    if (hapticMode === m) {
                        btn.className = m === 'none' ? 'small-btn -danger' : 'small-btn -primary';
                    } else {
                        btn.className = 'small-btn';
                    }
                }
            });
        }

        function testPhysicalVibrateOnly() {
            if (navigator.vibrate) {
                try {
                    navigator.vibrate([20, 50, 20]);
                    alert('Triggered physical vibration: [20ms, 50ms pause, 20ms]');
                } catch (e) {
                    alert('navigator.vibrate call failed: ' + e);
                }
            } else {
                alert('navigator.vibrate is NOT supported by this browser (e.g. iOS Safari).');
            }
        }

        function saveToCmdHistory(cmdText) {
            if (!cmdText) return;
            cmdText = cmdText.trim();
            cmdHistory = cmdHistory.filter(c => c !== cmdText);
            cmdHistory.unshift(cmdText);
            if (cmdHistory.length > 8) cmdHistory.pop();
            try {
                localStorage.setItem('syscontrol_cmd_history', JSON.stringify(cmdHistory));
            } catch (e) {}
            renderRecentCmds();
        }

        function renderRecentCmds() {
            const container = document.getElementById('recent-cmds-list');
            if (!container) return;
            if (cmdHistory.length === 0) {
                container.innerHTML = '<span style="font-size: 11px; color: #64748b;">No recent commands</span>';
                return;
            }
            container.innerHTML = cmdHistory.map(cmd => 
                `<span class="recent-chip" onclick="insertPresetCmd('${cmd.replace(/'/g, "\\'")}', false)">${escapeHtml(cmd)}</span>`
            ).join('');
        }

        function clearCmdHistory() {
            cmdHistory = [];
            try { localStorage.removeItem('syscontrol_cmd_history'); } catch(e){}
            renderRecentCmds();
        }

        function escapeHtml(text) {
            return text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
        }

        function insertPresetCmd(cmdText, autoExecute = false) {
            const dictInput = document.getElementById('dict-input');
            const topInput = document.getElementById('top-buffer-input');

            if (autoExecute) {
                saveToCmdHistory(cmdText);
                sendTextToTerminal(cmdText, true);
                if (dictInput) dictInput.value = '';
                if (topInput) topInput.value = '';
                toggleTopBufferOverlay(false);
                toggleVoiceOverlay(false);
                closeSidebar();
                if (typeof refocusTerminalCanvas === 'function') refocusTerminalCanvas();
            } else {
                sendTextToTerminal(cmdText, false);
                if (dictInput) dictInput.value = cmdText;
                if (topInput) topInput.value = cmdText;
            }
        }

        function filterCmdChips(category, tabElem) {
            if (tabElem) {
                document.querySelectorAll('.drawer-tab').forEach(t => t.classList.remove('active'));
                tabElem.classList.add('active');
            }
            const chips = document.querySelectorAll('#preset-grid .cmd-chip');
            chips.forEach(chip => {
                if (category === 'all') {
                    chip.style.display = 'inline-flex';
                } else if (chip.classList.contains('chip-cat-' + category)) {
                    chip.style.display = 'inline-flex';
                } else {
                    chip.style.display = 'none';
                }
            });
        }

        // Global Gesture Nav & Session HUD State
        window.isSwipeNavEnabled = localStorage.getItem('syscontrol_swipe_nav_enabled') !== 'false';
        window.gestureModeSetting = localStorage.getItem('syscontrol_gesture_mode') || 'session';

        window.showSwipeHUDToast = function(message) {
            const hud = document.getElementById('swipe-nav-hud');
            const text = document.getElementById('swipe-nav-hud-text');
            if (!hud || !text) return;

            text.textContent = message;
            hud.style.opacity = '1';
            hud.style.transform = 'translateX(-50%) translateY(0)';

            if (window._swipeHudTimer) clearTimeout(window._swipeHudTimer);
            window._swipeHudTimer = setTimeout(() => {
                hud.style.opacity = '0';
                hud.style.transform = 'translateX(-50%) translateY(-20px)';
            }, 1200);
        };

        // --- Dual Storage & Server Disk Sync Engine ---
        let savedDrafts = [];
        let dbInstance = null;
        let activeDraftCategory = 'all';

        try {
            savedDrafts = JSON.parse(localStorage.getItem('syscontrol_unsent_drafts') || '[]');
        } catch (e) {}

        // Initialize IndexedDB for PWA offline durability
        function initDraftsDB() {
            return new Promise((resolve) => {
                if (!window.indexedDB) return resolve(null);
                const req = indexedDB.open('SysControlPWA_DB', 1);
                req.onupgradeneeded = (e) => {
                    const db = e.target.result;
                    if (!db.objectStoreNames.contains('drafts_store')) {
                        db.createObjectStore('drafts_store', { keyPath: 'id' });
                    }
                };
                req.onsuccess = (e) => {
                    dbInstance = e.target.result;
                    resolve(dbInstance);
                };
                req.onerror = () => resolve(null);
            });
        }

        async function syncDraftsWithDisk() {
            await initDraftsDB();
            try {
                // Fetch on-device file storage from backend server
                const res = await fetch('/api/drafts');
                if (res.ok) {
                    const serverDrafts = await res.json();
                    if (Array.isArray(serverDrafts) && serverDrafts.length > 0) {
                        const map = new Map();
                        savedDrafts.forEach(d => {
                            if (d && d.text) {
                                d.id = d.id || (Date.now() + Math.floor(Math.random() * 1000));
                                map.set(d.id, d);
                            }
                        });
                        serverDrafts.forEach(d => {
                            if (d && d.text) {
                                d.id = d.id || (Date.now() + Math.floor(Math.random() * 1000));
                                if (!map.has(d.id)) {
                                    map.set(d.id, d);
                                }
                            }
                        });
                        savedDrafts = Array.from(map.values()).sort((a, b) => (b.id || 0) - (a.id || 0));
                    }
                }
            } catch (e) {}

            saveDraftsToAllStorage();
            renderSavedDrafts();
            renderDraftHistoryMenu();
        }

        function saveDraftsToAllStorage() {
            try {
                localStorage.setItem('syscontrol_unsent_drafts', JSON.stringify(savedDrafts));
            } catch (e) {}

            if (dbInstance) {
                try {
                    const tx = dbInstance.transaction('drafts_store', 'readwrite');
                    const store = tx.objectStore('drafts_store');
                    store.clear();
                    savedDrafts.forEach(d => store.put(d));
                } catch(e) {}
            }

            try {
                fetch('/api/drafts', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(savedDrafts)
                }).catch(() => {});
            } catch (e) {}
        }

        function captureBufferEntry(source, text, status = 'draft') {
            if (!text || text.trim().length < 1) return;
            text = text.trim();
            
            const existingIdx = savedDrafts.findIndex(d => d.text === text);
            let item;
            if (existingIdx !== -1) {
                item = savedDrafts.splice(existingIdx, 1)[0];
                item.status = status;
                item.time = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
            } else {
                item = {
                    id: Date.now() + Math.floor(Math.random() * 1000),
                    text: text,
                    source: source || 'top',
                    status: status,
                    pinned: false,
                    time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
                    date: new Date().toLocaleDateString()
                };
            }
            savedDrafts.unshift(item);
            if (savedDrafts.length > 100) savedDrafts.pop();

            saveDraftsToAllStorage();
            renderSavedDrafts();
            renderDraftHistoryMenu();
        }

        function captureUnsentDraft(source, text) {
            captureBufferEntry(source, text, 'draft');
        }

        function togglePinDraft(id) {
            const draft = savedDrafts.find(d => d.id === id);
            if (draft) {
                draft.pinned = !draft.pinned;
                saveDraftsToAllStorage();
                renderSavedDrafts();
                renderDraftHistoryMenu();
            }
        }

        function removeDraft(textOrId) {
            savedDrafts = savedDrafts.filter(d => d.text !== textOrId && d.id !== textOrId);
            saveDraftsToAllStorage();
            renderSavedDrafts();
            renderDraftHistoryMenu();
        }

        function clearSavedDrafts() {
            if (confirm("Clear all saved drafts and history from device storage?")) {
                savedDrafts = [];
                saveDraftsToAllStorage();
                renderSavedDrafts();
                renderDraftHistoryMenu();
            }
        }

        function exportDraftsFile() {
            window.location.href = "/api/drafts/export";
        }

        function filterDraftHistory(cat, tabElem) {
            activeDraftCategory = cat;
            if (tabElem) {
                tabElem.closest('.drawer-tabs').querySelectorAll('.drawer-tab').forEach(t => t.classList.remove('active'));
                tabElem.classList.add('active');
            }
            renderDraftHistoryMenu();
        }

        function renderDraftHistoryMenu() {
            const list = document.getElementById('draft-history-menu-list');
            if (!list) return;

            const searchVal = (document.getElementById('draft-search-input')?.value || '').toLowerCase();
            let filtered = savedDrafts.filter(d => {
                if (searchVal && !d.text.toLowerCase().includes(searchVal)) return false;
                if (activeDraftCategory === 'pinned') return d.pinned;
                if (activeDraftCategory === 'sent') return d.status === 'sent';
                if (activeDraftCategory === 'drafts') return d.status !== 'sent';
                if (activeDraftCategory === 'voice') return d.source === 'voice';
                if (activeDraftCategory === 'top') return d.source === 'top';
                return true;
            });

            if (filtered.length === 0) {
                list.innerHTML = '<span style="font-size: 11px; color: #64748b; padding: 6px 0;">No matching drafts or history</span>';
                return;
            }

            list.innerHTML = filtered.map(d => {
                const srcLabel = d.source === 'voice' ? '<svg class="nav-icon" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/></svg> Voice' : d.source === 'top' ? '<svg class="nav-icon" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><line x1="6" y1="8" x2="6" y2="8.01"/><line x1="10" y1="8" x2="10" y2="8.01"/><line x1="14" y1="8" x2="14" y2="8.01"/><line x1="18" y1="8" x2="18" y2="8.01"/><line x1="6" y1="12" x2="6" y2="12.01"/><line x1="10" y1="12" x2="10" y2="12.01"/><line x1="14" y1="12" x2="14" y2="12.01"/><line x1="18" y1="12" x2="18" y2="12.01"/><line x1="8" y1="16" x2="16" y2="16"/></svg> Key' : '<svg class="nav-icon" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg> Console';
                const statusBadge = d.status === 'sent' ? '<span style="background:rgba(34,197,94,0.2); color:#86efac; border:1px solid #22c55e; border-radius:4px; padding:1px 4px; font-size:9px; display:inline-flex; align-items:center; gap:2px;"><svg class="run-icon-svg" viewBox="0 0 24 24" style="width:8px; height:8px;"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Sent</span>' : '<span style="background:rgba(251,191,36,0.2); color:#fde047; border:1px solid #f59e0b; border-radius:4px; padding:1px 4px; font-size:9px; display:inline-flex; align-items:center; gap:2px;"><svg class="run-icon-svg" viewBox="0 0 24 24" style="width:8px; height:8px;"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg> Draft</span>';
                const starIcon = d.pinned ? '<svg class="nav-icon" viewBox="0 0 24 24" style="color:#f59e0b; fill:#f59e0b; width:13px; height:13px; margin:0;"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>' : '<svg class="nav-icon" viewBox="0 0 24 24" style="color:#94a3b8; width:13px; height:13px; margin:0;"><polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2"/></svg>';
                const escapedText = d.text.replace(/'/g, "\\'");
                return `
                    <div style="background: #000000; border: 1px solid ${d.pinned ? '#f59e0b' : '#334155'}; border-radius: 8px; padding: 8px 10px;">
                        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                            <div style="display: flex; gap: 6px; align-items: center;">
                                <span style="font-size: 10px; color: #94a3b8; font-weight: bold;">${srcLabel} • ${d.time || ''}</span>
                                ${statusBadge}
                            </div>
                            <div style="display: flex; gap: 6px; align-items: center;">
                                <span style="font-size: 14px; cursor: pointer;" onclick="togglePinDraft(${d.id})" title="Pin draft">${starIcon}</span>
                                <span style="font-size: 12px; color: #ef4444; cursor: pointer;" onclick="removeDraft(${d.id})" title="Delete draft">✕</span>
                            </div>
                        </div>
                        <div style="font-family: monospace; font-size: 12px; color: #f8fafc; word-break: break-all; margin-bottom: 6px;">${escapeHtml(d.text)}</div>
                        <div style="display: flex; gap: 6px; justify-content: flex-end;">
                            <button class="small-btn" onclick="injectDraft('${escapedText}', '${d.source}')"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> Restore</button>
                            <button class="small-btn -primary" onclick="executeDraft('${escapedText}')"><svg class="run-icon-svg" viewBox="0 0 24 24" style="margin-right:3px;"><polygon points="5 3 19 12 5 21 5 3"/></svg> Execute</button>
                        </div>
                    </div>
                `;
            }).join('');
        }

        function renderSavedDrafts() {
            const containers = ['top-drafts-list', 'voice-drafts-list'];
            const activeDrafts = savedDrafts.filter(d => d.status !== 'sent');

            containers.forEach(id => {
                const elem = document.getElementById(id);
                const parentBox = elem ? elem.closest('.drafts-box') : null;
                if (!elem) return;

                if (activeDrafts.length === 0) {
                    if (parentBox) parentBox.style.display = 'none';
                    elem.innerHTML = '';
                    return;
                }

                if (parentBox) parentBox.style.display = 'block';

                elem.innerHTML = activeDrafts.map(d => {
                    const srcLabel = d.source === 'voice' ? '<svg class="chip-icon" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/></svg>' : d.source === 'top' ? '<svg class="chip-icon" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><line x1="6" y1="8" x2="6" y2="8.01"/><line x1="10" y1="8" x2="10" y2="8.01"/><line x1="14" y1="8" x2="14" y2="8.01"/><line x1="18" y1="8" x2="18" y2="8.01"/><line x1="6" y1="12" x2="6" y2="12.01"/><line x1="10" y1="12" x2="10" y2="12.01"/><line x1="14" y1="12" x2="14" y2="12.01"/><line x1="18" y1="12" x2="18" y2="12.01"/><line x1="8" y1="16" x2="16" y2="16"/></svg>' : '<svg class="chip-icon" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>';
                    const safeText = escapeHtml(d.text);
                    const escapedCmd = d.text.replace(/'/g, "\\'");
                    return `<span class="draft-chip" title="Source: ${d.source} (${d.time})" onclick="injectDraft('${escapedCmd}', '${d.source}')">
                        ${srcLabel} ${safeText}
                        <span class="draft-send-btn" onclick="event.stopPropagation(); executeDraft('${escapedCmd}');" title="Inject & Send directly"><svg class="run-icon-svg" viewBox="0 0 24 24" style="margin-right:2px;"><polygon points="5 3 19 12 5 21 5 3"/></svg> Send</span>
                    </span>`;
                }).join('');
            });
        }

        function injectDraft(text, source) {
            const topInput = document.getElementById('top-buffer-input');
            const voiceInput = document.getElementById('voice-dict-input');
            const dictInput = document.getElementById('dict-input');

            if (topInput) topInput.value = text;
            if (voiceInput) voiceInput.value = text;
            if (dictInput) dictInput.value = text;
            liveInputBuffer = text;
            if (typeof updateLiveBufferUI === 'function') updateLiveBufferUI();

            if (source === 'voice') {
                toggleVoiceOverlay(true);
                if (voiceInput) {
                    voiceInput.focus();
                    try { voiceInput.setSelectionRange(text.length, text.length); } catch(e){}
                }
            } else if (source === 'drawer' || source === 'console' || source === 'dictation') {
                toggleBottomOptionsDrawer(true);
                if (dictInput) {
                    dictInput.focus();
                    try { dictInput.setSelectionRange(text.length, text.length); } catch(e){}
                }
            } else {
                toggleTopBufferOverlay(true);
                if (topInput) {
                    topInput.focus();
                    try { topInput.setSelectionRange(text.length, text.length); } catch(e){}
                }
            }
        }

        async function executeDraft(text) {
            captureBufferEntry('top', text, 'sent');
            saveToCmdHistory(text);
            await triggerAction('cmd:' + text);

            const topInput = document.getElementById('top-buffer-input');
            const voiceInput = document.getElementById('voice-dict-input');
            const dictInput = document.getElementById('dict-input');
            if (topInput) topInput.value = '';
            if (voiceInput) voiceInput.value = '';
            if (dictInput) dictInput.value = '';
            liveInputBuffer = '';
            updateLiveBufferUI();

            toggleTopBufferOverlay(false);
            toggleVoiceOverlay(false);
        }

        function setupDraftAutosave() {
            const inputs = [
                { elem: document.getElementById('top-buffer-input'), source: 'top' },
                { elem: document.getElementById('voice-dict-input'), source: 'voice' },
                { elem: document.getElementById('dict-input'), source: 'drawer' }
            ];

            inputs.forEach(({ elem, source }) => {
                if (!elem) return;
                elem.addEventListener('blur', () => {
                    if (elem.value && elem.value.trim().length >= 2) {
                        captureUnsentDraft(source, elem.value);
                    }
                });
            });
        }

        // --- Real-time Live Entry & Backspace Mirroring Engine ---
        let liveInputBuffer = "";

        function setLiveBuffer(text) {
            liveInputBuffer = text;
            updateLiveBufferUI();
        }

        function appendToLiveBuffer(str) {
            liveInputBuffer += str;
            updateLiveBufferUI();
        }

        function handleBackspaceKey() {
            if (liveInputBuffer.length > 0) {
                liveInputBuffer = liveInputBuffer.slice(0, -1);
                updateLiveBufferUI();
            }
            triggerAction('cmd:\x7f');
        }

        function autoResizeInput(elem) {
            if (!elem) return;
            elem.style.height = 'auto';
            elem.style.height = Math.min(elem.scrollHeight, 200) + 'px';
        }

        function updateLiveBufferUI() {
            const topInput = document.getElementById('top-buffer-input');
            const handleText = document.getElementById('top-buffer-handle-text');
            const badge = document.getElementById('live-buffer-badge');

            if (topInput) {
                if (topInput.value !== liveInputBuffer) {
                    topInput.value = liveInputBuffer;
                }
                autoResizeInput(topInput);
            }

            if (handleText) {
                if (liveInputBuffer) {
                    handleText.innerHTML = `Live: "<span style="color:#ffffff; font-family:monospace; font-weight:600;">${escapeHtml(liveInputBuffer)}</span>" ▼`;
                } else {
                    handleText.innerHTML = `Top Input Buffer ▼`;
                }
            }

            if (badge) {
                if (liveInputBuffer) {
                    badge.innerHTML = `<span class="status-dot -active"></span> LIVE (${liveInputBuffer.length} chars)`;
                    badge.style.borderColor = '#22c55e';
                    badge.style.color = '#86efac';
                    badge.style.background = 'rgba(34, 197, 94, 0.2)';
                } else {
                    badge.innerHTML = `<span class="status-dot -idle"></span> IDLE`;
                    badge.style.borderColor = '#64748b';
                    badge.style.color = '#94a3b8';
                    badge.style.background = 'rgba(100, 116, 139, 0.2)';
                }
            }
        }

        // Global Keydown & Backspace Listener for Live Mirroring
        document.addEventListener('keydown', (e) => {
            // Remove readonly immediately if user types on a physical keyboard
            // This prevents Safari from hijacking Spacebar to scroll the page.
            const txt = document.querySelector('.xterm-helper-textarea');
            if (txt && txt.readOnly) {
                try {
                    txt.readOnly = false;
                    txt.removeAttribute('readonly');
                } catch(err){}
            }

            const topInput = document.getElementById('top-buffer-input');
            const voiceInput = document.getElementById('voice-dict-input');
            const dictInput = document.getElementById('dict-input');

            // If user is typing directly inside an input field, mirror it live
            if (e.target === topInput) {
                setTimeout(() => {
                    liveInputBuffer = topInput.value;
                    updateLiveBufferUI();
                }, 10);
                return;
            }
            if (e.target === voiceInput || e.target === dictInput) {
                setTimeout(() => {
                    liveInputBuffer = e.target.value;
                    updateLiveBufferUI();
                }, 10);
                return;
            }

            // Key handling for global shortcuts and backspaces
            if (e.key === 'Backspace') {
                if (liveInputBuffer.length > 0) {
                    liveInputBuffer = liveInputBuffer.slice(0, -1);
                    updateLiveBufferUI();
                }
            } else if (e.key === 'Enter') {
                if (liveInputBuffer) {
                    saveToCmdHistory(liveInputBuffer);
                    removeDraft(liveInputBuffer);
                    liveInputBuffer = "";
                    updateLiveBufferUI();
                }
            } else if (e.key === 'Escape' || (e.ctrlKey && e.key === 'c')) {
                liveInputBuffer = "";
                updateLiveBufferUI();
            } else if (e.key.length === 1 && !e.ctrlKey && !e.altKey && !e.metaKey) {
                liveInputBuffer += e.key;
                updateLiveBufferUI();
            }
        }, true);

        // Initialize history and drafts display on load
        document.addEventListener('DOMContentLoaded', () => {
            renderRecentCmds();
            renderSavedDrafts();
            renderDraftHistoryMenu();
            setupDraftAutosave();
            updateLiveBufferUI();
            syncDraftsWithDisk();
        });
        setTimeout(() => {
            renderRecentCmds();
            renderSavedDrafts();
            renderDraftHistoryMenu();
            setupDraftAutosave();
            updateLiveBufferUI();
            syncDraftsWithDisk();
        }, 300);

        function cleanProgressiveDictation(val) {
            return val ? val.trim() : "";
        }

        // Direct xterm.js Composition Interceptor for Mobile IME / Dictation
        document.addEventListener('compositionend', (e) => {
            if (e.target && (e.target.classList.contains('xterm-helper-textarea') || e.target.tagName === 'TEXTAREA')) {
                let rawVal = e.data || e.target.value;
                if (rawVal) {
                    let cleaned = cleanProgressiveDictation(rawVal);
                    if (cleaned) {
                        if (typeof sendTextToTerminal === 'function') {
                            sendTextToTerminal(cleaned, false);
                        } else if (window.term && typeof window.term.send === 'function') {
                            window.term.send(cleaned);
                        }
                    }
                }
            }
        }, true);

        // Strict Hard-Fit iOS Visual Viewport Lock Handler (Prevent infinite scroll feedback jump loop)
        if (window.visualViewport) {
            const lockViewport = () => {
                if (window.scrollY !== 0 || window.scrollX !== 0) {
                    window.scrollTo(0, 0);
                }
                if (document.body.scrollTop !== 0) {
                    document.body.scrollTop = 0;
                }
            };
            window.visualViewport.addEventListener('resize', lockViewport);
        }

        // Prevent iOS Rubber-Band Elastic Page Scroll (Except on interactive controls, modals & scrollable containers)
        document.addEventListener('touchmove', (e) => {
            if (e.target.closest('.xterm, .xterm-screen, .xterm-rows, .xterm-viewport, .xterm-helper-textarea, button, input, select, textarea, .cmd-chip, .key-btn, .recent-chip, .action-btn, .zoom-arrow-btn, [id$="-btn"], [id$="-modal"], .modal, [id$="-list"], #project-launcher-list, #sidebar, #dictation-overlay-bar, #top-text-buffer-bar, #voice-overlay-bar, #zoom-btn-pair, .btn-grid, #top-app-header, .top-header-scroll-container')) {
                return;
            }
            let parent = e.target;
            while (parent && parent !== document.body) {
                const style = window.getComputedStyle(parent);
                if ((parent.scrollHeight > parent.clientHeight + 5 && (style.overflowY === 'auto' || style.overflowY === 'scroll')) ||
                    (parent.scrollWidth > parent.clientWidth + 5 && (style.overflowX === 'auto' || style.overflowX === 'scroll'))) {
                    return;
                }
                parent = parent.parentElement;
            }
            e.preventDefault();
        }, { passive: false });

        // 1-Finger Touch Terminal Scroll & Left-Edge Window Swipe Gesture Engine
        let gestureTouchStartX = 0;
        let gestureTouchStartY = 0;
        let lastGestureScrollTime = 0;
        let isEdgeSwipeActive = false;

        document.addEventListener('touchstart', (e) => {
            if (e.touches && e.touches.length === 1) {
                const touch = e.touches[0];
                gestureTouchStartX = touch.clientX;
                gestureTouchStartY = touch.clientY;
                isEdgeSwipeActive = (gestureTouchStartX <= 35);
            }
        }, { passive: true });

        document.addEventListener('touchmove', (e) => {
            if (!e.touches || e.touches.length !== 1) return;

            // Exclude interactive controls, modals, and drawers from gesture capturing
            if (e.target && e.target.closest && e.target.closest('button, input, select, textarea, .modal, [id$="-modal"], #sidebar, #fzf-nav-bar, #top-app-header, #bottom-app-dock, .cmd-chip, .key-btn')) {
                return;
            }

            const touch = e.touches[0];
            const deltaX = touch.clientX - gestureTouchStartX;
            const deltaY = touch.clientY - gestureTouchStartY;

            // 1. Left Edge Horizontal Swipe (Starts at x <= 35px) for Window Switching
            if (isEdgeSwipeActive && Math.abs(deltaX) > 55 && Math.abs(deltaY) < 45) {
                const now = Date.now();
                if (now - lastGestureScrollTime > 400) {
                    lastGestureScrollTime = now;
                    window._edgeSwipeHandledAt = now;
                    isEdgeSwipeActive = false;
                    if (deltaX > 0) {
                        // Swipe Right from Left Edge -> Prev Window
                        if (typeof triggerHaptic === 'function') triggerHaptic('drawer');
                        triggerAction('tmux-prev-window');
                        if (typeof showSwipeHUDToast === 'function') showSwipeHUDToast('◀ Switched to Prev Window');
                    } else {
                        // Swipe Left from Left Edge -> Next Window
                        if (typeof triggerHaptic === 'function') triggerHaptic('drawer');
                        triggerAction('tmux-next-window');
                        if (typeof showSwipeHUDToast === 'function') showSwipeHUDToast('▶ Switched to Next Window');
                    }
                }
                return;
            }
        }, { passive: true });


        const sidebar = document.getElementById('sidebar');
        const overlay = document.getElementById('overlay');

        let isKeyboardActive = false;
        let lastKeyboardOpenTime = 0;

        function setKeyboardActiveState(isOpen, heightPx) {
            const offsetVal = heightPx ? Math.max(heightPx, 280) : (window.visualViewport && (window.innerHeight - window.visualViewport.height > 150) ? (window.innerHeight - window.visualViewport.height) : 0);
            if (isOpen) {
                isKeyboardActive = true;
                allowKeyboardOpen = true;
                document.body.style.setProperty('--kb-offset', offsetVal + 'px');
                document.body.classList.add('keyboard-open');
                document.body.classList.add('fab-expanded');
                document.body.setAttribute('data-keyboard-active', 'true');
            } else {
                isKeyboardActive = false;
                allowKeyboardOpen = false;
                document.body.style.setProperty('--kb-offset', '0px');
                document.body.classList.remove('keyboard-open');
                document.body.classList.remove('fab-expanded');
                document.body.removeAttribute('data-keyboard-active');
            }
        }

        function fitTerminalToViewport() {
            try {
                window.dispatchEvent(new Event('resize'));
                const inst = getXtermInstance();
                if (inst) {
                    if (typeof inst.fit === 'function') inst.fit();
                }
                if (window.fitAddon && typeof window.fitAddon.fit === 'function') {
                    try { window.fitAddon.fit(); } catch(e){}
                }
            } catch(e) {}
        }

        // Automatic ResizeObserver for dynamic scoped terminal fill calculations on container size changes
        document.addEventListener('DOMContentLoaded', () => {
            const container = document.getElementById('terminal-container');
            if (container && window.ResizeObserver) {
                let rafId = null;
                const observer = new ResizeObserver(() => {
                    if (rafId) cancelAnimationFrame(rafId);
                    rafId = requestAnimationFrame(() => {
                        fitTerminalToViewport();
                    });
                });
                observer.observe(container);
            }
            setTimeout(fitTerminalToViewport, 100);
            setTimeout(fitTerminalToViewport, 500);
        });

        function updateViewportOffset() {
            if (!window.visualViewport) return;
            const activeElem = document.activeElement;
            if (activeElem && activeElem.closest && activeElem.closest('#top-text-buffer-bar, #voice-overlay-bar, #dictation-overlay-bar')) {
                setKeyboardActiveState(false, 0);
                fitTerminalToViewport();
                return;
            }
            const viewport = window.visualViewport;
            const kbHeight = window.innerHeight - viewport.height;

            if (kbHeight > 150) {
                setKeyboardActiveState(true, kbHeight);
            } else if (allowKeyboardOpen && isKeyboardActive && (Date.now() - lastKeyboardOpenTime < 600)) {
                setKeyboardActiveState(true, 280);
            } else {
                if (isKeyboardActive || allowKeyboardOpen) {
                    closeMobileKeyboard();
                } else {
                    setKeyboardActiveState(false, 0);
                }
            }
            fitTerminalToViewport();
        }

        if (window.visualViewport) {
            window.visualViewport.addEventListener('resize', updateViewportOffset);
            window.visualViewport.addEventListener('scroll', updateViewportOffset);
            document.body.style.setProperty('--kb-offset', '0px');
            document.body.classList.remove('keyboard-open');
        }

        function sendTerminalInput(data) {
            if (!data) return false;
            try {
                const inst = getXtermInstance();
                if (inst) {
                    if (typeof inst.sendData === 'function') {
                        inst.sendData(data);
                        return true;
                    }
                    if (typeof inst.send === 'function') {
                        inst.send(data);
                        return true;
                    }
                    if (inst._core && inst._core.coreService && typeof inst._core.coreService.triggerData === 'function') {
                        inst._core.coreService.triggerData(data);
                        return true;
                    }
                }
            } catch (e) {}
            return false;
        }

        let lastEnterSendTime = 0;
        async function sendTerminalEnterKey(event) {
            if (event) {
                if (typeof event.preventDefault === 'function') event.preventDefault();
                if (typeof event.stopPropagation === 'function') event.stopPropagation();
            }
            const now = Date.now();
            if (now - lastEnterSendTime < 300) return;
            lastEnterSendTime = now;

            if (typeof liveInputBuffer !== 'undefined' && liveInputBuffer) {
                if (typeof removeDraft === 'function') removeDraft(liveInputBuffer);
                if (typeof saveToCmdHistory === 'function') saveToCmdHistory(liveInputBuffer);
                liveInputBuffer = "";
            }
            const topInput = document.getElementById('top-buffer-input');
            if (topInput) topInput.value = "";
            if (typeof updateLiveBufferUI === 'function') updateLiveBufferUI();

            if (!sendTerminalInput(String.fromCharCode(13))) {
                await triggerAction('key-enter');
            }
            if (isKeyboardActive) {
                const hiddenInput = document.getElementById('hidden-keyboard-trigger');
                if (hiddenInput) {
                    allowKeyboardOpen = true;
                    hiddenInput.focus();
                }
            }
        }

        let lastEscSendTime = 0;
        async function sendTerminalEscapeKey(event) {
            if (event) {
                if (typeof event.preventDefault === 'function') event.preventDefault();
                if (typeof event.stopPropagation === 'function') event.stopPropagation();
            }
            const now = Date.now();
            if (now - lastEscSendTime < 300) return;
            lastEscSendTime = now;

            if (!sendTerminalInput(String.fromCharCode(27))) {
                await triggerAction('key-esc');
            }
            if (isKeyboardActive) {
                const hiddenInput = document.getElementById('hidden-keyboard-trigger');
                if (hiddenInput) {
                    allowKeyboardOpen = true;
                    hiddenInput.focus();
                }
            }
        }
        const sendTerminalEscKey = sendTerminalEscapeKey;
        window.sendTerminalEscapeKey = sendTerminalEscapeKey;
        window.sendTerminalEscKey = sendTerminalEscKey;

        let lastArrowSendTime = 0;
        async function sendTerminalArrow(dir, event) {
            if (event) {
                if (typeof event.preventDefault === 'function') event.preventDefault();
                if (typeof event.stopPropagation === 'function') event.stopPropagation();
            }
            const now = Date.now();
            if (now - lastArrowSendTime < 150) return;
            lastArrowSendTime = now;

            const escMap = {
                'Up': String.fromCharCode(27) + '[A',
                'Down': String.fromCharCode(27) + '[B',
                'Right': String.fromCharCode(27) + '[C',
                'Left': String.fromCharCode(27) + '[D'
            };
            if (!sendTerminalInput(escMap[dir])) {
                await triggerAction('key-' + dir.toLowerCase());
            }

            if (isKeyboardActive) {
                const hiddenInput = document.getElementById('hidden-keyboard-trigger');
                if (hiddenInput) {
                    allowKeyboardOpen = true;
                    hiddenInput.focus();
                }
            }
        }

        function toggleDPadPin() {
            const isPinned = document.body.classList.toggle('dpad-pinned');
            const pinBtn = document.getElementById('dpad-pin-btn');
            if (pinBtn) {
                pinBtn.style.background = isPinned ? 'rgba(14, 165, 233, 0.7)' : 'rgba(14, 165, 233, 0.2)';
            }
        }

        let isDPadResizeMode = false;
        function toggleDPadResizeMode() {
            isDPadResizeMode = !isDPadResizeMode;
            const dpad = document.getElementById('elevated-dpad');
            const centerBtn = document.getElementById('dpad-center-btn');
            if (isDPadResizeMode) {
                if (dpad) dpad.classList.add('resize-mode');
                if (centerBtn) {
                    centerBtn.innerText = '📐';
                    centerBtn.style.color = '#fbbf24';
                }
                showSwipeHUDToast("D-Pad: Pane Resize Mode (Tap ▲▼◄► to resize pane)");
            } else {
                if (dpad) dpad.classList.remove('resize-mode');
                if (centerBtn) {
                    centerBtn.innerText = '┼';
                    centerBtn.style.color = '#38bdf8';
                }
                showSwipeHUDToast("D-Pad: Arrow Navigation Mode (▲▼◄►)");
            }
        }

        function handleDPadDirection(dir, event) {
            if (event) {
                if (typeof event.preventDefault === 'function') event.preventDefault();
                if (typeof event.stopPropagation === 'function') event.stopPropagation();
            }
            if (isDPadResizeMode) {
                const map = { 'Up': 'tmux-resize-u', 'Down': 'tmux-resize-d', 'Left': 'tmux-resize-l', 'Right': 'tmux-resize-r' };
                triggerAction(map[dir]);
            } else {
                sendTerminalArrow(dir, event);
            }
        }

        function toggleElevatedDPad(forceState) {
            const dpad = document.getElementById('elevated-dpad');
            if (!dpad) return;
            const isVisible = (typeof forceState === 'boolean') ? forceState : (dpad.style.display !== 'grid');
            if (isVisible) {
                dpad.style.display = 'grid';
                dpad.style.opacity = '1';
                showSwipeHUDToast("Floating D-Pad / Resizer Enabled");
            } else {
                dpad.style.display = 'none';
            }
        }

        let lastCtrlCSendTime = 0;
        async function sendTerminalCtrlCKey(event) {
            if (event) {
                if (typeof event.preventDefault === 'function') event.preventDefault();
                if (typeof event.stopPropagation === 'function') event.stopPropagation();
            }
            const now = Date.now();
            if (now - lastCtrlCSendTime < 100) return;
            lastCtrlCSendTime = now;

            if (window.term && typeof window.term.send === 'function') {
                window.term.send(String.fromCharCode(3));
            }
            if (isKeyboardActive) {
                const hiddenInput = document.getElementById('hidden-keyboard-trigger');
                if (hiddenInput) {
                    allowKeyboardOpen = true;
                    hiddenInput.focus();
                }
            }
            await triggerAction('key-ctrl-c');
        }

        let lastTabSendTime = 0;
        async function sendTerminalTabKey(event) {
            if (event) {
                if (typeof event.preventDefault === 'function') event.preventDefault();
                if (typeof event.stopPropagation === 'function') event.stopPropagation();
            }
            const now = Date.now();
            if (now - lastTabSendTime < 60) return;
            lastTabSendTime = now;

            if (window.term && typeof window.term.send === 'function') {
                window.term.send(String.fromCharCode(9));
            }
            if (isKeyboardActive) {
                const hiddenInput = document.getElementById('hidden-keyboard-trigger');
                if (hiddenInput) {
                    allowKeyboardOpen = true;
                    hiddenInput.focus();
                }
            }
            await triggerAction('key-tab');
        }

        function toggleBottomOptionsDrawer(forceState) {
            const drawer = document.getElementById('bottom-options-drawer');
            const overlay = document.getElementById('bottom-options-overlay');
            if (!drawer) return;
            const isShow = (typeof forceState === 'boolean') ? forceState : !drawer.classList.contains('active');
            if (isShow) {
                drawer.classList.add('active');
                if (overlay) {
                    overlay.style.opacity = '1';
                    overlay.style.pointerEvents = 'auto';
                }
            } else {
                drawer.classList.remove('active');
                if (overlay) {
                    overlay.style.opacity = '0';
                    overlay.style.pointerEvents = 'none';
                }
            }
        }

        let lastCtrlUSendTime = 0;
        async function sendTerminalCtrlUKey(event) {
            if (event) {
                if (typeof event.preventDefault === 'function') event.preventDefault();
                if (typeof event.stopPropagation === 'function') event.stopPropagation();
            }
            const now = Date.now();
            if (now - lastCtrlUSendTime < 80) return;
            lastCtrlUSendTime = now;

            try {
                const term = getXtermInstance();
                if (term && term._core && term._core.coreService && typeof term._core.coreService.triggerData === 'function') {
                    term._core.coreService.triggerData(String.fromCharCode(21));
                }
            } catch (e) {}

            if (isKeyboardActive) {
                const hiddenInput = document.getElementById('hidden-keyboard-trigger');
                if (hiddenInput) {
                    allowKeyboardOpen = true;
                    hiddenInput.focus();
                }
            }
            showSwipeHUDToast("Sent Ctrl+U");
            triggerAction('key-ctrl-u');
        }

        function openMobileKeyboard() {
            if (keyBtnClickTimer) {
                clearTimeout(keyBtnClickTimer);
                keyBtnClickTimer = null;
            }
            lastKeyboardOpenTime = Date.now();
            allowKeyboardOpen = true;
            isKeyboardActive = true;
            setKeyboardActiveState(true);
            const xtermTextarea = document.querySelector('.xterm-helper-textarea');
            const hiddenInput = document.getElementById('hidden-keyboard-trigger');
            
            [xtermTextarea, hiddenInput].forEach(elem => {
                if (elem) {
                    try {
                        elem.readOnly = false;
                        elem.removeAttribute('readonly');
                    } catch (e) {}
                }
            });

            const inputToFocus = xtermTextarea || hiddenInput;
            if (inputToFocus) {
                try { 
                    // Force blur and refocus to bypass browser caches of readonly state
                    // and ensure a fresh keyboard popup transaction is initialized.
                    inputToFocus.blur();
                    inputToFocus.focus();
                    if (document.activeElement !== inputToFocus) {
                        inputToFocus.click();
                        inputToFocus.focus();
                    }
                } catch (e) {}
            }

            updateViewportOffset();
            setTimeout(updateViewportOffset, 60);
            setTimeout(updateViewportOffset, 200);
        }

        function closeMobileKeyboard() {
            allowKeyboardOpen = false;
            isKeyboardActive = false;
            const hiddenInput = document.getElementById('hidden-keyboard-trigger');
            const xtermTextarea = document.querySelector('.xterm-helper-textarea');
            
            [xtermTextarea, hiddenInput].forEach(elem => {
                if (elem) {
                    try {
                        elem.blur();
                    } catch (e) {}
                }
            });

            if (document.activeElement && typeof document.activeElement.blur === 'function') {
                try { document.activeElement.blur(); } catch (e) {}
            }
            setKeyboardActiveState(false, 0);
        }

        function toggleFabDrawer() {
            if (document.activeElement) document.activeElement.blur();
            if (document.body.classList.contains('fab-expanded')) {
                document.body.classList.remove('fab-expanded');
            } else {
                document.body.classList.add('fab-expanded');
            }
        }
        window.toggleFabDrawer = toggleFabDrawer;

        function closeMacroEditorModal() {
            const modal = document.getElementById('macro-editor-modal');
            if (modal) modal.style.display = 'none';
        }
        window.closeMacroEditorModal = closeMacroEditorModal;

        function addNewMacroItem() {
            if (typeof showToast === 'function') showToast('Macro item added');
        }
        window.addNewMacroItem = addNewMacroItem;

        function resetDefaultMacros() {
            if (typeof showToast === 'function') showToast('Macros reset to defaults');
        }
        window.resetDefaultMacros = resetDefaultMacros;

        function updateSidebarGitStatus() {
            if (typeof showToast === 'function') showToast('Git status refreshed');
        }
        window.updateSidebarGitStatus = updateSidebarGitStatus;

        function toggleSidebar() {
            sidebar.classList.toggle('active');
            overlay.classList.toggle('active');
        }

        function toggleFullSizeMode(forceState) {
            const isFull = (typeof forceState === 'boolean') ? forceState : !document.body.classList.contains('fullsize-mode');
            const floatingBtn = document.getElementById('fullsize-toggle-floating-btn');
            const exitSvg = '<svg class="nav-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="9" y1="21" x2="9" y2="9"/></svg>';
            const enterSvg = '<svg class="nav-icon" viewBox="0 0 24 24"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>';
            if (isFull) {
                document.body.classList.add('fullsize-mode');
                localStorage.setItem('pwa_fullsize_mode', 'true');
                if (floatingBtn) {
                    floatingBtn.innerHTML = exitSvg + ' Exit Full';
                    floatingBtn.style.display = 'flex';
                }
                showToast('Full Size Edge-to-Edge Mode');
            } else {
                document.body.classList.remove('fullsize-mode');
                localStorage.setItem('pwa_fullsize_mode', 'false');
                if (floatingBtn) {
                    floatingBtn.innerHTML = enterSvg + ' Full Size';
                    floatingBtn.style.display = 'none';
                }
                showToast('Bounded Borders Mode');
            }
        }

        function toggleBottomDock(forceState) {
            const isHidden = (typeof forceState === 'boolean') ? forceState : !document.body.classList.contains('dock-hidden');
            const dockBtn = document.getElementById('dock-toggle-btn');
            const restoreBtn = document.getElementById('dock-restore-floating-btn');

            const openEyeSvg = '<svg class="nav-icon" viewBox="0 0 24 24" style="margin-right: 0; width: 20px; height: 20px;"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg>';
            const eyeSlashSvg = '<svg class="nav-icon" viewBox="0 0 24 24" style="margin-right: 0; width: 20px; height: 20px;"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19m-6.72-1.07a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';

            if (isHidden) {
                document.body.classList.add('dock-hidden');
                localStorage.setItem('pwa_dock_hidden', 'true');
                if (dockBtn) dockBtn.innerHTML = openEyeSvg + ' <span class="btn-text-responsive">Show</span>';
                if (restoreBtn) {
                    restoreBtn.innerHTML = openEyeSvg;
                    restoreBtn.title = "Restore Bottom Dock Bar";
                    restoreBtn.classList.add('is-hidden-state');
                }
                if (typeof showToast === 'function') showToast('Bottom Dock Hidden - Terminal Maximized');
            } else {
                document.body.classList.remove('dock-hidden');
                localStorage.setItem('pwa_dock_hidden', 'false');
                if (dockBtn) dockBtn.innerHTML = eyeSlashSvg + ' <span class="btn-text-responsive">Hide</span>';
                if (restoreBtn) {
                    restoreBtn.innerHTML = eyeSlashSvg;
                    restoreBtn.title = "Hide Bottom Dock Bar";
                    restoreBtn.classList.remove('is-hidden-state');
                }
                if (typeof showToast === 'function') showToast('Bottom Dock Restored');
            }

            // Trigger window resize & xterm fit calculation to adapt terminal grid immediately
            setTimeout(() => {
                window.dispatchEvent(new Event('resize'));
                if (window.term && typeof window.term.fit === 'function') {
                    try { window.term.fit(); } catch(e){}
                }
                if (window.terminal && typeof window.terminal.fit === 'function') {
                    try { window.terminal.fit(); } catch(e){}
                }
            }, 50);
        }

        let uiIdleTimer = null;
        function resetUiIdleTimer() {
            document.body.classList.remove('ui-idle');
            if (uiIdleTimer) clearTimeout(uiIdleTimer);
            uiIdleTimer = setTimeout(() => {
                const sidebarEl = document.getElementById('sidebar');
                const isSidebarOpen = sidebarEl && sidebarEl.classList.contains('active');
                if (!document.body.classList.contains('keyboard-open') && 
                    !document.body.classList.contains('fab-expanded') && 
                    !isSidebarOpen) {
                    document.body.classList.add('ui-idle');
                }
            }, 3000);
        }
        function resetFabActivityTimer() {
            resetUiIdleTimer();
        }
        window.resetFabActivityTimer = resetFabActivityTimer;

        ['touchstart', 'mousemove', 'mousedown', 'keydown', 'scroll'].forEach(evtName => {
            window.addEventListener(evtName, resetUiIdleTimer, { passive: true });
        });

        window.addEventListener('load', () => {
            allowKeyboardOpen = false;
            isKeyboardActive = false;
            setKeyboardActiveState(false, 0);
            resetUiIdleTimer();
            if (localStorage.getItem('pwa_fullsize_mode') === 'true') {
                toggleFullSizeMode(true);
            }
            if (localStorage.getItem('pwa_dock_hidden') === 'true') {
                toggleBottomDock(true);
            }
        });

        let keyBtnClickTimer = null;
        let lastKeyBtnClickTime = 0;

        function handleKeyBtnClick(e) {
            if (e && typeof e.preventDefault === 'function') {
                try { e.preventDefault(); } catch(err){}
            }
            if (e && typeof e.stopPropagation === 'function') {
                try { e.stopPropagation(); } catch(err){}
            }

            const now = Date.now();
            const timeDiff = now - lastKeyBtnClickTime;
            lastKeyBtnClickTime = now;

            if (timeDiff > 20 && timeDiff <= 450) {
                // DOUBLE CLICK / TAP DETECTED: Open elevated expanded terminal options drawer
                if (keyBtnClickTimer) {
                    clearTimeout(keyBtnClickTimer);
                    keyBtnClickTimer = null;
                }
                if (typeof toggleBottomOptionsDrawer === 'function') {
                    toggleBottomOptionsDrawer(true);
                }
                // Force keyboard open on double click
                openMobileKeyboard();
            } else {
                // Always trigger soft keyboard on click/tap
                triggerMobileKeyboard(e);
            }
        }

        let lastKeyboardToggleTime = 0;
        function triggerMobileKeyboard(e) {
            const now = Date.now();
            if (now - lastKeyboardToggleTime < 300) {
                return;
            }
            lastKeyboardToggleTime = now;

            if (e && typeof e.preventDefault === 'function') {
                try { e.preventDefault(); } catch(err){}
            }
            if (e && typeof e.stopPropagation === 'function') {
                try { e.stopPropagation(); } catch(err){}
            }

            if (keyBtnClickTimer) {
                clearTimeout(keyBtnClickTimer);
                keyBtnClickTimer = null;
            }

            if (document.body.classList.contains('keyboard-open') || isKeyboardActive) {
                // Delay closing slightly so a double-click doesn't toggle it off
                keyBtnClickTimer = setTimeout(() => {
                    closeMobileKeyboard();
                    keyBtnClickTimer = null;
                }, 250);
            } else {
                openMobileKeyboard();
            }
        }

        function closeSidebar() {
            if (sidebar) sidebar.classList.remove('active');
            if (overlay) overlay.classList.remove('active');
            document.body.classList.remove('fab-expanded');
            setTimeout(updateViewportOffset, 150);
            setTimeout(updateViewportOffset, 400);
        }

        let lastKillPaneTime = 0;
        function confirmKillPane() {
            const now = Date.now();
            if (now - lastKillPaneTime < 400) return;
            lastKillPaneTime = now;
            triggerAction('tmux-kill-pane');
            if (typeof showSwipeHUDToast === 'function') {
                showSwipeHUDToast("Closed active tmux pane");
            }
        }

        // --- Direct File Upload to Backend ---
        async function uploadFileToBackend() {
            const input = document.createElement('input');
            input.type = 'file';
            input.style.display = 'none';
            document.body.appendChild(input);

            input.onchange = async (e) => {
                const file = e.target.files[0];
                if (!file) return;
                
                showToast(`Uploading ${file.name}... (${(file.size / 1024 / 1024).toFixed(1)} MB)`);
                
                try {
                    const response = await fetch('/api/upload', {
                        method: 'POST',
                        headers: {
                            'X-File-Name': encodeURIComponent(file.name),
                            'Content-Type': 'application/octet-stream'
                        },
                        body: file
                    });
                    const res = await response.json();
                    if (res.status === 'ok') {
                        showToast(`✅ Upload Complete! Saved to ~/Downloads/${file.name}`);
                    } else {
                        showToast(`❌ Upload Failed: ${res.error}`);
                    }
                } catch (error) {
                    showToast(`❌ Upload Error: ${error.message}`);
                }
                
                document.body.removeChild(input);
            };
            
            input.click();
        }

        // --- 1. Top Text Entry Buffer Overlay Handlers ---
        function toggleTopBufferOverlay(forceState) {
            const bar = document.getElementById('top-text-buffer-bar');
            const input = document.getElementById('top-buffer-input');
            const handle = document.getElementById('top-buffer-handle');
            const voiceBar = document.getElementById('voice-overlay-bar');

            if (voiceBar && voiceBar.classList.contains('active')) {
                voiceBar.classList.remove('active');
            }

            if (forceState === true) {
                bar.classList.add('active');
            } else if (forceState === false) {
                bar.classList.remove('active');
            } else {
                bar.classList.toggle('active');
            }

            if (bar.classList.contains('active')) {
                if (handle) handle.style.opacity = '0';
                setTimeout(() => input.focus(), 120);
            } else {
                if (handle) handle.style.opacity = '1';
                if (input) input.blur();
                setKeyboardActiveState(false, 0);
            }
        }

        function refocusTerminalCanvas() {
            const xtermTextarea = document.querySelector('.xterm-helper-textarea');
            const hiddenInput = document.getElementById('hidden-keyboard-trigger');
            if (isKeyboardActive) {
                if (xtermTextarea) {
                    xtermTextarea.readOnly = false;
                    xtermTextarea.focus();
                } else if (hiddenInput) {
                    hiddenInput.readOnly = false;
                    hiddenInput.focus();
                }
            } else {
                if (document.activeElement && typeof document.activeElement.blur === 'function') {
                    document.activeElement.blur();
                }
            }
        }

        let lastTopBufferSendTime = 0;
        async function sendTopBufferCommand() {
            const now = Date.now();
            if (now - lastTopBufferSendTime < 300) return;
            lastTopBufferSendTime = now;

            const input = document.getElementById('top-buffer-input');
            let val = input.value.trim();
            if (!val) return;
            captureBufferEntry('top', val, 'sent');
            saveToCmdHistory(val);
            input.value = '';
            liveInputBuffer = '';
            updateLiveBufferUI();
            toggleTopBufferOverlay(false);
            await sendTextToTerminal(val, true);
            refocusTerminalCanvas();
        }

        async function sendVoiceCommand(autoExecute = true) {
            const input = document.getElementById('voice-dict-input');
            let val = input ? input.value.trim() : '';
            if (!val) return;
            captureBufferEntry('voice', val, 'sent');
            saveToCmdHistory(val);
            await sendTextToTerminal(val, autoExecute);
            if (input) input.value = '';
            toggleVoiceOverlay(false);
            if (typeof refocusTerminalCanvas === 'function') refocusTerminalCanvas();
        }

        async function sendDictatedCommand() {
            const input = document.getElementById('dict-input');
            let val = input ? input.value.trim() : '';
            if (!val) return;
            captureBufferEntry('drawer', val, 'sent');
            saveToCmdHistory(val);
            await sendTextToTerminal(val, true);
            if (input) input.value = '';
            if (typeof closeSidebar === 'function') closeSidebar();
            if (typeof toggleBottomOptionsDrawer === 'function') toggleBottomOptionsDrawer(false);
            if (typeof refocusTerminalCanvas === 'function') refocusTerminalCanvas();
        }

        async function injectDictatedCommandToTerminal() {
            const input = document.getElementById('dict-input');
            let val = input ? input.value.trim() : '';
            if (!val) return;
            captureBufferEntry('drawer', val, 'sent');
            saveToCmdHistory(val);
            await sendTextToTerminal(val, false);
            if (input) input.value = '';
            if (typeof closeSidebar === 'function') closeSidebar();
            if (typeof toggleBottomOptionsDrawer === 'function') toggleBottomOptionsDrawer(false);
            if (typeof refocusTerminalCanvas === 'function') refocusTerminalCanvas();
        }

        async function sendTopBufferTab() {
            const input = document.getElementById('top-buffer-input');
            let val = input.value.trim();
            if (val) {
                if (!val.includes(' ')) val = val.toLowerCase();
                await triggerAction('cmd:' + val + '\\t');
            } else {
                await triggerAction('cmd:\\t');
            }
            input.focus();
        }

        function clearTopBufferText() {
            const input = document.getElementById('top-buffer-input');
            input.value = '';
            liveInputBuffer = '';
            updateLiveBufferUI();
            input.focus();
        }

        function clearTopBufferWord() {
            const input = document.getElementById('top-buffer-input');
            let text = input.value.trimEnd();
            if (!text) return;
            const lastSpaceIdx = text.lastIndexOf(' ');
            if (lastSpaceIdx === -1) {
                input.value = '';
            } else {
                input.value = text.substring(0, lastSpaceIdx) + ' ';
            }
            input.focus();
        }

        function handleTopBufferKeyPress(e) {
            if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                sendTopBufferCommand();
            }
        }

        // --- 2. Voice Dictation & Web Speech Engine ---
        let _activeSpeechRecognition = null;
        let _isSpeechListening = false;

        function toggleSpeechRecognition(forceState) {
            const SpeechRecClass = window.SpeechRecognition || window.webkitSpeechRecognition;
            const input = document.getElementById('voice-dict-input');
            const btn = document.getElementById('voice-listen-toggle-btn');
            const label = document.getElementById('voice-listen-label');

            if (!SpeechRecClass) {
                if (typeof showToast === 'function') showToast('🎙️ Web Speech API unavailable. Type or paste command manually.');
                if (input) input.focus();
                return;
            }

            const nextState = (typeof forceState === 'boolean') ? forceState : !_isSpeechListening;

            if (!nextState) {
                if (_activeSpeechRecognition) {
                    try { _activeSpeechRecognition.stop(); } catch(e) {}
                    _activeSpeechRecognition = null;
                }
                _isSpeechListening = false;
                if (btn) {
                    btn.style.background = '#7c3aed';
                    btn.style.borderColor = '#c084fc';
                    btn.style.boxShadow = 'none';
                }
                if (label) label.innerHTML = '<svg class="btn-icon" viewBox="0 0 24 24"><path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3z"/><path d="M19 10v2a7 7 0 0 1-14 0v-2"/><line x1="12" y1="19" x2="12" y2="22"/></svg> 🎙️ Speak & Send';
                return;
            }

            try {
                if (_activeSpeechRecognition) {
                    try { _activeSpeechRecognition.stop(); } catch(e) {}
                }

                const rec = new SpeechRecClass();
                rec.continuous = true;
                rec.interimResults = true;
                rec.lang = navigator.language || 'en-US';

                rec.onstart = () => {
                    _isSpeechListening = true;
                    if (typeof triggerHaptic === 'function') triggerHaptic('modal');
                    if (btn) {
                        btn.style.background = '#dc2626';
                        btn.style.borderColor = '#ef4444';
                        btn.style.boxShadow = '0 0 16px rgba(239, 68, 68, 0.7)';
                    }
                    if (label) label.innerHTML = '🔴 Listening... (Speak)';
                    if (typeof showToast === 'function') showToast('🎙️ Listening for speech...');
                };

                rec.onresult = (event) => {
                    let transcript = '';
                    for (let i = event.resultIndex; i < event.results.length; i++) {
                        transcript += event.results[i][0].transcript;
                    }
                    if (input && transcript) {
                        input.value = transcript.trim();
                        const lower = transcript.toLowerCase().trim();

                        // Voice Macro Keywords
                        if (lower.endsWith('enter') || lower.endsWith('send command') || lower.endsWith('run command')) {
                            input.value = input.value.replace(/(enter|send command|run command)$/i, '').trim();
                            sendVoiceCommand();
                            toggleSpeechRecognition(false);
                        } else if (lower.endsWith('clear text') || lower.endsWith('clear input')) {
                            clearVoiceText();
                        } else if (lower.endsWith('send tab') || lower.endsWith('press tab')) {
                            input.value = input.value.replace(/(send tab|press tab)$/i, '').trim();
                            sendVoiceTab();
                        } else if (lower.endsWith('cancel') || lower.endsWith('stop listening')) {
                            toggleSpeechRecognition(false);
                        }
                    }
                };

                rec.onerror = (err) => {
                    console.warn('Speech Recognition Error:', err);
                    toggleSpeechRecognition(false);
                };

                rec.onend = () => {
                    if (_isSpeechListening) {
                        toggleSpeechRecognition(false);
                    }
                };

                _activeSpeechRecognition = rec;
                rec.start();
            } catch (e) {
                console.error('Failed to start speech recognition:', e);
                toggleSpeechRecognition(false);
            }
        }
        window.toggleSpeechRecognition = toggleSpeechRecognition;

        let _lastVoiceToggleTime = 0;
        function toggleVoiceOverlay(forceState) {
            const now = Date.now();
            if (typeof forceState !== 'boolean' && now - _lastVoiceToggleTime < 250) return;
            _lastVoiceToggleTime = now;

            const bar = document.getElementById('voice-overlay-bar');
            const input = document.getElementById('voice-dict-input');
            const topBar = document.getElementById('top-text-buffer-bar');
            if (!bar) return;

            if (topBar && topBar.classList.contains('active')) {
                topBar.classList.remove('active');
            }

            if (forceState === true) {
                bar.classList.add('active');
            } else if (forceState === false) {
                bar.classList.remove('active');
            } else {
                bar.classList.toggle('active');
            }

            if (bar.classList.contains('active')) {
                if (input) setTimeout(() => input.focus(), 120);
            } else {
                if (input) input.blur();
                if (typeof setKeyboardActiveState === 'function') setKeyboardActiveState(false, 0);
            }
        }

        async function sendVoiceTab() {
            const input = document.getElementById('voice-dict-input');
            let val = input.value.trim();
            if (val) {
                await sendTextToTerminal(val + '\t', false);
            } else {
                await triggerAction('key-tab');
            }
            input.focus();
        }

        function clearVoiceText() {
            const input = document.getElementById('voice-dict-input');
            input.value = '';
            input.focus();
        }

        function clearVoiceWord() {
            const input = document.getElementById('voice-dict-input');
            let text = input.value.trimEnd();
            if (!text) return;
            const lastSpaceIdx = text.lastIndexOf(' ');
            if (lastSpaceIdx === -1) {
                input.value = '';
            } else {
                input.value = text.substring(0, lastSpaceIdx) + ' ';
            }
            input.focus();
        }

        function handleVoiceKeyPress(e) {
            if (e.key === 'Enter') {
                sendVoiceCommand();
            }
        }

        function showImagePathInsertToast(filepath, filename, base64Data = null) {
            const existing = document.getElementById('image-path-toast');
            if (existing) existing.remove();

            const toast = document.createElement('div');
            toast.id = 'image-path-toast';
            toast.style.cssText = 'position: fixed; top: 70px; left: 50%; transform: translateX(-50%); z-index: 10050; background: rgba(0, 0, 0, 0.96); color: #ffffff; border: 1.5px solid #38bdf8; border-radius: 16px; padding: 12px 16px; box-shadow: 0 8px 32px rgba(56, 189, 248, 0.4); backdrop-filter: blur(16px); display: flex; flex-direction: column; gap: 10px; align-items: center; max-width: 92vw; animation: toastFadeIn 0.25s cubic-bezier(0.16, 1, 0.3, 1);';

            let imagePreviewHtml = '';
            if (base64Data) {
                imagePreviewHtml = `<img src="${base64Data}" style="max-height: 80px; max-width: 100%; object-fit: contain; border-radius: 8px; border: 1px solid #334155; margin-top: 4px;" alt="Image Preview">`;
            }

            toast.innerHTML = `
                <div style="font-size: 13px; font-weight: 700; color: #38bdf8; display: flex; align-items: center; gap: 6px;">
                    <svg class="nav-icon" viewBox="0 0 24 24" style="color: #38bdf8; width: 16px; height: 16px;"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><polyline points="21 15 16 10 5 21"/></svg>
                    <span>🖼️ Raw Graphics Injected! Select Path Option:</span>
                </div>
                ${imagePreviewHtml}
                <div style="display: flex; gap: 6px; width: 100%; justify-content: center; flex-wrap: wrap;">
                    <button class="small-btn -primary" style="background: #0284c7; border-color: #38bdf8; font-weight: 700; display: inline-flex; align-items: center; gap: 4px;" onclick="insertImagePathToTerminal('${filepath}', '@')">
                        + @Path (agy)
                    </button>
                    <button class="small-btn -primary" style="background: #9333ea; border-color: #c084fc; font-weight: 700; display: inline-flex; align-items: center; gap: 4px;" onclick="insertImagePathToTerminal('${filepath}', '')">
                        + Path
                    </button>
                    <button class="small-btn" style="background: #334155;" onclick="if(navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText('${filepath}'); if(typeof showToast === 'function') showToast('Path text copied!'); document.getElementById('image-path-toast').remove();">
                        Copy Text
                    </button>
                    <button class="small-btn" style="background: #1e293b;" onclick="document.getElementById('image-path-toast').remove()">
                        ✕
                    </button>
                </div>
            `;

            document.body.appendChild(toast);
            setTimeout(() => {
                const t = document.getElementById('image-path-toast');
                if (t) t.remove();
            }, 12000);
        }

        async function sendTextToTerminal(text, autoExecute = false) {
            if (!text) return;
            const fullText = text + (autoExecute ? String.fromCharCode(13) : '');
            let sentViaSocket = false;
            
            // 1. Direct xterm.js PTY WebSocket Data Injection
            try {
                const termInst = getXtermInstance();
                if (termInst && termInst._core && termInst._core.coreService && typeof termInst._core.coreService.triggerData === 'function') {
                    termInst._core.coreService.triggerData(fullText);
                    sentViaSocket = true;
                } else if (termInst && typeof termInst.write === 'function' && typeof termInst.send === 'function') {
                    termInst.send(fullText);
                    sentViaSocket = true;
                }
            } catch(e) {}

            // 2. HTTP API Broker Injection fallback (ONLY if socket injection was unavailable)
            if (!sentViaSocket) {
                try {
                    if (autoExecute) {
                        await triggerAction('cmd:' + text);
                    } else {
                        await fetch('/api/action', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ action: 'send-text', text: text, socket: currentTmuxSocket })
                        });
                    }
                } catch (err) {}
            }
        }

        async function insertImagePathToTerminal(filepath, prefix = '') {
            const textToInsert = (prefix ? prefix : '') + filepath + ' ';
            await sendTextToTerminal(textToInsert, false);
            const t = document.getElementById('image-path-toast');
            if (t) t.remove();
            if (typeof showToast === 'function') {
                showToast("Filepath inserted to cursor!");
            }
        }

        async function uploadClipboardFile(file) {
            if (typeof showSwipeHUDToast === 'function') showSwipeHUDToast(`Uploading file: ${file.name}...`);
            else if (typeof showToast === 'function') showToast(`Uploading file: ${file.name}...`);
            try {
                const response = await fetch('/api/upload', {
                    method: 'POST',
                    headers: { 'X-File-Name': encodeURIComponent(file.name) },
                    body: file
                });
                const res = await response.json();
                if (res.status === 'ok') {
                    if (typeof showSwipeHUDToast === 'function') showSwipeHUDToast(`File saved to ~/Downloads`);
                    await sendTextToTerminal(res.path + ' ', false);
                } else {
                    if (typeof showSwipeHUDToast === 'function') showSwipeHUDToast(`File upload failed`);
                }
            } catch (err) {
                console.error("Failed to upload clipboard file:", err);
                if (typeof showSwipeHUDToast === 'function') showSwipeHUDToast('Failed to upload file');
            }
        }

        async function pasteClipboardToTerminal() {
            try {
                if (navigator.clipboard && navigator.clipboard.read) {
                    const items = await navigator.clipboard.read();
                    for (const item of items) {
                        for (const type of item.types) {
                            if (type.startsWith('image/')) {
                                const blob = await item.getType(type);
                                const reader = new FileReader();
                                reader.onload = (e) => {
                                    uploadClipboardImageBase64(e.target.result);
                                };
                                reader.readAsDataURL(blob);
                                if (typeof showSwipeHUDToast === 'function') {
                                    showSwipeHUDToast('Uploading image from clipboard...');
                                } else if (typeof showToast === 'function') {
                                    showToast('Uploading image from clipboard...');
                                }
                                return;
                            } else if (type !== 'text/plain' && type !== 'text/html') {
                                const blob = await item.getType(type);
                                const filename = 'clipboard_' + Date.now() + '_' + type.replace(/\//g, '_');
                                const file = new File([blob], filename, { type: type });
                                uploadClipboardFile(file);
                                return;
                            }
                        }
                    }
                }
            } catch (err) {
                console.warn("navigator.clipboard.read restricted/failed:", err);
            }

            let text = "";
            try {
                if (navigator.clipboard && navigator.clipboard.readText) {
                    text = await navigator.clipboard.readText();
                }
            } catch (err) {
                console.warn("Clipboard API restricted/denied:", err);
            }

            if (!text) {
                text = prompt("Paste Clipboard Text below:");
            }

            if (text) {
                await sendTextToTerminal(text, false);
                try {
                    await uploadClipboardText(text);
                } catch(e) {}
                if (typeof showSwipeHUDToast === 'function') {
                    showSwipeHUDToast('Pasted clipboard text to terminal & host');
                } else if (typeof showToast === 'function') {
                    showToast('Pasted clipboard text to terminal & host');
                }
            }
        }

        async function pasteClipboardToInput(inputId) {
            const inputElem = document.getElementById(inputId);
            if (!inputElem) return;

            let text = "";
            try {
                if (navigator.clipboard && navigator.clipboard.readText) {
                    text = await navigator.clipboard.readText();
                }
            } catch (err) {
                console.warn("Clipboard API restricted/denied:", err);
            }

            if (!text) {
                text = prompt("Paste iPhone Clipboard Text below:");
            }

            if (text) {
                const start = (inputElem.selectionStart !== null && inputElem.selectionStart !== undefined) ? inputElem.selectionStart : inputElem.value.length;
                const end = (inputElem.selectionEnd !== null && inputElem.selectionEnd !== undefined) ? inputElem.selectionEnd : inputElem.value.length;
                const val = inputElem.value;
                inputElem.value = val.substring(0, start) + text + val.substring(end);
                inputElem.focus();
                try { inputElem.setSelectionRange(start + text.length, start + text.length); } catch(e){}
                if (typeof autoResizeInput === 'function') autoResizeInput(inputElem);
                if (typeof updateLiveBufferUI === 'function') {
                    liveInputBuffer = inputElem.value;
                    updateLiveBufferUI();
                }
                if (typeof showSwipeHUDToast === 'function') {
                    showSwipeHUDToast('Pasted into input buffer');
                }
            }
        }

        let allProjectsCache = [];
        let currentProjectFilter = 'all';
        let pinnedProjectsList = [];
        try {
            pinnedProjectsList = JSON.parse(localStorage.getItem('syscontrol_pinned_projects') || '[]');
        } catch (e) {
            pinnedProjectsList = [];
        }

        function filterProjectLauncherList(filterType) {
            currentProjectFilter = filterType;
            const container = document.getElementById('project-launcher-list');
            if (!container || !allProjectsCache) return;

            ['all', 'agent', 'fav'].forEach(t => {
                const btn = document.getElementById(`proj-tab-${t}`);
                if (btn) {
                    if (t === filterType) {
                        btn.style.background = 'rgba(56, 189, 248, 0.25)';
                        btn.style.borderColor = '#38bdf8';
                        btn.style.color = '#38bdf8';
                    } else {
                        btn.style.background = 'rgba(30, 41, 59, 0.5)';
                        btn.style.borderColor = 'rgba(148, 163, 184, 0.2)';
                        btn.style.color = '#94a3b8';
                    }
                }
            });

            let filtered = allProjectsCache;
            if (filterType === 'agent') {
                filtered = allProjectsCache.filter(p => p.has_agents);
            } else if (filterType === 'fav') {
                filtered = allProjectsCache.filter(p => p.is_fav);
            }

            if (filtered.length === 0) {
                container.innerHTML = `<div style="text-align: center; color: #94a3b8; padding: 24px;">No ${filterType === 'agent' ? 'active agent' : (filterType === 'fav' ? 'favorite' : '')} projects found.</div>`;
                return;
            }

            container.innerHTML = filtered.map(p => {
                try {
                    return renderProjectCard(p);
                } catch (err) {
                    console.error("Failed to render project card:", p, err);
                    return '';
                }
            }).join('');
        }

        function openProjectPickerModal() {
            openProjectLauncherModal();
        }

        function togglePinProject(dirPath, dirName) {
            if (!Array.isArray(pinnedProjectsList)) pinnedProjectsList = [];
            const idx = pinnedProjectsList.findIndex(p => p && p.path === dirPath);
            if (idx >= 0) {
                pinnedProjectsList.splice(idx, 1);
                if (typeof showToast === 'function') showToast(`Unpinned project: ${dirName}`);
            } else {
                pinnedProjectsList.push({
                    name: dirName || dirPath.split('/').pop() || 'project',
                    path: dirPath
                });
                if (typeof showToast === 'function') showToast(`Pinned project: ${dirName}`);
            }
            localStorage.setItem('syscontrol_pinned_projects', JSON.stringify(pinnedProjectsList));
            if (typeof renderPinnedProjects === 'function') renderPinnedProjects();
            if (typeof filterProjectLauncherList === 'function') {
                filterProjectLauncherList(currentProjectFilter || 'all');
            }
        }

        function renderProjectCard(p) {
            if (!p) return '';
            const safePath = (p.path || '').replace(/'/g, "\\'").replace(/"/g, "&quot;");
            const safeName = (p.name || '').replace(/'/g, "\\'").replace(/"/g, "&quot;");
            const hasAg = p.has_agents;
            const cardBorder = hasAg ? 'border: 1.5px solid rgba(168, 85, 247, 0.55); box-shadow: 0 4px 20px rgba(168, 85, 247, 0.25);' : 'border: 1px solid rgba(56, 189, 248, 0.15);';
            const cardBg = hasAg ? 'background: linear-gradient(135deg, rgba(30, 27, 75, 0.8), rgba(0, 0, 0, 0.9));' : 'background: rgba(30, 41, 59, 0.7);';
            const titleIcon = '';
            const titleColor = hasAg ? '#e9d5ff' : '#f8fafc';
            
            let agentBadge = '';
            if (hasAg) {
                const summaryText = p.agent_summary || `${p.agent_count} Active`;
                const badgeColor = p.has_working ? 'background: rgba(34, 197, 94, 0.2); border: 1px solid rgba(34, 197, 94, 0.4); color: #4ade80;' : 'background: rgba(168, 85, 247, 0.2); border: 1px solid rgba(168, 85, 247, 0.4); color: #c084fc;';
                agentBadge = `<span style="font-size: 10px; font-weight: 700; padding: 2px 8px; border-radius: 12px; ${badgeColor}">${summaryText}</span>`;
            }

            let agentSessionsRow = '';
            if (hasAg && p.agents && p.agents.length > 0) {
                const sessNames = [...new Set(p.agents.map(a => a.session))].join(', ');
                agentSessionsRow = `
                    <div style="font-size: 10px; color: #a78bfa; font-family: monospace; background: rgba(139, 92, 246, 0.1); padding: 3px 6px; border-radius: 6px; display: flex; align-items: center; gap: 4px;">
                        <span>tmux:</span> <span style="color: #ddd6fe; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${sessNames}</span>
                    </div>
                `;
            }

            const firstTarget = (hasAg && p.agents && p.agents[0] && p.agents[0].target) ? (p.agents[0].target + '').replace(/'/g, "\\'") : '';
            const focusAgentBtn = (hasAg && firstTarget) ? `
                <button class="small-btn" style="padding: 4px 8px; font-size: 11px; background: linear-gradient(135deg, #8b5cf6, #6366f1); color: #ffffff; border: none; font-weight: 700; box-shadow: 0 2px 8px rgba(139, 92, 246, 0.4); white-space: nowrap; flex-shrink: 0;" onclick="launchProjectAction('${safePath}', 'focus-agent', '${firstTarget}')">Focus Agent</button>
            ` : '';

            const isPinned = Array.isArray(pinnedProjectsList) && pinnedProjectsList.some(item => item && item.path === p.path);
            const pinBtn = isPinned ? `
                <button class="small-btn" style="padding: 4px 8px; font-size: 11px; background: rgba(239, 68, 68, 0.2); color: #fca5a5; border: 1px solid #ef4444; white-space: nowrap; flex-shrink: 0;" onclick="togglePinProject('${safePath}', '${safeName}')">Unpin</button>
            ` : `
                <button class="small-btn" style="padding: 4px 8px; font-size: 11px; background: rgba(56, 189, 248, 0.2); color: #38bdf8; border: 1px solid #0284c7; white-space: nowrap; flex-shrink: 0;" onclick="togglePinProject('${safePath}', '${safeName}')">+ Pin</button>
            `;

            return `
                <div style="${cardBg} ${cardBorder} border-radius: 14px; padding: 10px 12px; display: flex; flex-direction: column; gap: 6px; transition: all 0.2s ease;">
                    <div style="display: flex; justify-content: space-between; align-items: center;">
                        <div style="display: flex; align-items: center; gap: 6px;">
                            <span style="font-weight: 800; color: ${titleColor}; font-size: 14px;">${titleIcon} ${p.name}</span>
                            ${p.is_fav && hasAg ? '<span style="font-size: 11px;">⭐</span>' : ''}
                        </div>
                        <div style="display: flex; align-items: center; gap: 6px;">
                            ${agentBadge}
                            <span style="font-size: 10px; color: #64748b;">${p.mtime_str || ''}</span>
                        </div>
                    </div>
                    <div style="font-size: 11px; color: #94a3b8; font-family: monospace; word-break: break-all;">${p.path}</div>
                    ${agentSessionsRow}
                    <div style="display: flex; gap: 6px; margin-top: 4px; overflow-x: auto; padding-bottom: 2px;">
                        ${pinBtn}
                        ${focusAgentBtn}
                        <button class="small-btn -primary" style="padding: 4px 8px; font-size: 11px; background: #0284c7; white-space: nowrap; flex-shrink: 0;" onclick="launchProjectAction('${safePath}', 'cd')" title="cd to project path in active pane">cd Pane</button>
                        <button class="small-btn" style="padding: 4px 8px; font-size: 11px; background: #0369a1; color: #ffffff; white-space: nowrap; flex-shrink: 0;" onclick="launchProjectAction('${safePath}', 'window')" title="Open new window auto-named '${safeName}'">Window (${safeName})</button>
                        <button class="small-btn" style="padding: 4px 8px; font-size: 11px; background: rgba(56, 189, 248, 0.2); color: #38bdf8; border: 1px solid #0284c7; white-space: nowrap; flex-shrink: 0;" onclick="promptLaunchNamedWindow('${safePath}', '${safeName}')" title="Prompt for custom window name">✏️ Name & Launch</button>
                        <button class="small-btn" style="padding: 4px 8px; font-size: 11px; background: rgba(168, 85, 247, 0.2); color: #c084fc; border: 1px solid #7c3aed; white-space: nowrap; flex-shrink: 0;" onclick="promptRenameActiveWindow('${safeName}')" title="Rename active window to '${safeName}'">🏷️ Rename Active</button>
                        <button class="small-btn" style="padding: 4px 8px; font-size: 11px; white-space: nowrap; flex-shrink: 0;" onclick="launchProjectAction('${safePath}', 'split')">Split</button>
                        <button class="small-btn" style="padding: 4px 8px; font-size: 11px; background: #7c3aed; white-space: nowrap; flex-shrink: 0;" onclick="launchProjectAction('${safePath}', 'agy')">agy</button>
                    </div>
                </div>
            `;
        }

        async function openProjectLauncherModal() {
            closeSidebar();
            let modal = document.getElementById('project-launcher-modal');
            if (!modal) {
                modal = document.createElement('div');
                modal.id = 'project-launcher-modal';
                modal.style.cssText = 'position: fixed; top: 0; left: 0; width: 100vw; height: 100dvh; background: rgba(0, 0, 0, 0.85); backdrop-filter: blur(12px); z-index: 10090; display: flex; flex-direction: column; justify-content: center; align-items: center; padding: clamp(6px, 1.5vw, 12px); box-sizing: border-box;';
                document.body.appendChild(modal);
            }
            modal.style.display = 'flex';
            modal.innerHTML = `
                <div style="background: rgba(0, 0, 0, 0.95); border: 1.5px solid #0284c7; border-radius: 20px; width: min(96vw, 540px); max-width: 100%; max-height: calc(100dvh - 20px); display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 12px 40px rgba(2, 132, 199, 0.4); box-sizing: border-box;">
                    <div style="padding: 14px 18px; background: rgba(2, 132, 199, 0.15); border-bottom: 1px solid rgba(56, 189, 248, 0.2); display: flex; justify-content: space-between; align-items: center; flex-shrink: 0;">
                        <div style="display: flex; align-items: center; gap: 8px;">
                            <span style="font-size: 15px; font-weight: 800; color: #38bdf8; display: flex; align-items: center; gap: 6px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color:#38bdf8; width: 18px; height: 18px; flex-shrink: 0;"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg> Smart Project & Window Naming Panel</span>
                        </div>
                        <button style="background: none; border: none; color: #94a3b8; font-size: 18px; cursor: pointer;" onclick="document.getElementById('project-launcher-modal').style.display='none'">✕</button>
                    </div>
                    
                    <!-- Quick Filter Bar -->
                    <div id="project-launcher-tabs" style="padding: 8px 12px; background: rgba(0, 0, 0, 0.6); border-bottom: 1px solid rgba(56, 189, 248, 0.1); display: flex; gap: 6px; overflow-x: auto; flex-shrink: 0;">
                        <button id="proj-tab-all" style="padding: 4px 10px; font-size: 11px; font-weight: 700; border-radius: 8px; border: 1px solid #38bdf8; background: rgba(56, 189, 248, 0.25); color: #38bdf8; cursor: pointer; white-space: nowrap; flex-shrink: 0;" onclick="filterProjectLauncherList('all')">All</button>
                        <button id="proj-tab-agent" style="padding: 4px 10px; font-size: 11px; font-weight: 700; border-radius: 8px; border: 1px solid rgba(168, 85, 247, 0.3); background: rgba(30, 41, 59, 0.5); color: #c084fc; cursor: pointer; white-space: nowrap; flex-shrink: 0;" onclick="filterProjectLauncherList('agent')">Agent Active</button>
                        <button id="proj-tab-fav" style="padding: 4px 10px; font-size: 11px; font-weight: 700; border-radius: 8px; border: 1px solid rgba(148, 163, 184, 0.2); background: rgba(30, 41, 59, 0.5); color: #94a3b8; cursor: pointer; white-space: nowrap; flex-shrink: 0;" onclick="filterProjectLauncherList('fav')">⭐ Favorites</button>
                    </div>

                    <div id="project-launcher-list" style="padding: 12px; flex: 1 1 auto; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 8px;">
                        <div style="text-align: center; color: #94a3b8; padding: 20px;">Scanning repositories & tmux agent status...</div>
                    </div>
                </div>
            `;

            try {
                const res = await fetch('/api/projects');
                const data = await res.json();
                if (data && data.projects) {
                    allProjectsCache = data.projects;
                    
                    const agCount = allProjectsCache.filter(p => p.has_agents).length;
                    const favCount = allProjectsCache.filter(p => p.is_fav).length;
                    
                    const tabAll = document.getElementById('proj-tab-all');
                    const tabAg = document.getElementById('proj-tab-agent');
                    const tabFav = document.getElementById('proj-tab-fav');
                    
                    if (tabAll) tabAll.innerText = `All (${allProjectsCache.length})`;
                    if (tabAg) tabAg.innerText = `Agent Active (${agCount})`;
                    if (tabFav) tabFav.innerText = `⭐ Favorites (${favCount})`;
                    
                    filterProjectLauncherList('all');
                } else {
                    document.getElementById('project-launcher-list').innerHTML = '<div style="text-align: center; color: #94a3b8; padding: 20px;">No projects found.</div>';
                }
            } catch (err) {
                console.error("Failed to load projects:", err);
            }
        }

        async function launchProjectAction(path, mode, targetAgent, customName) {
            const modal = document.getElementById('project-launcher-modal');
            if (modal) modal.style.display = 'none';
            await fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    action: 'launch-project',
                    path: path,
                    mode: mode,
                    target_agent: targetAgent || '',
                    custom_name: customName || ''
                })
            });
            if (typeof showToast === 'function') {
                const modeLabel = mode === 'focus-agent' ? 'FOCUSED AGENT' : mode.toUpperCase();
                showToast(modeLabel + " for " + (customName || path.split('/').pop()));
            }
        }

        function promptLaunchNamedWindow(path, defaultName) {
            const customName = prompt("Enter custom window title:", defaultName || path.split('/').pop() || 'project');
            if (customName !== null && customName.trim() !== '') {
                launchProjectAction(path, 'window', '', customName.trim());
            }
        }

        async function promptRenameActiveWindow(defaultName) {
            const newName = prompt("Rename active window to:", defaultName || '');
            if (newName !== null && newName.trim() !== '') {
                await fetch('/api/action', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        action: 'rename-tmux-window',
                        new_name: newName.trim()
                    })
                });
                if (typeof showToast === 'function') {
                    showToast("Renamed active window to '" + newName.trim() + "'");
                }
            }
        }

        async function uploadClipboardImageBase64(base64Data, mode = 'graphics') {
            try {
                const activeSock = (typeof currentTmuxSocket !== 'undefined' && currentTmuxSocket) ? currentTmuxSocket : 'default';
                const nodeMatch = window.location.pathname.match(/^\/node\/([^\/]+)/);
                const remoteHost = nodeMatch ? decodeURIComponent(nodeMatch[1]) : '';
                const payload = { image_base64: base64Data, socket: activeSock, mode: mode };
                if (remoteHost && remoteHost !== 'tp' && remoteHost !== 'local') {
                    payload.host = remoteHost;
                }
                const response = await fetch('/api/upload-clipboard-image', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                const result = await response.json();
                if (result && result.status === 'ok') {
                    // Inject \x16 via xterm.js over the exact websocket tied to this terminal pane
                    if (typeof showToast === 'function') {
                        showToast("📷 Image synced! Backend dispatched native Ctrl+V to tmux.");
                    }
                }
            } catch (err) {
                console.error("Failed to upload clipboard image:", err);
            }
        }

        async function uploadClipboardText(textData) {
            try {
                const activeSock = (typeof currentTmuxSocket !== 'undefined' && currentTmuxSocket) ? currentTmuxSocket : 'default';
                const response = await fetch('/api/upload-clipboard-text', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ text: textData, socket: activeSock })
                });
                const result = await response.json();
                if (result && result.status === 'ok') {
                    console.log("Text synced to host clipboard and tmux buffer.");
                }
            } catch (err) {
                console.error("Failed to sync clipboard text:", err);
            }
        }

        function handleImageFileSelect(event) {
            const file = event.target.files && event.target.files[0];
            if (file) {
                const reader = new FileReader();
                reader.onload = (e) => {
                    uploadClipboardImageBase64(e.target.result);
                };
                reader.readAsDataURL(file);
            }
            event.target.value = '';
        }

        document.addEventListener('paste', (e) => {
            if (e.clipboardData) {
                let hasHandledFile = false;
                
                // Handle files if available
                if (e.clipboardData.files && e.clipboardData.files.length > 0) {
                    const files = e.clipboardData.files;
                    for (let i = 0; i < files.length; i++) {
                        const file = files[i];
                        if (file.type.indexOf('image') !== -1) {
                            hasHandledFile = true;
                            const reader = new FileReader();
                            reader.onload = (evt) => {
                                uploadClipboardImageBase64(evt.target.result);
                            };
                            reader.readAsDataURL(file);
                        } else {
                            // Generic file upload
                            hasHandledFile = true;
                            uploadClipboardFile(file);
                        }
                    }
                } 
                // Fallback for items api
                else if (e.clipboardData.items) {
                    const items = e.clipboardData.items;
                    for (let i = 0; i < items.length; i++) {
                        if (items[i].type.indexOf('image') !== -1) {
                            hasHandledFile = true;
                            const blob = items[i].getAsFile();
                            if (blob) {
                                const reader = new FileReader();
                                reader.onload = (evt) => {
                                    uploadClipboardImageBase64(evt.target.result);
                                };
                                reader.readAsDataURL(blob);
                            }
                        }
                    }
                }

                if (hasHandledFile) {
                    e.preventDefault();
                }
            }
        });

        // Close Overlays when tapping/clicking anywhere outside
        document.addEventListener('pointerdown', (e) => {
            const topBar = document.getElementById('top-text-buffer-bar');
            const voiceBar = document.getElementById('voice-overlay-bar');
            const micBtn = document.getElementById('mic-fab-btn');
            const handle = document.getElementById('top-buffer-handle');

            if (topBar && topBar.classList.contains('active')) {
                if (!topBar.contains(e.target) && (!handle || !handle.contains(e.target))) {
                    toggleTopBufferOverlay(false);
                }
            }
            if (voiceBar && voiceBar.classList.contains('active')) {
                if (!voiceBar.contains(e.target) && !micBtn.contains(e.target)) {
                    toggleVoiceOverlay(false);
                }
            }
        });

        document.addEventListener('contextmenu', (e) => {
            if (e.target && typeof isExcludedTouchTarget === 'function' && !isExcludedTouchTarget(e.target)) {
                if (touchEngine.isResizeMode || (e.target.closest && e.target.closest('.xterm, .terminal, canvas, #terminal-container'))) {
                    e.preventDefault();
                }
            }
        });

        // --- Focus Guard & Native Blur Synchronizer ---
        let allowKeyboardOpen = false;
        let hasUserInteracted = false;
        ['touchstart', 'mousedown', 'keydown'].forEach(evt => {
            document.addEventListener(evt, () => hasUserInteracted = true, { passive: true, capture: true });
        });

        document.addEventListener('focusin', (e) => {
            const isTerminalInput = e.target && (
                e.target.classList.contains('xterm-helper-textarea') || 
                e.target.id === 'hidden-keyboard-trigger' ||
                (e.target.closest && e.target.closest('.xterm, .terminal, canvas, #terminal-container'))
            );

            if (isTerminalInput) {
                if (typeof hasUserInteracted === 'undefined' || !hasUserInteracted) return;
                
                const isMobile = ('ontouchstart' in window) || navigator.maxTouchPoints > 0;
                if (!allowKeyboardOpen) {
                    try {
                        if (isMobile) {
                            e.target.readOnly = true;
                            e.target.setAttribute('readonly', 'readonly');
                        }
                    } catch (err) {}
                    return;
                }

                isKeyboardActive = true;
                try {
                    e.target.readOnly = false;
                    e.target.removeAttribute('readonly');
                } catch (err) {}
                setKeyboardActiveState(true);
                setTimeout(updateViewportOffset, 50);
                setTimeout(updateViewportOffset, 200);
            } else if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA' || e.target.tagName === 'SELECT')) {
                // Non-terminal inputs, standard text fields, or select dropdowns (e.g. Swipe gesture select)
                // should NEVER trigger the terminal's custom visual offset or set isKeyboardActive=true.
                // This prevents layout transitions from de-synchronizing iOS native dropdown wheels
                // (which causes the stuck white selection bubble) and prevents the custom keyboard state
                // from getting stuck/staying elevated.
                isKeyboardActive = false;
                allowKeyboardOpen = false;
                setKeyboardActiveState(false, 0);
                fitTerminalToViewport();
            }
        });

        // Detect Native WebKit Keyboard Dismissal (e.g. URL Bar tap, native Done button)
        document.addEventListener('focusout', (e) => {
            if (e.target && (e.target.classList.contains('xterm-helper-textarea') || e.target.id === 'hidden-keyboard-trigger')) {
                setTimeout(() => {
                    const active = document.activeElement;
                    const sidebarElem = document.getElementById('sidebar');
                    if (sidebarElem && sidebarElem.classList.contains('active')) {
                        return;
                    }
                    if (!allowKeyboardOpen || !isKeyboardActive) {
                        closeMobileKeyboard();
                        return;
                    }
                    const isStillTerminalInput = active && (active.classList.contains('xterm-helper-textarea') || active.id === 'hidden-keyboard-trigger');
                    if (!isStillTerminalInput) {
                        // If they focused another input/textarea/select, let it happen
                        if (active && (active.tagName === 'INPUT' || active.tagName === 'TEXTAREA' || active.tagName === 'SELECT')) {
                            return;
                        }
                        // Otherwise, pull focus back to the terminal input to prevent keyboard from hiding
                        try {
                            e.target.focus();
                        } catch (err) {}
                    }
                }, 120);
            }
        });

        // Desktop-Only Shift + Double-Click Listener for Full Size Toggle (Normal double-click/double-tap fill disabled)
        document.addEventListener('dblclick', (e) => {
            const isDesktop = !('ontouchstart' in window) && window.innerWidth > 768;
            if (isDesktop && e.shiftKey) {
                toggleFullSizeMode();
                if (typeof showSwipeHUDToast === 'function') {
                    showSwipeHUDToast("Shift+DblClick: Toggled Fullsize Viewport");
                }
            }
        }, true);

        // --- Unified High-Precision Mobile Touch, Gesture & Tap Engine ---
        // --- Unified High-Precision Mobile Touch, Gesture & Tap Engine ---
        let touchEngine = {
            startX: 0,
            startY: 0,
            lastY: 0,
            lastX: 0,
            accumulator: 0,
            resizeAccumulatorX: 0,
            resizeAccumulatorY: 0,
            startTime: 0,
            touchCount: 1,
            touchId: null,
            hasMoved: false,
            lastTapTime: 0,
            lastTapPos: { x: 0, y: 0 },
            tapTimer: null,
            longHoldTimer: null,
            isResizeMode: false
        };

        function showPaneResizeOverlay(x, y) {
            let el = document.getElementById('pane-resize-overlay-hud');
            if (!el) {
                el = document.createElement('div');
                el.id = 'pane-resize-overlay-hud';
                el.style.cssText = 'position: fixed; z-index: 10005; pointer-events: none; transform: translate(-50%, -50%); border-radius: 50%; width: 72px; height: 72px; background: rgba(15,23,42,0.92); backdrop-filter: blur(8px); border: 1.5px solid #0284c7; box-shadow: 0 0 16px rgba(2,132,199,0.5); display: flex; align-items: center; justify-content: center; flex-direction: column; color: #ffffff; font-family: monospace; font-size: 10px; font-weight: bold; transition: opacity 0.15s ease;';
                el.innerHTML = '<div style="font-size: 11px; color: #38bdf8; line-height: 1;">▲</div><div style="display: flex; gap: 8px; align-items: center; line-height: 1;"><span style="color: #38bdf8; font-size: 11px;">◄</span><span style="font-size: 8px; color: #94a3b8; letter-spacing: 0.5px;">RESIZE</span><span style="color: #38bdf8; font-size: 11px;">►</span></div><div style="font-size: 11px; color: #38bdf8; line-height: 1;">▼</div>';
                document.body.appendChild(el);
            }
            el.style.left = x + 'px';
            el.style.top = y + 'px';
            el.style.display = 'flex';
            el.style.opacity = '1';
        }

        function updatePaneResizeOverlay(x, y) {
            const el = document.getElementById('pane-resize-overlay-hud');
            if (el) {
                el.style.left = x + 'px';
                el.style.top = y + 'px';
            }
        }

        function hidePaneResizeOverlay() {
            touchEngine.isResizeMode = false;
            if (touchEngine.longHoldTimer) {
                clearTimeout(touchEngine.longHoldTimer);
                touchEngine.longHoldTimer = null;
            }
            const el = document.getElementById('pane-resize-overlay-hud');
            if (el) {
                el.style.opacity = '0';
                el.style.display = 'none';
            }
        }

        function setGestureModeSetting(mode) {
            window.gestureModeSetting = mode;
            localStorage.setItem('syscontrol_gesture_mode', mode);
            const sel = document.getElementById('gesture-mode-select');
            if (sel && sel.value !== mode) sel.value = mode;
            if (mode !== 'tree' && mode !== 'tui_pass' && typeof TRIX_DEPTH_ORDER !== 'undefined' && TRIX_DEPTH_ORDER.includes(mode)) {
                trixNavState.depth = mode;
                try { localStorage.setItem('syscontrol_trix_depth', mode); } catch(e) {}
            }
            if (typeof showTrixGestureHUD === 'function') {
                showTrixGestureHUD(`Mode: ${mode.toUpperCase()}`);
            } else if (typeof window.showSwipeHUDToast === 'function') {
                window.showSwipeHUDToast(`Gesture Mode: [${mode.toUpperCase()}]`);
            }
        }

        function isExcludedTouchTarget(target) {
            if (!target) return false;
            if (target.closest && target.closest('.xterm, .terminal, canvas, #terminal-container, .xterm-helper-textarea, .xterm-viewport, .xterm-screen, #term-frame, body > iframe')) {
                return false;
            }
            if (target.ownerSVGElement || target.tagName === 'svg' || target.tagName === 'path' || target.tagName === 'polygon' || target.tagName === 'rect' || target.tagName === 'line' || target.tagName === 'circle') {
                target = (target.closest && target.closest('button, select, a, [id$="-btn"], .top-handle-btn, .key-btn, .cmd-chip, .action-btn, .small-btn, .proj-act-btn, #left-fab-column, #fab-column-container, #sidebar, #overlay, #top-app-header, .top-header-scroll-container')) || target.parentElement || target;
            }
            if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA') && !target.classList.contains('xterm-helper-textarea')) {
                return true;
            }
            if (target.closest && target.closest('button, select, .action-btn, .top-handle-btn, .key-btn, .cmd-chip, .small-btn, .proj-act-btn, .zoom-arrow-btn, [id$="-btn"], #left-fab-column, #fab-column-container, #sidebar, #overlay, #dictation-overlay-bar, #top-text-buffer-bar, #voice-overlay-bar, #project-launcher-modal, #session-manager-modal, #node-view-modal, .node-table-wrapper, #elevated-dpad, .modal, .drawer, #top-app-header, .top-header-scroll-container')) {
                return true;
            }
            return false;
        }


        // Universal Double-Click & Double-Tap Soft Keyboard Trigger
        document.addEventListener('dblclick', (e) => {
            if (touchEngine.longHoldTimer) {
                clearTimeout(touchEngine.longHoldTimer);
                touchEngine.longHoldTimer = null;
            }
            hidePaneResizeOverlay();

            if (e.target && isExcludedTouchTarget(e.target)) return;
            triggerMobileKeyboard(e);
        }, true);

        // Fallback Dismiss Listener for Pane Resize HUD
        document.addEventListener('click', (e) => {
            if (touchEngine.isResizeMode || (document.getElementById('pane-resize-overlay-hud') && document.getElementById('pane-resize-overlay-hud').style.display !== 'none')) {
                hidePaneResizeOverlay();
            }
        }, true);

        let pwaGlobalLastTapTime = 0;
        let pwaGlobalLastTapX = 0;
        let pwaGlobalLastTapY = 0;
        document.addEventListener('touchend', (e) => {
            if (e.target && isExcludedTouchTarget(e.target)) return;
            if (!e.changedTouches || e.changedTouches.length < 1) return;
            const t = e.changedTouches[0];
            const now = Date.now();
            const timeDiff = now - pwaGlobalLastTapTime;
            const dist = Math.hypot(t.clientX - pwaGlobalLastTapX, t.clientY - pwaGlobalLastTapY);
            if (timeDiff > 30 && timeDiff <= 450 && dist < 90) {
                pwaGlobalLastTapTime = 0;
                hidePaneResizeOverlay();
                triggerMobileKeyboard(e);
            } else {
                pwaGlobalLastTapTime = now;
                pwaGlobalLastTapX = t.clientX;
                pwaGlobalLastTapY = t.clientY;
            }
        }, { passive: true });

        window.addEventListener('touchstart', (e) => {
            resetFabActivityTimer();

            // Preemptively force readonly to prevent iOS Safari from popping up the soft keyboard
            // when xterm.js calls .focus() later in the touch event chain, unless explicitly allowed.
            if (!allowKeyboardOpen) {
                const isTerminal = e.target && (e.target.classList.contains('xterm-helper-textarea') || 
                                              (e.target.closest && e.target.closest('.xterm, .terminal, canvas, #terminal-container')));
                if (isTerminal) {
                    const now = Date.now();
                    // If this is potentially the second tap of a double-tap, do NOT set readonly.
                    // Safari caches the readonly state at touchstart and will refuse to pop the keyboard
                    // in touchend if the element started the touch as readonly.
                    if (typeof pwaGlobalLastTapTime !== 'undefined' && pwaGlobalLastTapTime > 0 && (now - pwaGlobalLastTapTime < 500)) {
                        // Explicitly remove readonly so Safari allows the keyboard popup!
                        // If we just skipped it, it would still be true from the first tap.
                        const txt = document.querySelector('.xterm-helper-textarea');
                        if (txt) {
                            try {
                                txt.readOnly = false;
                                txt.removeAttribute('readonly');
                            } catch(err){}
                        }
                    } else {
                        const txt = document.querySelector('.xterm-helper-textarea');
                        if (txt) {
                            try {
                                txt.readOnly = true;
                                txt.setAttribute('readonly', 'readonly');
                            } catch(err){}
                        }
                    }
                }
            }

            if (!e.touches || e.touches.length < 1) return;

            touchEngine.touchCount = e.touches.length;
            const touch = e.touches[0];
            touchEngine.touchId = touch.identifier;
            touchEngine.startX = touch.clientX;
            touchEngine.startY = touch.clientY;
            touchEngine.lastY = touch.clientY;
            touchEngine.lastX = touch.clientX;
            touchEngine.accumulator = 0;
            touchEngine.resizeAccumulatorX = 0;
            touchEngine.resizeAccumulatorY = 0;
            touchEngine.startTime = Date.now();
            touchEngine.hasMoved = false;

            if (isExcludedTouchTarget(e.target)) {
                return;
            }

            if (touchEngine.longHoldTimer) clearTimeout(touchEngine.longHoldTimer);
            touchEngine.isResizeMode = false;

            touchEngine.longHoldTimer = setTimeout(() => {
                if (!touchEngine.hasMoved && touchEngine.startX > 0) {
                    touchEngine.isResizeMode = true;
                    if (navigator.vibrate) navigator.vibrate([45, 30, 45]);
                    if (typeof showSwipeHUDToast === 'function') {
                        showSwipeHUDToast("📐 Long-Press Active: Drag finger up/down/left/right to resize pane");
                    }
                    showPaneResizeOverlay(touchEngine.startX, touchEngine.startY);
                }
            }, 650);
        }, true);

        function getXtermInstance() {
            if (window.term && typeof window.term.scrollLines === 'function') return window.term;
            if (window.terminal && typeof window.terminal.scrollLines === 'function') return window.terminal;
            
            // Search inside the iframe! This is critical because ttyd runs in the iframe.
            const frame = document.getElementById('term-frame');
            if (frame && frame.contentWindow) {
                try {
                    const fw = frame.contentWindow;
                    if (fw.term && typeof fw.term.scrollLines === 'function') return fw.term;
                    if (fw.terminal && typeof fw.terminal.scrollLines === 'function') return fw.terminal;
                    
                    const fwXterm = fw.document.querySelector('.xterm');
                    if (fwXterm) {
                        if (fwXterm._core && fwXterm._core._terminal) return fwXterm._core._terminal;
                        if (fwXterm.terminal) return fwXterm.terminal;
                    }
                } catch(e) {}
            }

            const xtermEl = document.querySelector('.xterm');
            if (xtermEl) {
                if (xtermEl._core && xtermEl._core._terminal) {
                    window.term = xtermEl._core._terminal;
                    return window.term;
                }
                if (xtermEl.terminal) {
                    window.term = xtermEl.terminal;
                    return window.term;
                }
            }
            return null;
        }

        let isTouchScrollActive = false;
        let lastActionScrollTime = 0;

        function scrollTerminalLines(lineCount) {
            isTouchScrollActive = true;
            
            // 1. Direct DOM Viewport Scroll (Instant 60fps Drag, Never Freezes Pane)
            const viewport = document.querySelector('.xterm-viewport') || document.querySelector('#terminal-container');
            if (viewport) {
                try {
                    viewport.scrollTop += (lineCount * 25);
                } catch(e) {}
            }

            // 2. xterm.js instance scrollLines API call
            const termInst = getXtermInstance();
            if (termInst && typeof termInst.scrollLines === 'function') {
                try {
                    termInst.scrollLines(lineCount);
                } catch (e) {}
            }

            if (typeof showSwipeHUDToast === 'function') {
                const now = Date.now();
                if (now - lastActionScrollTime > 300) {
                    lastActionScrollTime = now;
                    showSwipeHUDToast(lineCount < 0 ? '📜 Scroll Up' : '📜 Scroll Down');
                }
            }
        }

        function snapTerminalToBottom() {
            isTouchScrollActive = false;
            const viewport = document.querySelector('.xterm-viewport') || document.querySelector('#terminal-container');
            if (viewport) {
                try {
                    viewport.scrollTop = viewport.scrollHeight;
                } catch (e) {}
            }
            const termInst = getXtermInstance();
            if (termInst && typeof termInst.scrollToBottom === 'function') {
                try {
                    termInst.scrollToBottom();
                } catch (e) {}
            }
            triggerAction('tmux-scroll-bottom');
        }

        async function testScrollFunc(mode) {
            const logEl = document.getElementById('scroll-test-log');
            if (logEl) logEl.textContent = `Testing [${mode}]...`;

            try {
                if (mode === 'js-up') {
                    scrollTerminalLines(-5);
                    if (logEl) logEl.textContent = `1. JS Local Scroll Up`;
                } else if (mode === 'js-down') {
                    scrollTerminalLines(5);
                    if (logEl) logEl.textContent = `2. JS Local Scroll Dn`;
                } else if (mode === 'api-up') {
                    scrollTerminalLines(-5);
                    const activeSock = (typeof currentTmuxSocket !== 'undefined' && currentTmuxSocket) ? currentTmuxSocket : 'default';
                    const res = await fetch('/api/action', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ action: 'tmux-scroll-up', socket: activeSock })
                    });
                    const d = await res.json();
                    if (logEl) logEl.textContent = d.success ? `3. API Up OK [${activeSock}]` : `3. API Up Fail: ${d.message || 'Error'}`;
                } else if (mode === 'api-down') {
                    scrollTerminalLines(5);
                    const activeSock = (typeof currentTmuxSocket !== 'undefined' && currentTmuxSocket) ? currentTmuxSocket : 'default';
                    const res = await fetch('/api/action', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ action: 'tmux-scroll-down', socket: activeSock })
                    });
                    const d = await res.json();
                    if (logEl) logEl.textContent = d.success ? `4. API Dn OK [${activeSock}]` : `4. API Dn Fail: ${d.message || 'Error'}`;
                } else if (mode === 'cancel') {
                    snapTerminalToBottom();
                    const activeSock = (typeof currentTmuxSocket !== 'undefined' && currentTmuxSocket) ? currentTmuxSocket : 'default';
                    await fetch('/api/action', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ action: 'tmux-scroll-cancel', socket: activeSock })
                    });
                    if (logEl) logEl.textContent = `5. Exit CopyMode (Unfrozen)`;
                }
            } catch(err) {
                if (logEl) logEl.textContent = `Err: ${err.message}`;
            }
        }
        window.testScrollFunc = testScrollFunc;


        window.addEventListener('touchmove', (e) => {
            if (!touchEngine.startX || !e.touches || e.touches.length < 1) return;

            let touch = e.touches[0];
            if (touchEngine.touchId !== null) {
                for (let i = 0; i < e.touches.length; i++) {
                    if (e.touches[i].identifier === touchEngine.touchId) {
                        touch = e.touches[i];
                        break;
                    }
                }
            }

            const currentX = touch.clientX;
            const currentY = touch.clientY;
            const deltaX = Math.abs(currentX - touchEngine.startX);
            const deltaY = Math.abs(currentY - touchEngine.startY);

            if (deltaX > 10 || deltaY > 10) {
                if (!touchEngine.isResizeMode && touchEngine.longHoldTimer) {
                    clearTimeout(touchEngine.longHoldTimer);
                    touchEngine.longHoldTimer = null;
                }
                touchEngine.hasMoved = true;
            }

            // Real-Time Long-Press Pane Resize Drag Engine
            if (touchEngine.isResizeMode) {
                const stepX = currentX - (touchEngine.lastX || currentX);
                const stepY = currentY - (touchEngine.lastY || currentY);
                touchEngine.lastX = currentX;
                touchEngine.lastY = currentY;

                touchEngine.resizeAccumulatorX += stepX;
                touchEngine.resizeAccumulatorY += stepY;

                const threshold = 22;
                if (Math.abs(touchEngine.resizeAccumulatorX) >= threshold) {
                    if (touchEngine.resizeAccumulatorX > 0) {
                        triggerAction('tmux-resize-r');
                    } else {
                        triggerAction('tmux-resize-l');
                    }
                    touchEngine.resizeAccumulatorX = 0;
                }
                if (Math.abs(touchEngine.resizeAccumulatorY) >= threshold) {
                    if (touchEngine.resizeAccumulatorY > 0) {
                        triggerAction('tmux-resize-d');
                    } else {
                        triggerAction('tmux-resize-u');
                    }
                    touchEngine.resizeAccumulatorY = 0;
                }
                updatePaneResizeOverlay(currentX, currentY);
                return;
            }

            // Real-Time Non-Freezing Touch Drag Engine
            if (isExcludedTouchTarget(e.target) === false) {
                if (e.cancelable) e.preventDefault();
                const diffY = touchEngine.lastY - currentY;
                touchEngine.lastY = currentY;
                touchEngine.lastX = currentX;

                touchEngine.scrollAccumulator = (touchEngine.scrollAccumulator || 0) + diffY;

                const viewport = document.querySelector('.xterm-viewport');
                if (viewport) {
                    viewport.scrollTop += diffY;
                }

                if (Math.abs(touchEngine.scrollAccumulator) >= 8) {
                    const isUp = touchEngine.scrollAccumulator < 0;
                    touchEngine.scrollAccumulator = 0;
                    scrollTerminalLines(isUp ? -3 : 3);
                    const now = Date.now();
                    if (now - (window._lastTouchScrollApiTime || 0) > 100) {
                        window._lastTouchScrollApiTime = now;
                        if (typeof triggerAction === 'function') {
                            triggerAction(isUp ? 'scroll-up' : 'scroll-down');
                        }
                    }
                }
            }
        }, { capture: true, passive: false });


        window.addEventListener('touchend', (e) => {
            if (touchEngine.longHoldTimer) {
                clearTimeout(touchEngine.longHoldTimer);
                touchEngine.longHoldTimer = null;
            }


            if (touchEngine.isResizeMode) {
                touchEngine.isResizeMode = false;
                hidePaneResizeOverlay();
                if (typeof showSwipeHUDToast === 'function') {
                    showSwipeHUDToast("Pane Resize Mode Ended");
                }
                return;
            }

            if (!touchEngine.startX || !e.changedTouches || e.changedTouches.length < 1) {
                touchEngine.startX = 0;
                return;
            }

            if (isExcludedTouchTarget(e.target)) {
                touchEngine.startX = 0;
                return;
            }

            let touch = e.changedTouches[0];
            if (touchEngine.touchId !== null) {
                for (let i = 0; i < e.changedTouches.length; i++) {
                    if (e.changedTouches[i].identifier === touchEngine.touchId) {
                        touch = e.changedTouches[i];
                        break;
                    }
                }
            }

            const endX = touch.clientX;
            const endY = touch.clientY;
            const deltaX = endX - touchEngine.startX;
            const deltaY = endY - touchEngine.startY;
            const absX = Math.abs(deltaX);
            const absY = Math.abs(deltaY);
            const duration = Date.now() - touchEngine.startTime;
            
            const initialStartX = touchEngine.startX;
            touchEngine.startX = 0;

            if (isTouchScrollActive) {
                isTouchScrollActive = false;
            }

            // 1. VERTICAL EDGE / 2-FINGER SWIPE: Trix Tree Depth Drill (Node <-> Socket <-> Session <-> Window <-> Pane)
            const isRightEdge = initialStartX >= (window.innerWidth - 36);
            if ((isRightEdge || touchEngine.touchCount >= 2) && absY > 45 && absY > absX * 1.25 && duration < 750) {
                triggerHaptic('swipe');
                if (typeof stepTrixDepth === 'function') {
                    stepTrixDepth(deltaY < 0 ? 1 : -1);
                }
                return;
            }

            // 2. HORIZONTAL SWIPE GESTURE: Trix Tree Nav / Node / Socket / Session / Window / Pane
            if (absX > 38 && absX > absY * 1.15 && duration < 750) {
                if (window._edgeSwipeHandledAt && (Date.now() - window._edgeSwipeHandledAt) < 450) {
                    return;
                }
                const dir = deltaX < 0 ? 'next' : 'prev';
                triggerHaptic('swipe');

                // Edge Swipes (<28px from left/right screen edge) or 2-Finger Swipes cycle active level or session
                const isEdgeSwipe = (initialStartX < 28 || initialStartX > (window.innerWidth - 28));

                if (touchEngine.touchCount >= 2 || isEdgeSwipe) {
                    if (typeof cycleTrixLevel === 'function') {
                        cycleTrixLevel(dir, (window.gestureModeSetting === 'tree') ? trixNavState.depth : 'session');
                    } else {
                        switchTmuxSession(dir);
                    }
                } else {
                    if (window.isSwipeNavEnabled === false) return;
                    const mode = window.gestureModeSetting || 'session';
                    if (mode === 'tui_pass') {
                        triggerAction(deltaX < 0 ? 'key-right' : 'key-left');
                    } else if (mode === 'tree' && typeof cycleTrixLevel === 'function') {
                        cycleTrixLevel(dir, trixNavState.depth);
                    } else if (typeof cycleTrixLevel === 'function' && ['node', 'socket', 'session', 'window', 'pane'].includes(mode)) {
                        cycleTrixLevel(dir, mode);
                    } else if (mode === 'session') {
                        switchTmuxSession(dir);
                    } else if (mode === 'node') {
                        if (typeof switchTmuxNode === 'function') switchTmuxNode(dir);
                    } else if (mode === 'pane') {
                        switchTmuxPane(dir);
                    } else {
                        switchTmuxWindow(dir);
                    }
                }
                return;
            }

            // 2. SINGLE TAP / DOUBLE TAP DETECTOR
            if (!touchEngine.hasMoved && duration < 350) {
                const now = Date.now();
                const timeDiff = now - touchEngine.lastTapTime;
                const tapDist = Math.hypot(endX - touchEngine.lastTapPos.x, endY - touchEngine.lastTapPos.y);

                if (touchEngine.tapTimer) {
                    clearTimeout(touchEngine.tapTimer);
                    touchEngine.tapTimer = null;
                }

                if (timeDiff > 30 && timeDiff <= 450 && tapDist < 90) {
                    // DOUBLE TAP -> Launch Soft Keyboard & Input Buffer
                    touchEngine.lastTapTime = 0;
                    triggerMobileKeyboard(e);
                } else {
                    // SINGLE TAP -> Defer single-tap dismiss actions by 250ms so a 2nd tap can trigger double-tap without interference
                    touchEngine.lastTapTime = now;
                    touchEngine.lastTapPos = { x: endX, y: endY };

                    touchEngine.tapTimer = setTimeout(() => {
                        touchEngine.lastTapTime = 0;
                        touchEngine.tapTimer = null;
                        if (!allowKeyboardOpen) {
                            setKeyboardActiveState(false, 0);
                        }
                        if (typeof autoExitCopyModeTimer !== 'undefined' && autoExitCopyModeTimer) {
                            clearTimeout(autoExitCopyModeTimer);
                            autoExitCopyModeTimer = null;
                        }
                        snapTerminalToBottom();
                        closeSidebar();
                        resetUiIdleTimer();
                    }, 250);
                }
            }
        }, { passive: true });

        // --- Desktop & Laptop Trackpad / Mouse Wheel Scroll Listener ---
        let wheelThrottleTimer = null;
        window.addEventListener('wheel', (e) => {
            const target = e.target;
            if (isExcludedTouchTarget(target)) return;

            if (Math.abs(e.deltaY) > 6) {
                if (wheelThrottleTimer) return;
                wheelThrottleTimer = setTimeout(() => { wheelThrottleTimer = null; }, 100);

                if (e.deltaY < 0) {
                    scrollTerminalLines(-3);
                    if (typeof triggerAction === 'function') triggerAction('scroll-up');
                } else {
                    scrollTerminalLines(3);
                    if (typeof triggerAction === 'function') triggerAction('scroll-down');
                }
            }
        }, { passive: true });

        const TRIX_DEPTH_ORDER = ['node', 'socket', 'session', 'window', 'pane'];
        window.trixNavState = {
            node: (function() {
                const p = window.location.pathname.split('/');
                return (p.length > 2 && p[1] === 'node') ? decodeURIComponent(p[2]) : (localStorage.getItem('syscontrol_active_node') || 'local');
            })(),
            socket: localStorage.getItem('syscontrol_active_socket') || 'default',
            session: localStorage.getItem('syscontrol_active_session') || 'main',
            window: '',
            pane: '',
            depth: localStorage.getItem('syscontrol_trix_depth') || 'session',
            nodes: [],
            sockets: [],
            sessions: [],
            windows: [],
            panes: []
        };

        function _trixEscapeHtml(s) {
            return String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
        }

        function showTrixGestureHUD(subtitle) {
            const hud = document.getElementById('trix-gesture-hud');
            const pathEl = document.getElementById('trix-gesture-hud-path');
            const sibEl = document.getElementById('trix-gesture-hud-siblings');
            if (!hud || !pathEl || !sibEl) return;

            const st = window.trixNavState;
            const depth = st.depth || 'session';
            const segments = [
                { key: 'node', label: 'NODE', val: st.node || 'local' },
                { key: 'socket', label: 'SOCK', val: st.socket || 'default' },
                { key: 'session', label: 'SESS', val: st.session || 'main' },
                { key: 'window', label: 'WIN', val: st.window ? st.window.split(':').slice(1).join(':') : '0' },
                { key: 'pane', label: 'PANE', val: st.pane || '0' }
            ];
            pathEl.innerHTML = segments.map((seg, i) => {
                const isActive = seg.key === depth;
                const style = isActive
                    ? 'background:#0284c7;color:#ffffff;padding:2px 7px;border-radius:6px;font-weight:800;border:1px solid #7dd3fc;'
                    : 'color:#94a3b8;padding:2px 4px;';
                const sep = i < segments.length - 1 ? '<span style="color:#475569;">›</span>' : '';
                return `<span style="${style}">${seg.label}:${_trixEscapeHtml(seg.val)}</span>${sep}`;
            }).join('');

            let list = [];
            let curVal = '';
            if (depth === 'node') {
                list = (st.nodes || []).map(n => n.hostname);
                curVal = st.node;
            } else if (depth === 'socket') {
                list = st.sockets || [];
                curVal = st.socket;
            } else if (depth === 'session') {
                list = (st.sessions || []).map(s => s.name);
                curVal = st.session;
            } else if (depth === 'window') {
                list = (st.windows || []).map(w => w.id || `${w.session}:${w.index}`);
                curVal = st.window;
            } else if (depth === 'pane') {
                list = (st.panes || []).map(p => `${p.session}:${p.win_index}.${p.pane_index}`);
                curVal = st.pane;
            }
            if (list.length > 0) {
                const idx = Math.max(0, list.indexOf(curVal));
                const prev = list[(idx - 1 + list.length) % list.length];
                const cur = list[idx];
                const next = list[(idx + 1) % list.length];
                const sibText = list.length > 1
                    ? `◀ ${_trixEscapeHtml(prev)}  |  [${_trixEscapeHtml(cur)}]  |  ${_trixEscapeHtml(next)} ▶`
                    : `[${_trixEscapeHtml(cur)}]`;
                sibEl.innerHTML = (subtitle ? `${_trixEscapeHtml(subtitle)} · ` : '') + sibText;
            } else {
                sibEl.textContent = subtitle || `Depth: ${depth.toUpperCase()}`;
            }

            hud.style.opacity = '1';
            hud.style.transform = 'translateX(-50%) translateY(0)';
            if (window._trixHudTimer) clearTimeout(window._trixHudTimer);
            window._trixHudTimer = setTimeout(() => {
                hud.style.opacity = '0';
                hud.style.transform = 'translateX(-50%) translateY(-10px)';
            }, 1900);
        }

        function stepTrixDepth(delta) {
            const cur = window.trixNavState.depth || 'session';
            let idx = TRIX_DEPTH_ORDER.indexOf(cur);
            if (idx === -1) idx = 2;
            const nextIdx = Math.max(0, Math.min(TRIX_DEPTH_ORDER.length - 1, idx + delta));
            const nextDepth = TRIX_DEPTH_ORDER[nextIdx];
            window.trixNavState.depth = nextDepth;
            try { localStorage.setItem('syscontrol_trix_depth', nextDepth); } catch(e) {}
            const arrow = delta > 0 ? '▼ Drill In' : '▲ Drill Out';
            showTrixGestureHUD(`${arrow}: ${nextDepth.toUpperCase()}`);
            if (typeof updateTmuxWindowPillBar === 'function') updateTmuxWindowPillBar();
        }

        async function navigateTrixTree(opts = {}) {
            const st = window.trixNavState;
            const targetNode = opts.node !== undefined ? opts.node : st.node;
            const targetSock = opts.socket !== undefined ? opts.socket : (currentTmuxSocket || st.socket || 'default');
            const targetSess = opts.session !== undefined ? opts.session : st.session;
            const targetWin = opts.window !== undefined ? opts.window : '';
            const targetPane = opts.pane !== undefined ? opts.pane : '';

            st.node = targetNode || 'local';
            st.socket = targetSock || 'default';
            if (targetSess) st.session = targetSess;
            if (targetWin) st.window = targetWin;
            if (targetPane) st.pane = targetPane;
            currentTmuxSocket = st.socket;
            try {
                localStorage.setItem('syscontrol_active_node', st.node);
                localStorage.setItem('syscontrol_active_socket', st.socket);
                if (st.session) localStorage.setItem('syscontrol_active_session', st.session);
            } catch(e) {}

            let action = 'tmux-switch-session';
            if (targetPane) action = 'tmux-select-pane';
            else if (targetWin) action = 'tmux-select-window';

            await fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    action: action,
                    node: st.node,
                    socket: st.socket,
                    session: st.session,
                    window_id: targetWin || undefined,
                    pane_id: targetPane || undefined
                })
            });

            if (history.pushState && opts.node !== undefined) {
                const url = (st.node === 'local' || st.node === 'tp') ? '/' : ('/node/' + encodeURIComponent(st.node));
                try { history.pushState({ node: st.node }, '', url); } catch(e) {}
            }
            if (typeof updateActiveNodeBadge === 'function') updateActiveNodeBadge();
            if (typeof updateTmuxWindowPillBar === 'function') await updateTmuxWindowPillBar();
            try { document.getElementById('term-frame')?.contentWindow?.focus(); } catch(e) {}
        }

        async function cycleTrixLevel(dir, forcedDepth) {
            const st = window.trixNavState;
            const depth = forcedDepth || st.depth || 'session';
            const step = dir === 'next' ? 1 : -1;
            const arrow = dir === 'next' ? '▶' : '◀';

            if (depth === 'node') {
                await switchTmuxNode(dir);
                showTrixGestureHUD(`${arrow} Node`);
                return;
            }
            if (depth === 'socket') {
                let socks = st.sockets || [];
                if (socks.length <= 1) {
                    const r = await fetch('/api/nodes/sockets?node=' + encodeURIComponent(st.node || 'local')).then(x => x.json()).catch(() => null);
                    const nObj = (r && r.nodes) ? (r.nodes.find(n => (n.hostname || '').toLowerCase() === (st.node || '').toLowerCase()) || r.nodes.find(n => n.is_self)) : null;
                    if (nObj && nObj.sockets) socks = nObj.sockets.map(s => s.socket_name);
                }
                if (socks.length === 0) socks = ['default'];
                const idx = Math.max(0, socks.indexOf(st.socket || 'default'));
                const nextSock = socks[(idx + step + socks.length) % socks.length];
                const r2 = await fetch('/api/action', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ action: dir === 'next' ? 'tmux-next-socket' : 'tmux-prev-socket', node: st.node, socket: st.socket || 'default' })
                }).then(x => x.json()).catch(() => null);
                st.socket = nextSock;
                currentTmuxSocket = nextSock;
                try { localStorage.setItem('syscontrol_active_socket', nextSock); } catch(e) {}
                await updateTmuxWindowPillBar();
                showTrixGestureHUD(`${arrow} Socket: ${nextSock}`);
                return;
            }
            if (depth === 'session') {
                const sessNames = (st.sessions || []).map(s => s.name);
                if (sessNames.length > 0) {
                    const idx = Math.max(0, sessNames.indexOf(st.session));
                    const nextSess = sessNames[(idx + step + sessNames.length) % sessNames.length];
                    await navigateTrixTree({ session: nextSess, window: '', pane: '' });
                    showTrixGestureHUD(`${arrow} Session: ${nextSess}`);
                    return;
                }
                await switchTmuxSession(dir);
                showTrixGestureHUD(`${arrow} Session`);
                return;
            }
            if (depth === 'window') {
                const wins = (st.windows || []).filter(w => !st.session || w.session === st.session || (w.id || '').startsWith(st.session + ':'));
                if (wins.length > 0) {
                    const winIds = wins.map(w => w.id || `${w.session}:${w.index}`);
                    const idx = Math.max(0, winIds.indexOf(st.window));
                    const nextWin = winIds[(idx + step + winIds.length) % winIds.length];
                    await navigateTrixTree({ window: nextWin, pane: '' });
                    showTrixGestureHUD(`${arrow} Window: ${nextWin}`);
                    return;
                }
                await switchTmuxWindow(dir);
                showTrixGestureHUD(`${arrow} Window`);
                return;
            }
            if (depth === 'pane') {
                const panes = (st.panes || []).map(p => `${p.session}:${p.win_index}.${p.pane_index}`);
                if (panes.length > 0) {
                    const idx = Math.max(0, panes.indexOf(st.pane));
                    const nextPane = panes[(idx + step + panes.length) % panes.length];
                    await navigateTrixTree({ pane: nextPane });
                    showTrixGestureHUD(`${arrow} Pane: ${nextPane}`);
                    return;
                }
                await switchTmuxPane(dir);
                showTrixGestureHUD(`${arrow} Pane`);
            }
        }

        async function switchTmuxNode(dir) {
            try {
                const res = await fetch('/api/nodes/sockets');
                const data = await res.json();
                if (data.status === 'ok' && data.nodes && data.nodes.length > 0) {
                    let pathParts = window.location.pathname.split('/');
                    let targetNodeStr = pathParts.length > 2 && pathParts[1] === 'node' ? decodeURIComponent(pathParts[2]) : (window.trixNavState.node || 'local');
                    
                    let onlineNodes = data.nodes.filter(n => n.online || n.is_self || n.has_active_session);
                    if (onlineNodes.length === 0) onlineNodes = data.nodes;

                    let currentIndex = onlineNodes.findIndex(n => (n.hostname || '').toLowerCase() === targetNodeStr.toLowerCase());
                    if (currentIndex === -1) currentIndex = 0;
                    
                    if (dir === 'next') {
                        currentIndex = (currentIndex + 1) % onlineNodes.length;
                    } else {
                        currentIndex = (currentIndex - 1 + onlineNodes.length) % onlineNodes.length;
                    }
                    
                    const nextNode = onlineNodes[currentIndex];
                    window.trixNavState.node = nextNode.hostname;
                    try { localStorage.setItem('syscontrol_active_node', nextNode.hostname); } catch(e) {}
                    if (typeof showSwipeHUDToast === 'function') {
                        const arrow = dir === 'next' ? '▶' : '◀';
                        showSwipeHUDToast(`${arrow} Swiped to Node: [${nextNode.hostname}]`);
                    }
                    await switchNodeTTY(nextNode.hostname, nextNode.ip || '', false);
                }
            } catch (e) {
                console.error("Failed to swipe node", e);
            }
        }

        async function switchTmuxSession(dir) {
            const action = dir === 'next' ? 'tmux-next-session' : 'tmux-prev-session';
            try {
                const res = await fetch('/api/action', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ action: action, node: window.trixNavState.node, socket: currentTmuxSocket })
                });
                const data = await res.json();
                let sessName = data.message || data.session || 'tmux';
                window.trixNavState.session = sessName;
                const arrow = dir === 'next' ? '▶' : '◀';
                if (typeof window.showSwipeHUDToast === 'function') {
                    window.showSwipeHUDToast(`${arrow} Swiped to Session: [${sessName}] (${currentTmuxSocket})`);
                }
                if (typeof updateTmuxWindowPillBar === 'function') updateTmuxWindowPillBar();
            } catch (e) {
                const arrow = dir === 'next' ? '▶' : '◀';
                if (typeof window.showSwipeHUDToast === 'function') {
                    window.showSwipeHUDToast(`${arrow} Swiped ${dir.toUpperCase()} Session`);
                }
            }
        }

        async function switchTmuxWindow(dir) {
            const action = dir === 'next' ? 'tmux-next-window' : 'tmux-prev-window';
            await fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: action, node: window.trixNavState.node, socket: currentTmuxSocket })
            });
            const arrow = dir === 'next' ? '->' : '<-';
            if (typeof window.showSwipeHUDToast === 'function') {
                window.showSwipeHUDToast(`${arrow} Swiped ${dir.toUpperCase()} Window`);
            }
            if (typeof updateTmuxWindowPillBar === 'function') updateTmuxWindowPillBar();
        }

        async function switchTmuxPane(dir) {
            const action = dir === 'next' ? 'tmux-next-pane' : 'tmux-prev-pane';
            await fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: action, node: window.trixNavState.node, socket: currentTmuxSocket })
            });
            const arrow = dir === 'next' ? '->' : '<-';
            if (typeof window.showSwipeHUDToast === 'function') {
                window.showSwipeHUDToast(`${arrow} Swiped ${dir.toUpperCase()} Pane`);
            }
            if (typeof updateTmuxWindowPillBar === 'function') updateTmuxWindowPillBar();
        }

        function renderTopLeftNodeSocketButtons() {
            const st = window.trixNavState || {};
            const nodeWrap = document.getElementById('top-left-node-buttons');
            const sockWrap = document.getElementById('top-left-socket-buttons');
            if (nodeWrap) {
                const nodes = (st.nodes && st.nodes.length > 0) ? st.nodes : [{ hostname: st.node || 'local', is_self: true }];
                const curNode = (st.node || 'local').toLowerCase();
                let nHtml = `<button class="top-handle-btn" onclick="cycleTrixLevel('prev', 'node'); event.stopPropagation();" title="Previous Node" style="padding: 4px 6px; border-color: #22c55e; color: #4ade80;">◀</button>`;
                nodes.forEach(n => {
                    const name = n.hostname || 'local';
                    const isActive = name.toLowerCase() === curNode || (curNode === 'local' && n.is_self);
                    const esc = _trixEscapeHtml(name).replace(/'/g, "\\'");
                    const style = isActive
                        ? 'padding: 4px 8px; border: 1.5px solid #22c55e; background: rgba(34, 197, 94, 0.24); color: #86efac; font-weight: 800;'
                        : 'padding: 4px 7px; border: 1px solid rgba(34, 197, 94, 0.35); color: #94a3b8;';
                    nHtml += `<button class="top-handle-btn" onclick="navigateTrixTree({node: '${esc}', socket: 'default', session: 'main', window: '', pane: ''}); event.stopPropagation();" title="Switch to Node ${esc}" style="${style}">🖥 ${_trixEscapeHtml(name)}</button>`;
                });
                nHtml += `<button class="top-handle-btn" onclick="cycleTrixLevel('next', 'node'); event.stopPropagation();" title="Next Node" style="padding: 4px 6px; border-color: #22c55e; color: #4ade80;">▶</button>`;
                if (nodeWrap.innerHTML !== nHtml) nodeWrap.innerHTML = nHtml;
            }
            if (sockWrap) {
                const curSock = st.socket || currentTmuxSocket || 'default';
                const socks = (st.sockets && st.sockets.length > 0) ? st.sockets : [curSock];
                let sHtml = `<button class="top-handle-btn" onclick="cycleTrixLevel('prev', 'socket'); event.stopPropagation();" title="Previous Socket" style="padding: 4px 6px; border-color: #38bdf8; color: #38bdf8;">◀</button>`;
                socks.forEach(sName => {
                    const isActive = sName === curSock;
                    const esc = _trixEscapeHtml(sName).replace(/'/g, "\\'");
                    const style = isActive
                        ? 'padding: 4px 8px; border: 1.5px solid #38bdf8; background: rgba(56, 189, 248, 0.24); color: #7dd3fc; font-weight: 800;'
                        : 'padding: 4px 7px; border: 1px solid rgba(56, 189, 248, 0.35); color: #94a3b8;';
                    sHtml += `<button class="top-handle-btn" onclick="switchActiveTmuxSocket('${esc}'); event.stopPropagation();" title="Switch to Socket ${esc}" style="${style}">🔌 ${_trixEscapeHtml(sName)}</button>`;
                });
                sHtml += `<button class="top-handle-btn" onclick="cycleTrixLevel('next', 'socket'); event.stopPropagation();" title="Next Socket" style="padding: 4px 6px; border-color: #38bdf8; color: #38bdf8;">▶</button>`;
                if (sockWrap.innerHTML !== sHtml) sockWrap.innerHTML = sHtml;
            }
        }

        async function selectTrixPane(paneId) {
            await navigateTrixTree({ pane: paneId });
        }

        async function updateTmuxWindowPillBar() {
            try {
                const st = window.trixNavState;
                const activeSock = currentTmuxSocket || st.socket || 'default';
                const pathParts = window.location.pathname.split('/');
                const urlNode = (pathParts.length > 2 && pathParts[1] === 'node') ? decodeURIComponent(pathParts[2]) : '';
                const activeNode = urlNode || st.node || 'local';

                const [hierRes, socketsRes] = await Promise.all([
                    fetch('/api/tmux/hierarchy?node=' + encodeURIComponent(activeNode) + '&socket=' + encodeURIComponent(activeSock)).then(r => r.json()).catch(() => null),
                    fetch('/api/nodes/sockets?node=' + encodeURIComponent(activeNode)).then(r => r.json()).catch(() => null)
                ]);
                const bar = document.getElementById('tmux-window-pill-bar');
                if (!bar) return;

                const nodesList = (socketsRes && socketsRes.nodes) ? socketsRes.nodes : [];
                const onlineNodes = nodesList.filter(n => n.online || n.is_self || n.has_active_session);
                const nodeObj = nodesList.find(n => (n.hostname || '').toLowerCase() === activeNode.toLowerCase()) || nodesList.find(n => n.is_self) || nodesList[0];
                const resolvedNode = nodeObj ? nodeObj.hostname : activeNode;
                st.node = resolvedNode;
                st.nodes = onlineNodes.length > 0 ? onlineNodes : nodesList;

                let nodeSockets = (nodeObj && nodeObj.sockets) ? nodeObj.sockets.map(s => s.socket_name) : [];
                if (hierRes && Array.isArray(hierRes.sockets) && hierRes.sockets.length > 0) {
                    nodeSockets = hierRes.sockets;
                }
                if (nodeSockets.length === 0) nodeSockets = [activeSock];
                if (!nodeSockets.includes(activeSock)) nodeSockets.push(activeSock);
                st.sockets = nodeSockets;
                st.socket = activeSock;

                const sessions = (hierRes && hierRes.sessions) ? hierRes.sessions : [];
                const rawWins = (hierRes && hierRes.windows) ? hierRes.windows : [];
                const mainWins = rawWins.map(w => ({
                    id: `${w.session}:${w.index}`,
                    session: w.session,
                    index: w.index,
                    name: w.name,
                    active: !!w.active,
                    panes: parseInt(w.panes_count || '1', 10) || 1
                }));
                const panes = (hierRes && hierRes.panes) ? hierRes.panes : [];

                st.sessions = sessions;
                st.windows = mainWins;
                renderTopLeftNodeSocketButtons();

                if (hierRes === null) {
                    bar.innerHTML = `<div class="tty-window-pill" style="padding: 2px 8px; border: 1.5px solid #fbbf24; background: rgba(0, 0, 0, 0.85); display: inline-flex; align-items: center; gap: 6px;"><span style="color: #fbbf24;" class="pulse-anim">⚠️ Reconnecting...</span></div>`;
                    return;
                }

                const activeSession = sessions.find(s => s.attached) || sessions.find(s => s.name === st.session) || (sessions.length > 0 ? sessions[0] : (mainWins.length > 0 ? { name: mainWins[0].session } : { name: 'main' }));
                st.session = activeSession.name;
                const sessWins = mainWins.filter(w => w.session === activeSession.name);
                const activeWin = sessWins.find(w => w.active) || sessWins[0];
                st.window = activeWin ? activeWin.id : '';
                const winPanes = activeWin ? panes.filter(p => p.session === activeSession.name && String(p.win_index) === String(activeWin.index)) : [];
                st.panes = winPanes;
                const activePane = winPanes.find(p => p.active) || winPanes[0];
                st.pane = activePane ? `${activePane.session}:${activePane.win_index}.${activePane.pane_index}` : '';

                const depthLabel = (st.depth || 'session').slice(0, 4).toUpperCase();
                let html = `<div class="tty-window-pill" onclick="stepTrixDepth(1); event.stopPropagation();" style="padding: 2px 7px; border: 1px solid #a855f7; color: #d8b4fe; background: rgba(88, 28, 135, 0.35); font-size: 10px; font-weight: 800; cursor: pointer;" title="Trix Gesture Depth (Tap to drill down, Right-Edge vertical swipe to drill)">🌲 ${depthLabel}</div>`;

                // 1. Linked Node Dropdown
                if (st.nodes.length > 0) {
                    html += `
                        <div class="tty-window-pill node-selector-pill" style="padding: 2px 6px; border: 1.5px solid #22c55e; background: rgba(0, 0, 0, 0.85); display: inline-flex; align-items: center; gap: 3px;" title="Target Node (Swipe/Select)">
                            <span style="font-size: 10px; color: #4ade80; font-weight: 800;">🖥</span>
                            <select onchange="navigateTrixTree({node: this.value, socket: 'default', session: 'main', window: '', pane: ''}); event.stopPropagation();" style="background: transparent; color: #4ade80; border: none; font-size: 11px; font-weight: 800; outline: none; cursor: pointer; padding: 0;">
                                ${st.nodes.map(n => `<option value="${_trixEscapeHtml(n.hostname)}" ${n.hostname.toLowerCase() === resolvedNode.toLowerCase() ? 'selected' : ''} style="background: #000000; color: #f8fafc;">${_trixEscapeHtml(n.hostname)}${n.is_self ? ' ★' : ''}</option>`).join('')}
                            </select>
                        </div>
                        <span style="color: rgba(56, 189, 248, 0.45); font-weight: bold; margin: 0 2px;">›</span>
                    `;
                }

                // 2. Linked Socket Dropdown
                html += `
                    <div class="tty-window-pill socket-selector-pill" style="padding: 2px 6px; border: 1.5px solid #38bdf8; background: rgba(0, 0, 0, 0.85); display: inline-flex; align-items: center; gap: 3px;" title="Active tmux Socket Target">
                        <span style="font-size: 10px; color: #38bdf8; font-weight: 800;">🔌</span>
                        <select onchange="switchActiveTmuxSocket(this.value); event.stopPropagation();" style="background: transparent; color: #38bdf8; border: none; font-size: 11px; font-weight: 800; outline: none; cursor: pointer; padding: 0;">
                            ${nodeSockets.map(sName => `<option value="${_trixEscapeHtml(sName)}" ${sName === activeSock ? 'selected' : ''} style="background: #000000; color: #f8fafc;">${_trixEscapeHtml(sName)}</option>`).join('')}
                        </select>
                    </div>
                    <span style="color: rgba(56, 189, 248, 0.45); font-weight: bold; margin: 0 2px;">›</span>
                `;

                // 3. Linked Session Dropdown + Quick Session Pills
                if (sessions.length > 0) {
                    html += `
                        <div class="tty-window-pill session-selector-pill" style="padding: 2px 6px; border: 1.5px solid #f59e0b; background: rgba(0, 0, 0, 0.85); display: inline-flex; align-items: center; gap: 3px;" title="Active tmux Session">
                            <span style="font-size: 10px; color: #fbbf24; font-weight: 800;">📂</span>
                            <select onchange="switchTmuxSessionName(this.value, '${activeSock.replace(/'/g, "\\'")}'); event.stopPropagation();" style="background: transparent; color: #fbbf24; border: none; font-size: 11px; font-weight: 800; outline: none; cursor: pointer; padding: 0;">
                                ${sessions.map(s => `<option value="${_trixEscapeHtml(s.name)}" ${s.name === activeSession.name ? 'selected' : ''} style="background: #000000; color: #f8fafc;">${_trixEscapeHtml(s.name)} (${s.windows_count || 1}w)</option>`).join('')}
                            </select>
                        </div>
                        <span style="color: rgba(56, 189, 248, 0.45); font-weight: bold; margin: 0 2px;">›</span>
                    `;
                }

                // 4. Window Pills for Active Session
                html += sessWins.map(w => `
                    <div class="tty-window-pill ${w.active ? 'active' : ''}" onclick="selectTmuxWindow('${w.id}')">
                        <span>${w.active ? '<span class="status-dot -active"></span>' : '<span class="status-dot -idle"></span>'}</span>
                        <span>${w.index}:${_trixEscapeHtml(w.name)} ${w.panes > 1 ? '<span style="opacity:0.85; font-size:10px;">(' + w.panes + 'p)</span>' : ''}</span>
                    </div>
                `).join('');

                // 5. Linked Pane Selector (when split panes exist)
                if (winPanes.length > 1) {
                    html += `
                        <span style="color: rgba(56, 189, 248, 0.45); font-weight: bold; margin: 0 2px;">›</span>
                        <div class="tty-window-pill pane-selector-pill" style="padding: 2px 6px; border: 1px solid #ec4899; background: rgba(0, 0, 0, 0.85); display: inline-flex; align-items: center; gap: 3px;" title="Active Pane">
                            <span style="font-size: 10px; color: #f472b6; font-weight: 800;">◫</span>
                            <select onchange="selectTrixPane(this.value); event.stopPropagation();" style="background: transparent; color: #f472b6; border: none; font-size: 11px; font-weight: 800; outline: none; cursor: pointer; padding: 0;">
                                ${winPanes.map(p => {
                                    const pid = `${p.session}:${p.win_index}.${p.pane_index}`;
                                    return `<option value="${_trixEscapeHtml(pid)}" ${p.active ? 'selected' : ''} style="background: #000000; color: #f8fafc;">p${p.pane_index}:${_trixEscapeHtml(p.cmd || p.title || 'shell')}</option>`;
                                }).join('')}
                            </select>
                        </div>
                    `;
                }

                // 6. Action Buttons
                html += `
                    <div class="tty-window-pill add-btn" onclick="triggerAction('tmux-new-window')" title="Create New Tmux Window">+ Win</div>
                    <div class="tty-window-pill add-btn" onclick="openSessionManagerModal()" title="Create New Tmux Session">+ Sess</div>
                `;

                if (winPanes.length > 1) {
                    html += `
                        <div class="tty-window-pill pane-btn" onclick="switchTmuxPane('next')" title="Switch to Next Split Pane">Pane →</div>
                        <div class="tty-window-pill close-btn" onclick="triggerAction('tmux-kill-pane')" title="Close Active Split Pane">✕</div>
                    `;
                }

                bar.style.display = 'flex';
                if (bar.innerHTML !== html) bar.innerHTML = html;

                fetch('/api/tmux/is_fzf_active')
                    .then(r => r.json())
                    .then(d => { if (d && d.active) toggleFzfNavBar(true); })
                    .catch(() => {});
            } catch (e) {
                console.error('Error updating tmux window pill bar:', e);
            }
        }

        async function selectTmuxWindow(winId) {
            await navigateTrixTree({ window: winId, pane: '' });
        }

        async function updateAgentInboxBadge() {
            try {
                const res = await fetch('/api/agent/inbox');
                const data = await res.json();
                const badge = document.getElementById('agent-inbox-status-badge');
                if (!badge) return;

                if (data && data.status) {
                    const isWorking = data.status === 'working';
                    const isErrored = data.status === 'errored';
                    const icon = isWorking ? '<span class=\"status-dot -active\"></span>' : (isErrored ? '<span class=\"status-dot -danger\"></span>' : '<span class=\"status-dot -idle\"></span>');
                    const text = isWorking ? (data.latest_action ? data.latest_action.slice(0, 16) : 'Working') : (isErrored ? 'Error' : 'Idle');

                    badge.className = 'top-handle-btn ' + (isWorking ? '-highlight' : '');
                    badge.innerHTML = `${icon} Agent: ${text}`;
                    badge.title = data.detail;
                }
            } catch (err) {
                console.error("Failed to fetch agent status:", err);
            }
        }

        function bindIframeTouchGestures() {
            const frame = document.getElementById('term-frame');
            if (!frame) return;

            function attachListeners() {
                try {
                    const frameDoc = frame.contentDocument || frame.contentWindow?.document;
                    if (!frameDoc || frameDoc._gesturesBound) return;
                    frameDoc._gesturesBound = true;

                    let iframeTouchStartY = 0;
                    let iframeTouchStartX = 0;
                    let iframeAccumulator = 0;
                    let iframeEdgeSwipe = false;

                    frameDoc.addEventListener('touchstart', (e) => {
                        if (e.touches && e.touches.length === 1) {
                            const t = e.touches[0];
                            iframeTouchStartX = t.clientX;
                            iframeTouchStartY = t.clientY;
                            iframeAccumulator = 0;
                            iframeEdgeSwipe = (t.clientX <= 35);
                        }
                    }, { passive: true });

                    frameDoc.addEventListener('touchmove', (e) => {
                        if (!e.touches || e.touches.length !== 1) return;
                        const t = e.touches[0];
                        const deltaX = t.clientX - iframeTouchStartX;
                        const deltaY = t.clientY - iframeTouchStartY;

                        // Left Edge Horizontal Swipe -> Switch Tmux Windows
                        if (iframeEdgeSwipe && Math.abs(deltaX) > 55 && Math.abs(deltaY) < 45) {
                            iframeEdgeSwipe = false;
                            if (deltaX > 0) {
                                triggerAction('tmux-prev-window');
                            } else {
                                triggerAction('tmux-next-window');
                            }
                            return;
                        }

                        // Vertical Touch Drag -> Scroll Terminal Pane Up/Down
                        if (Math.abs(deltaY) > Math.abs(deltaX) && Math.abs(deltaY) > 4) {
                            if (e.cancelable) e.preventDefault();
                            
                            iframeAccumulator += (iframeTouchStartY - t.clientY);
                            iframeTouchStartY = t.clientY;

                            const stepPx = 10;
                            if (Math.abs(iframeAccumulator) >= stepPx) {
                                const isUp = iframeAccumulator < 0;
                                iframeAccumulator = 0;
                                scrollTerminalLines(isUp ? -3 : 3);

                                const now = Date.now();
                                if (now - (window._lastIframeScrollApiTime || 0) > 100) {
                                    window._lastIframeScrollApiTime = now;
                                    if (typeof triggerAction === 'function') {
                                        triggerAction(isUp ? 'scroll-up' : 'scroll-down');
                                    }
                                }
                            }
                        }
                    }, { passive: false });

                    frameDoc.addEventListener('touchend', () => {
                        scheduleAutoExitCopyMode();
                    }, { passive: true });

                } catch (err) {}
            }

            attachListeners();
            frame.addEventListener('load', attachListeners);
        }

        setInterval(updateAgentInboxBadge, 5000);
        setInterval(bindIframeTouchGestures, 1500);
        document.addEventListener('DOMContentLoaded', () => {
            window.currentTmuxSocket = 'default';
            localStorage.setItem('syscontrol_active_socket', 'default');
            updateTmuxWindowPillBar();
            updateAgentInboxBadge();
            bindIframeTouchGestures();

            const gestureSelect = document.getElementById('gesture-mode-select');
            if (gestureSelect && window.gestureModeSetting) {
                gestureSelect.value = window.gestureModeSetting;
            }
        });

        // Intercept focus on bottom dict-input in drawer to pop down top overlay (avoids keyboard overlap)
        document.addEventListener('DOMContentLoaded', () => {
            const fabColumn = document.getElementById('fab-column-container');
            const leftColumn = document.getElementById('left-fab-column');
            const dpad = document.getElementById('elevated-dpad');
            if (fabColumn) {
                fabColumn.addEventListener('click', (e) => e.stopPropagation());
                fabColumn.addEventListener('touchend', (e) => e.stopPropagation());
            }
            if (leftColumn) {
                leftColumn.addEventListener('click', (e) => e.stopPropagation());
                leftColumn.addEventListener('touchend', (e) => e.stopPropagation());
            }
            if (dpad) {
                dpad.addEventListener('click', (e) => e.stopPropagation());
                dpad.addEventListener('touchend', (e) => e.stopPropagation());
            }

            const hiddenInput = document.getElementById('hidden-keyboard-trigger');
            if (hiddenInput) {
                hiddenInput.addEventListener('input', (e) => {
                    const val = hiddenInput.value;
                    if (val) {
                        if (typeof sendTextToTerminal === 'function') {
                            sendTextToTerminal(val, false);
                        } else if (window.term && typeof window.term.send === 'function') {
                            window.term.send(val);
                        }
                    }
                    hiddenInput.value = '';
                });
                hiddenInput.addEventListener('keydown', (e) => {
                    if (e.key === 'Enter') {
                        sendTerminalEnterKey();
                        hiddenInput.value = '';
                    } else if (e.key === 'Escape') {
                        sendTerminalEscapeKey();
                    }
                });
            }

            // System Idle Ambient OLED Dark Saver Engine
        let idleTimer = null;
        let isIdleAmbientActive = false;
        let idleTimeoutMs = 120000;

        function resetIdleTimer() {
            if (isIdleAmbientActive) {
                wakeFromIdleAmbient();
            }
            clearTimeout(idleTimer);
            idleTimer = setTimeout(enterIdleAmbient, idleTimeoutMs);
        }

        function forceIdleAmbient() {
            closeSidebar();
            setTimeout(enterIdleAmbient, 100);
        }

        function enterIdleAmbient() {
            const overlay = document.getElementById('idle-ambient-overlay');
            if (overlay) {
                overlay.classList.add('active');
                isIdleAmbientActive = true;
                updateIdleClock();
            }
        }

        function wakeFromIdleAmbient() {
            const overlay = document.getElementById('idle-ambient-overlay');
            if (overlay) {
                overlay.classList.remove('active');
                isIdleAmbientActive = false;
            }
        }

        function updateIdleClock() {
            if (!isIdleAmbientActive) return;
            const clock = document.getElementById('idle-clock-display');
            if (clock) {
                const now = new Date();
                clock.textContent = now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
            }
            setTimeout(updateIdleClock, 1000);
        }

        ['pointerdown', 'mousemove', 'keydown', 'touchstart', 'scroll'].forEach(evt => {
            document.addEventListener(evt, resetIdleTimer, { passive: true });
        });
        resetIdleTimer();

        const dictInput = document.getElementById('dict-input');
            if (dictInput) {
                dictInput.addEventListener('focus', (e) => {
                    const topInput = document.getElementById('top-buffer-input');
                    if (topInput && dictInput.value) {
                        topInput.value = dictInput.value;
                    }
                    toggleTopBufferOverlay(true);
                });
            }
        });

        async function sendTabCompletion() {
            const input = document.getElementById('dict-input');
            let val = input.value.trim();
            if (val) {
                if (!val.includes(' ')) val = val.toLowerCase();
                await triggerAction('cmd:' + val + '\\t');
            } else {
                await triggerAction('cmd:\\t');
            }
            input.focus();
        }

        function clearDictationText() {
            const input = document.getElementById('dict-input');
            input.value = '';
            input.focus();
        }

        function clearLastWord() {
            const input = document.getElementById('dict-input');
            let text = input.value.trimEnd();
            if (!text) return;
            const lastSpaceIdx = text.lastIndexOf(' ');
            if (lastSpaceIdx === -1) {
                input.value = '';
            } else {
                input.value = text.substring(0, lastSpaceIdx) + ' ';
            }
            input.focus();
        }

        async function switchNodeTTY(nodeName, nodeIp, skipPushState) {
            const cleanIp = (nodeIp && nodeIp !== 'undefined') ? nodeIp : '';
            try {
                const response = await fetch('/api/action', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ action: 'switch-node-tty', node_name: nodeName, node_ip: cleanIp, socket: currentTmuxSocket || 'default' })
                });
                
                const result = await response.json();
                if (result && (result.status === 'error' || result.success === false)) {
                    const errMsg = result.message || 'Node offline or unreachable';
                    if (typeof showSwipeHUDToast === 'function') {
                        showSwipeHUDToast(`Connection Failed: ${errMsg}`);
                    } else if (typeof showToast === 'function') {
                        showToast(`Connection Failed: ${errMsg}`);
                    }
                    if (skipPushState && history.pushState) {
                        window.location.href = '/';
                        return;
                    }
                    if (skipPushState && typeof openNodeViewModal === 'function') {
                        openNodeViewModal();
                    }
                    return;
                }

                if (!skipPushState && history.pushState) {
                    history.pushState({ node: nodeName }, '', '/node/' + nodeName);
                }

                if (typeof showSwipeHUDToast === 'function') {
                    showSwipeHUDToast(`Switched TTY: [${nodeName}]`);
                } else if (typeof showToast === 'function') {
                    showToast(`Switched TTY: [${nodeName}]`);
                }

                fetch('/api/theme/detect?node=' + encodeURIComponent(nodeName) + '&ip=' + encodeURIComponent(cleanIp))
                    .then(r => r.json())
                    .then(data => {
                        if (data.status === 'ok' && data.theme) {
                            const t = data.theme;
                            if (t.bg) document.body.style.backgroundColor = t.bg;
                            if (t.fg) document.body.style.color = t.fg;
                        }
                    }).catch(() => {});
            } catch (err) {}
            const modal = document.getElementById('node-view-modal');
            if (modal) modal.style.display = 'none';
            if (typeof updateActiveNodeBadge === 'function') updateActiveNodeBadge();
            if (typeof updateTmuxWindowPillBar === 'function') updateTmuxWindowPillBar();
            if (typeof loadNodeTTYSwitcher === 'function') loadNodeTTYSwitcher();
            closeSidebar();
            resetUiIdleTimer();
            try { document.getElementById('term-frame')?.contentWindow?.focus(); } catch(e){}
        }

        function syncViewFromURL() {
            const path = window.location.pathname;
            const hash = window.location.hash;
            const q = new URLSearchParams(window.location.search);
            let targetNode = null;
            let targetSock = q.get('socket') || '';
            let targetSess = q.get('session') || '';

            if (path.startsWith('/node/')) {
                const parts = path.split('/');
                targetNode = parts.length > 2 ? decodeURIComponent(parts[2].trim()) : null;
            } else if (hash.startsWith('#node/')) {
                const parts = hash.split('/');
                targetNode = parts.length > 1 ? decodeURIComponent(parts[1].trim()) : null;
            } else if (path.startsWith('/socket/')) {
                const parts = path.split('/');
                if (parts.length > 2) targetSock = decodeURIComponent(parts[2].trim());
                if (parts.length > 4 && parts[3] === 'session') targetSess = decodeURIComponent(parts[4].trim());
            } else if (path.startsWith('/session/')) {
                const parts = path.split('/');
                if (parts.length > 2) targetSess = decodeURIComponent(parts[2].trim());
            }

            if (targetNode) {
                switchNodeTTY(targetNode, '', true);
            } else if (targetSess || targetSock) {
                if (typeof switchTmuxSessionName === 'function') {
                    switchTmuxSessionName(targetSess || 'main', targetSock || 'default');
                }
            } else if (hash === '#mission') {
                openMissionControlModal();
            } else if (hash === '#fzf') {
                openFzfSuiteModal();
            } else if (hash === '#nodes') {
                openNodeViewModal();
            } else if (hash === '#theme') {
                openThemeModal();
            }
        }

        async function loadNodeTTYSwitcher() {
            try {
                const res = await fetch('/api/nodes/sockets');
                const data = await res.json();
                if (data.status === 'ok' && data.nodes) {
                    const grid = document.getElementById('node-tty-grid');
                    if (!grid) return;
                    grid.innerHTML = '';
                    
                    data.nodes.forEach(n => {
                        if (n.is_self) {
                            const btnTp = document.createElement('button');
                            btnTp.className = 'action-btn -highlight';
                            btnTp.innerHTML = (n.online ? '<span class="status-dot -active"></span> ' : '<span class="status-dot -danger"></span> ') + escapeHtml(n.hostname) + ' (Host)';
                            btnTp.onclick = () => switchNodeTTY(n.hostname, n.ip);
                            grid.appendChild(btnTp);

                            (n.sockets || []).forEach(sock => {
                                (sock.sessions || []).forEach(sess => {
                                    const sessBtn = document.createElement('button');
                                    const isCurrentActive = sess.attached || (sock.socket_name === (currentTmuxSocket || 'default') && sess.name === 'main');
                                    sessBtn.className = 'action-btn' + (isCurrentActive ? ' -highlight' : '');
                                    sessBtn.innerHTML = (sess.attached ? '<span class="status-dot -active"></span> ' : '<span class="status-dot -idle"></span> ') + escapeHtml(sock.socket_name) + ':<strong style="color:#38bdf8;">' + escapeHtml(sess.name) + '</strong>';
                                    sessBtn.onclick = () => switchTmuxSessionName(sess.name, sock.socket_name);
                                    grid.appendChild(sessBtn);
                                });
                            });
                        } else {
                            const btn = document.createElement('button');
                            btn.className = 'action-btn';
                            const badge = n.mesh === 'netbird' ? ' <span style="opacity:0.6;font-size:10px;">[NB]</span>' : (n.mesh === 'tailscale' ? ' <span style="opacity:0.6;font-size:10px;">[TS]</span>' : '');
                            btn.innerHTML = (n.online ? '<span class="status-dot -active"></span> ' : '<span class="status-dot -danger"></span> ') + escapeHtml(n.hostname) + badge;
                            btn.onclick = () => switchNodeTTY(n.hostname, n.ip);
                            grid.appendChild(btn);
                        }
                    });
                }
            } catch (err) {}
            syncViewFromURL();
        }

        window.addEventListener('load', loadNodeTTYSwitcher);
        window.addEventListener('popstate', syncViewFromURL);
        window.addEventListener('hashchange', syncViewFromURL);

        function toggleFzfNavBar(forceState) {
            const bar = document.getElementById('fzf-nav-bar');
            if (!bar) return;
            if (forceState === true) {
                bar.classList.add('active');
            } else if (forceState === false) {
                bar.classList.remove('active');
            } else {
                bar.classList.toggle('active');
            }
        }

        function getAutoScrollTimeoutMs() {
            const val = localStorage.getItem('syscontrol_auto_scroll_timeout');
            if (val === 'off' || val === 'disabled') return 0;
            if (val && val !== '0') return parseInt(val, 10);
            return 0; // Default off so terminal history stays scrolled up until user exits or types
        }

        function updateAutoScrollTimeoutSetting(val) {
            localStorage.setItem('syscontrol_auto_scroll_timeout', val);
            if (typeof showToast === 'function') {
                showToast(val === '0' ? 'Auto-Scroll Snap Disabled' : `Auto-Scroll Snap: ${parseInt(val, 10)/1000}s`);
            }
        }

        let autoExitCopyModeTimer = null;
        function scheduleAutoExitCopyMode() {
            if (autoExitCopyModeTimer) clearTimeout(autoExitCopyModeTimer);
            const ms = getAutoScrollTimeoutMs();
            if (ms <= 0) return;
            autoExitCopyModeTimer = setTimeout(() => {
                autoExitCopyModeTimer = null;
                snapTerminalToBottom();
            }, ms);
        }

        async function triggerAction(actionName) {
            if (actionName.indexOf('key-ctrl-c') !== -1 || actionName.indexOf('kill') !== -1) {
                triggerHaptic('danger');
            } else if (actionName.indexOf('tmux-') !== -1 || actionName.indexOf('fzf-') !== -1) {
                triggerHaptic('drawer');
            } else {
                triggerHaptic('tap');
            }

            if (actionName === 'tmux-scroll-up' || actionName === 'scroll-up' || actionName === 'scroll_up' || actionName === 'scroll-line-up') {
                scrollTerminalLines(-5);
                scheduleAutoExitCopyMode();
            } else if (actionName === 'tmux-scroll-down' || actionName === 'scroll-down' || actionName === 'scroll_down' || actionName === 'scroll-line-down') {
                scrollTerminalLines(5);
                scheduleAutoExitCopyMode();
            } else if (actionName === 'tmux-scroll-cancel' || actionName === 'scroll-cancel') {
                snapTerminalToBottom();
            } else {
                if (autoExitCopyModeTimer) {
                    clearTimeout(autoExitCopyModeTimer);
                    autoExitCopyModeTimer = null;
                }
                // Automatically exit copy-mode on keypresses or non-scroll actions so live TTY input never freezes
                if (actionName !== 'tmux-scroll-cancel' && (actionName.startsWith('key-') || actionName.startsWith('type-') || actionName === 'send-text')) {
                    try {
                        fetch('/api/action', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ action: 'tmux-scroll-cancel', socket: currentTmuxSocket })
                        }).catch(() => {});
                    } catch(e) {}
                }
            }

            if (actionName.startsWith('fzf-') || actionName === 'tailnet-fleet' || actionName === 'syscontrol' || actionName === 'git-tree-tui' || actionName === 'htop') {
                toggleFzfNavBar(true);
                openMobileKeyboard();
            } else if (actionName === 'key-enter' || actionName === 'key-esc' || actionName === 'close-popup' || actionName === 'tmux-scroll-cancel') {
                toggleFzfNavBar(false);
                if (typeof refocusTerminalCanvas === 'function') refocusTerminalCanvas();
            }

            try {
                const termInst = getXtermInstance();
                if (termInst && termInst._core && termInst._core.coreService && typeof termInst._core.coreService.triggerData === 'function') {
                    if (actionName === 'key-ctrl-u') termInst._core.coreService.triggerData(String.fromCharCode(21));
                    else if (actionName === 'key-ctrl-c') termInst._core.coreService.triggerData(String.fromCharCode(3));
                    else if (actionName === 'key-ctrl-d') termInst._core.coreService.triggerData(String.fromCharCode(4));
                    else if (actionName === 'key-ctrl-l') termInst._core.coreService.triggerData(String.fromCharCode(12));
                    else if (actionName === 'key-esc') termInst._core.coreService.triggerData(String.fromCharCode(27));
                    else if (actionName === 'key-enter') termInst._core.coreService.triggerData(String.fromCharCode(13));
                    else if (actionName === 'key-tab') termInst._core.coreService.triggerData(String.fromCharCode(9));
                }
            } catch (e) {}

            try {
                await fetch('/api/action', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ action: actionName, socket: currentTmuxSocket })
                });
            } catch (err) {}
            if (typeof updateTmuxWindowPillBar === 'function') {
                setTimeout(updateTmuxWindowPillBar, 150);
            }
            closeSidebar();
            resetUiIdleTimer();
            if (isKeyboardActive) {
                updateViewportOffset();
            }
        }



        function handleKeyPress(e) {
            if (e.key === 'Enter') {
                sendDictatedCommand();
            }
        }

        if ('serviceWorker' in navigator) {
            navigator.serviceWorker.register('/sw.js?v=32').then(reg => {
                try { reg.update(); } catch(e){}
            }).catch(() => {});
        }
        if (window.caches) {
            caches.keys().then(names => {
                for (let name of names) {
                    if (!name.includes('v32')) {
                        caches.delete(name);
                    }
                }
            });
        }
    
        // Global window bindings
        try { if (typeof addNewMacroItem === "function") window.addNewMacroItem = addNewMacroItem; } catch(e) {}
        try { if (typeof appendToLiveBuffer === "function") window.appendToLiveBuffer = appendToLiveBuffer; } catch(e) {}
        try { if (typeof autoResizeInput === "function") window.autoResizeInput = autoResizeInput; } catch(e) {}
        try { if (typeof cacheTerminalOutputLine === "function") window.cacheTerminalOutputLine = cacheTerminalOutputLine; } catch(e) {}
        try { if (typeof captureBufferEntry === "function") window.captureBufferEntry = captureBufferEntry; } catch(e) {}
        try { if (typeof captureUnsentDraft === "function") window.captureUnsentDraft = captureUnsentDraft; } catch(e) {}
        try { if (typeof clearCmdHistory === "function") window.clearCmdHistory = clearCmdHistory; } catch(e) {}
        try { if (typeof clearDictationText === "function") window.clearDictationText = clearDictationText; } catch(e) {}
        try { if (typeof clearLastWord === "function") window.clearLastWord = clearLastWord; } catch(e) {}
        try { if (typeof clearSavedDrafts === "function") window.clearSavedDrafts = clearSavedDrafts; } catch(e) {}
        try { if (typeof clearTopBufferText === "function") window.clearTopBufferText = clearTopBufferText; } catch(e) {}
        try { if (typeof clearTopBufferWord === "function") window.clearTopBufferWord = clearTopBufferWord; } catch(e) {}
        try { if (typeof clearVoiceText === "function") window.clearVoiceText = clearVoiceText; } catch(e) {}
        try { if (typeof clearVoiceWord === "function") window.clearVoiceWord = clearVoiceWord; } catch(e) {}
        try { if (typeof closeFzfSuiteModal === "function") window.closeFzfSuiteModal = closeFzfSuiteModal; } catch(e) {}
        try { if (typeof closeHapticTestModal === "function") window.closeHapticTestModal = closeHapticTestModal; } catch(e) {}
        try { if (typeof closeMacroEditorModal === "function") window.closeMacroEditorModal = closeMacroEditorModal; } catch(e) {}
        try { if (typeof closeMobileKeyboard === "function") window.closeMobileKeyboard = closeMobileKeyboard; } catch(e) {}
        try { if (typeof closeNetworkStatusModal === "function") window.closeNetworkStatusModal = closeNetworkStatusModal; } catch(e) {}
        try { if (typeof closeSidebar === "function") window.closeSidebar = closeSidebar; } catch(e) {}
        try { if (typeof confirmKillPane === "function") window.confirmKillPane = confirmKillPane; } catch(e) {}
        try { if (typeof enqueueOfflineDraft === "function") window.enqueueOfflineDraft = enqueueOfflineDraft; } catch(e) {}
        try { if (typeof enterIdleAmbient === "function") window.enterIdleAmbient = enterIdleAmbient; } catch(e) {}
        try { if (typeof escapeHtml === "function") window.escapeHtml = escapeHtml; } catch(e) {}
        try { if (typeof executeDraft === "function") window.executeDraft = executeDraft; } catch(e) {}
        try { if (typeof exportDraftsFile === "function") window.exportDraftsFile = exportDraftsFile; } catch(e) {}
        try { if (typeof filterCmdChips === "function") window.filterCmdChips = filterCmdChips; } catch(e) {}
        try { if (typeof filterDraftHistory === "function") window.filterDraftHistory = filterDraftHistory; } catch(e) {}
        try { if (typeof filterProjectLauncherList === "function") window.filterProjectLauncherList = filterProjectLauncherList; } catch(e) {}
        try { if (typeof fitTerminalToViewport === "function") window.fitTerminalToViewport = fitTerminalToViewport; } catch(e) {}
        try { if (typeof flushOfflineDraftQueue === "function") window.flushOfflineDraftQueue = flushOfflineDraftQueue; } catch(e) {}
        try { if (typeof forceIdleAmbient === "function") window.forceIdleAmbient = forceIdleAmbient; } catch(e) {}
        try { if (typeof getAutoScrollTimeoutMs === "function") window.getAutoScrollTimeoutMs = getAutoScrollTimeoutMs; } catch(e) {}
        try { if (typeof getOfflineDraftQueue === "function") window.getOfflineDraftQueue = getOfflineDraftQueue; } catch(e) {}
        try { if (typeof getXtermInstance === "function") window.getXtermInstance = getXtermInstance; } catch(e) {}
        try { if (typeof handleBackspaceKey === "function") window.handleBackspaceKey = handleBackspaceKey; } catch(e) {}
        try { if (typeof handleDPadDirection === "function") window.handleDPadDirection = handleDPadDirection; } catch(e) {}
        try { if (typeof handleImageFileSelect === "function") window.handleImageFileSelect = handleImageFileSelect; } catch(e) {}
        try { if (typeof handleKeyPress === "function") window.handleKeyPress = handleKeyPress; } catch(e) {}
        try { if (typeof handleOfflineDisconnected === "function") window.handleOfflineDisconnected = handleOfflineDisconnected; } catch(e) {}
        try { if (typeof handleOnlineReconnected === "function") window.handleOnlineReconnected = handleOnlineReconnected; } catch(e) {}
        try { if (typeof handleTopBufferKeyPress === "function") window.handleTopBufferKeyPress = handleTopBufferKeyPress; } catch(e) {}
        try { if (typeof handleVoiceKeyPress === "function") window.handleVoiceKeyPress = handleVoiceKeyPress; } catch(e) {}
        try { if (typeof hidePaneResizeOverlay === "function") window.hidePaneResizeOverlay = hidePaneResizeOverlay; } catch(e) {}
        try { if (typeof initAudioHaptics === "function") window.initAudioHaptics = initAudioHaptics; } catch(e) {}
        try { if (typeof initDraftsDB === "function") window.initDraftsDB = initDraftsDB; } catch(e) {}
        try { if (typeof injectDictatedCommandToTerminal === "function") window.injectDictatedCommandToTerminal = injectDictatedCommandToTerminal; } catch(e) {}
        try { if (typeof injectDraft === "function") window.injectDraft = injectDraft; } catch(e) {}
        try { if (typeof insertImagePathToTerminal === "function") window.insertImagePathToTerminal = insertImagePathToTerminal; } catch(e) {}
        try { if (typeof insertPresetCmd === "function") window.insertPresetCmd = insertPresetCmd; } catch(e) {}
        try { if (typeof isExcludedTouchTarget === "function") window.isExcludedTouchTarget = isExcludedTouchTarget; } catch(e) {}
        try { if (typeof launchFzfTool === "function") window.launchFzfTool = launchFzfTool; } catch(e) {}
        try { if (typeof launchProjectAction === "function") window.launchProjectAction = launchProjectAction; } catch(e) {}
        try { if (typeof loadNodeTTYSwitcher === "function") window.loadNodeTTYSwitcher = loadNodeTTYSwitcher; } catch(e) {}
        try { if (typeof openFzfSuiteModal === "function") window.openFzfSuiteModal = openFzfSuiteModal; } catch(e) {}
        try { if (typeof openHapticTestModal === "function") window.openHapticTestModal = openHapticTestModal; } catch(e) {}
        try { if (typeof openGestureApiTestModal === "function") window.openGestureApiTestModal = openGestureApiTestModal; } catch(e) {}
        try { if (typeof closeGestureApiTestModal === "function") window.closeGestureApiTestModal = closeGestureApiTestModal; } catch(e) {}
        try { if (typeof testPythonApiEndpoint === "function") window.testPythonApiEndpoint = testPythonApiEndpoint; } catch(e) {}
        try { if (typeof sendGestureTestTelemetry === "function") window.sendGestureTestTelemetry = sendGestureTestTelemetry; } catch(e) {}
        try { if (typeof executeCustomApiRequest === "function") window.executeCustomApiRequest = executeCustomApiRequest; } catch(e) {}
        try { if (typeof switchGestureTestTab === "function") window.switchGestureTestTab = switchGestureTestTab; } catch(e) {}
        try { if (typeof clearGestureApiLogs === "function") window.clearGestureApiLogs = clearGestureApiLogs; } catch(e) {}
        try { if (typeof copyGestureApiLogs === "function") window.copyGestureApiLogs = copyGestureApiLogs; } catch(e) {}
        try { if (typeof openMobileKeyboard === "function") window.openMobileKeyboard = openMobileKeyboard; } catch(e) {}
        try { if (typeof openNetworkStatusModal === "function") window.openNetworkStatusModal = openNetworkStatusModal; } catch(e) {}
        try { if (typeof openProjectLauncherModal === "function") window.openProjectLauncherModal = openProjectLauncherModal; } catch(e) {}
        try { if (typeof openProjectPickerModal === "function") window.openProjectPickerModal = openProjectPickerModal; } catch(e) {}
        try { if (typeof pasteClipboardToInput === "function") window.pasteClipboardToInput = pasteClipboardToInput; } catch(e) {}
        try { if (typeof pasteClipboardToTerminal === "function") window.pasteClipboardToTerminal = pasteClipboardToTerminal; } catch(e) {}
        try { if (typeof pingLatencyCheck === "function") window.pingLatencyCheck = pingLatencyCheck; } catch(e) {}
        try { if (typeof playSynthHapticSound === "function") window.playSynthHapticSound = playSynthHapticSound; } catch(e) {}
        try { if (typeof promptLaunchNamedWindow === "function") window.promptLaunchNamedWindow = promptLaunchNamedWindow; } catch(e) {}
        try { if (typeof promptRenameActiveWindow === "function") window.promptRenameActiveWindow = promptRenameActiveWindow; } catch(e) {}
        try { if (typeof refocusTerminalCanvas === "function") window.refocusTerminalCanvas = refocusTerminalCanvas; } catch(e) {}
        try { if (typeof removeDraft === "function") window.removeDraft = removeDraft; } catch(e) {}
        try { if (typeof renderCachedOfflineTerminalBuffer === "function") window.renderCachedOfflineTerminalBuffer = renderCachedOfflineTerminalBuffer; } catch(e) {}
        try { if (typeof renderDraftHistoryMenu === "function") window.renderDraftHistoryMenu = renderDraftHistoryMenu; } catch(e) {}
        try { if (typeof renderProjectCard === "function") window.renderProjectCard = renderProjectCard; } catch(e) {}
        try { if (typeof renderRecentCmds === "function") window.renderRecentCmds = renderRecentCmds; } catch(e) {}
        try { if (typeof renderSavedDrafts === "function") window.renderSavedDrafts = renderSavedDrafts; } catch(e) {}
        try { if (typeof resetDefaultMacros === "function") window.resetDefaultMacros = resetDefaultMacros; } catch(e) {}
        try { if (typeof resetIdleTimer === "function") window.resetIdleTimer = resetIdleTimer; } catch(e) {}
        try { if (typeof resetUiIdleTimer === "function") window.resetUiIdleTimer = resetUiIdleTimer; } catch(e) {}
        try { if (typeof saveDraftsToAllStorage === "function") window.saveDraftsToAllStorage = saveDraftsToAllStorage; } catch(e) {}
        try { if (typeof saveToCmdHistory === "function") window.saveToCmdHistory = saveToCmdHistory; } catch(e) {}
        try { if (typeof scheduleAutoExitCopyMode === "function") window.scheduleAutoExitCopyMode = scheduleAutoExitCopyMode; } catch(e) {}
        try { if (typeof scrollTerminalLines === "function") window.scrollTerminalLines = scrollTerminalLines; } catch(e) {}
        try { if (typeof selectTmuxWindow === "function") window.selectTmuxWindow = selectTmuxWindow; } catch(e) {}
        try { if (typeof sendDictatedCommand === "function") window.sendDictatedCommand = sendDictatedCommand; } catch(e) {}
        try { if (typeof sendTabCompletion === "function") window.sendTabCompletion = sendTabCompletion; } catch(e) {}
        try { if (typeof sendTerminalArrow === "function") window.sendTerminalArrow = sendTerminalArrow; } catch(e) {}
        try { if (typeof sendTerminalCtrlCKey === "function") window.sendTerminalCtrlCKey = sendTerminalCtrlCKey; } catch(e) {}
        try { if (typeof sendTerminalCtrlUKey === "function") window.sendTerminalCtrlUKey = sendTerminalCtrlUKey; } catch(e) {}
        try { if (typeof sendTerminalEnterKey === "function") window.sendTerminalEnterKey = sendTerminalEnterKey; } catch(e) {}
        try { if (typeof sendTerminalEscapeKey === "function") window.sendTerminalEscapeKey = sendTerminalEscapeKey; } catch(e) {}
        try { if (typeof sendTerminalInput === "function") window.sendTerminalInput = sendTerminalInput; } catch(e) {}
        try { if (typeof sendTerminalTabKey === "function") window.sendTerminalTabKey = sendTerminalTabKey; } catch(e) {}
        try { if (typeof sendTextToTerminal === "function") window.sendTextToTerminal = sendTextToTerminal; } catch(e) {}
        try { if (typeof sendTopBufferCommand === "function") window.sendTopBufferCommand = sendTopBufferCommand; } catch(e) {}
        try { if (typeof sendTopBufferTab === "function") window.sendTopBufferTab = sendTopBufferTab; } catch(e) {}
        try { if (typeof sendVoiceCommand === "function") window.sendVoiceCommand = sendVoiceCommand; } catch(e) {}
        try { if (typeof sendVoiceTab === "function") window.sendVoiceTab = sendVoiceTab; } catch(e) {}
        try { if (typeof setGestureModeSetting === "function") window.setGestureModeSetting = setGestureModeSetting; } catch(e) {}
        try { if (typeof setHapticMode === "function") window.setHapticMode = setHapticMode; } catch(e) {}
        try { if (typeof setHapticVolume === "function") window.setHapticVolume = setHapticVolume; } catch(e) {}
        try { if (typeof setKeyboardActiveState === "function") window.setKeyboardActiveState = setKeyboardActiveState; } catch(e) {}
        try { if (typeof setLiveBuffer === "function") window.setLiveBuffer = setLiveBuffer; } catch(e) {}
        try { if (typeof setupDraftAutosave === "function") window.setupDraftAutosave = setupDraftAutosave; } catch(e) {}
        try { if (typeof showImagePathInsertToast === "function") window.showImagePathInsertToast = showImagePathInsertToast; } catch(e) {}
        try { if (typeof showPaneResizeOverlay === "function") window.showPaneResizeOverlay = showPaneResizeOverlay; } catch(e) {}
        try { if (typeof snapTerminalToBottom === "function") window.snapTerminalToBottom = snapTerminalToBottom; } catch(e) {}
        try { if (typeof startAdaptivePingTelemetry === "function") window.startAdaptivePingTelemetry = startAdaptivePingTelemetry; } catch(e) {}
        try { if (typeof switchNodeTTY === "function") window.switchNodeTTY = switchNodeTTY; } catch(e) {}
        try { if (typeof switchTmuxSession === "function") window.switchTmuxSession = switchTmuxSession; } catch(e) {}
        try { if (typeof switchTmuxWindow === "function") window.switchTmuxWindow = switchTmuxWindow; } catch(e) {}
        try { if (typeof syncDraftsWithDisk === "function") window.syncDraftsWithDisk = syncDraftsWithDisk; } catch(e) {}
        try { if (typeof syncViewFromURL === "function") window.syncViewFromURL = syncViewFromURL; } catch(e) {}
        try { if (typeof testPhysicalVibrateOnly === "function") window.testPhysicalVibrateOnly = testPhysicalVibrateOnly; } catch(e) {}
        try { if (typeof toggleBottomDock === "function") window.toggleBottomDock = toggleBottomDock; } catch(e) {}
        try { if (typeof toggleBottomOptionsDrawer === "function") window.toggleBottomOptionsDrawer = toggleBottomOptionsDrawer; } catch(e) {}
        try { if (typeof toggleDPadResizeMode === "function") window.toggleDPadResizeMode = toggleDPadResizeMode; } catch(e) {}
        try { if (typeof toggleElevatedDPad === "function") window.toggleElevatedDPad = toggleElevatedDPad; } catch(e) {}
        try { if (typeof toggleFabDrawer === "function") window.toggleFabDrawer = toggleFabDrawer; } catch(e) {}
        try { if (typeof toggleFullSizeMode === "function") window.toggleFullSizeMode = toggleFullSizeMode; } catch(e) {}
        try { if (typeof toggleFzfNavBar === "function") window.toggleFzfNavBar = toggleFzfNavBar; } catch(e) {}
        try { if (typeof togglePinDraft === "function") window.togglePinDraft = togglePinDraft; } catch(e) {}
        try { if (typeof togglePinProject === "function") window.togglePinProject = togglePinProject; } catch(e) {}
        try { if (typeof toggleSidebar === "function") window.toggleSidebar = toggleSidebar; } catch(e) {}
        try { if (typeof toggleSpeechRecognition === "function") window.toggleSpeechRecognition = toggleSpeechRecognition; } catch(e) {}
        try { if (typeof toggleTopBufferOverlay === "function") window.toggleTopBufferOverlay = toggleTopBufferOverlay; } catch(e) {}
        try { if (typeof toggleVoiceOverlay === "function") window.toggleVoiceOverlay = toggleVoiceOverlay; } catch(e) {}
        try { if (typeof triggerAction === "function") window.triggerAction = triggerAction; } catch(e) {}
        try { if (typeof triggerHaptic === "function") window.triggerHaptic = triggerHaptic; } catch(e) {}
        try { if (typeof triggerMobileKeyboard === "function") window.triggerMobileKeyboard = triggerMobileKeyboard; } catch(e) {}
        try { if (typeof updateAgentInboxBadge === "function") window.updateAgentInboxBadge = updateAgentInboxBadge; } catch(e) {}
        try { if (typeof updateAutoScrollTimeoutSetting === "function") window.updateAutoScrollTimeoutSetting = updateAutoScrollTimeoutSetting; } catch(e) {}
        try { if (typeof updateHapticCompatBadge === "function") window.updateHapticCompatBadge = updateHapticCompatBadge; } catch(e) {}
        try { if (typeof updateHapticModeButtonsUI === "function") window.updateHapticModeButtonsUI = updateHapticModeButtonsUI; } catch(e) {}
        try { if (typeof updateIdleClock === "function") window.updateIdleClock = updateIdleClock; } catch(e) {}
        try { if (typeof updateLiveBufferUI === "function") window.updateLiveBufferUI = updateLiveBufferUI; } catch(e) {}
        try { if (typeof updateNetworkStatusBadgeUI === "function") window.updateNetworkStatusBadgeUI = updateNetworkStatusBadgeUI; } catch(e) {}
        try { if (typeof updatePaneResizeOverlay === "function") window.updatePaneResizeOverlay = updatePaneResizeOverlay; } catch(e) {}
        try { if (typeof updateSidebarGitStatus === "function") window.updateSidebarGitStatus = updateSidebarGitStatus; } catch(e) {}
        try { if (typeof updateTmuxWindowPillBar === "function") window.updateTmuxWindowPillBar = updateTmuxWindowPillBar; } catch(e) {}
        try { if (typeof updateViewportOffset === "function") window.updateViewportOffset = updateViewportOffset; } catch(e) {}
        try { if (typeof uploadClipboardImageBase64 === "function") window.uploadClipboardImageBase64 = uploadClipboardImageBase64; } catch(e) {}
        try { if (typeof wakeFromIdleAmbient === "function") window.wakeFromIdleAmbient = wakeFromIdleAmbient; } catch(e) {}
    </script>

    <!-- Server Idle Modal -->
    <div id="idle-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(8px); z-index: 10000; align-items: center; justify-content: center; padding: 16px;">
        <div style="background: #1e293b; border: 1px solid #38bdf8; border-radius: 12px; max-width: 400px; width: 100%; padding: 20px; color: #f8fafc; box-shadow: 0 10px 25px rgba(0,0,0,0.5);">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h3 style="margin: 0; font-size: 18px; color: #38bdf8; display: inline-flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color:#38bdf8;"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg> Server Idle Control</h3>
                <button onclick="document.getElementById('idle-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 20px; cursor: pointer;">✕</button>
            </div>
            <div id="idle-modal-status" style="padding: 10px; background: #000000; border-radius: 8px; font-family: monospace; font-size: 13px; margin-bottom: 16px;">
                Status: Loading...
            </div>
            <div style="display: flex; flex-direction: column; gap: 10px;">
                <button onclick="bootEssentialServices()" style="background: linear-gradient(135deg, #475569, #334155); color: #fff; border: 1px solid #64748b; padding: 12px; border-radius: 8px; font-weight: 600; cursor: pointer;"><svg class="btn-icon" viewBox="0 0 24 24"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Boot Essential Services</button>
                <button onclick="lockDesktopSession()" style="background: linear-gradient(135deg, #6b21a8, #581c87); color: #fff; border: 1px solid #a855f7; padding: 12px; border-radius: 8px; font-weight: 600; cursor: pointer;"><svg class="btn-icon" viewBox="0 0 24 24"><rect x="3" y="11" width="18" height="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg> Lock Desktop Session</button>
                <button onclick="enableServerIdle('audio-safe')" style="background: linear-gradient(135deg, #0284c7, #0369a1); color: #fff; border: none; padding: 12px; border-radius: 8px; font-weight: 600; cursor: pointer;"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg> Enable Server Idle (Audio-Safe)</button>
                <button onclick="enableServerIdle('aggressive')" style="background: linear-gradient(135deg, #b91c1c, #991b1b); color: #fff; border: none; padding: 12px; border-radius: 8px; font-weight: 600; cursor: pointer;"><svg class="btn-icon" viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg> Enable Aggressive Idle (Cap CPU)</button>
                <button onclick="wakeServerIdle()" style="background: linear-gradient(135deg, #15803d, #166534); color: #fff; border: none; padding: 12px; border-radius: 8px; font-weight: 600; cursor: pointer;"><svg class="btn-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></svg> Wake Full Desktop</button>
                <button onclick="softSuspendSystem()" style="background: linear-gradient(135deg, #0f766e, #115e59); color: #fff; border: 1px solid #2dd4bf; padding: 12px; border-radius: 8px; font-weight: 600; cursor: pointer;">❄️ Software Suspend (Keep Web Portal)</button>
                <button onclick="thawSystemRuntimes()" style="background: linear-gradient(135deg, #0369a1, #075985); color: #fff; border: 1px solid #38bdf8; padding: 12px; border-radius: 8px; font-weight: 600; cursor: pointer;">🔥 Un-Thaw Cgroups &amp; tmux</button>
                <button onclick="wakeAllFleetModal()" style="background: linear-gradient(135deg, #4338ca, #3730a3); color: #fff; border: 1px solid #818cf8; padding: 12px; border-radius: 8px; font-weight: 600; cursor: pointer;">⚡ Wake All Fleet (WoL + Thaw)</button>
            </div>
        </div>
    </div>

    <!-- Audio Patchbay Modal -->
    <div id="audio-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(8px); z-index: 10000; align-items: center; justify-content: center; padding: 16px;">
        <div style="background: #1e293b; border: 1px solid #38bdf8; border-radius: 12px; max-width: 480px; width: 100%; max-height: 85vh; display: flex; flex-direction: column; padding: 20px; color: #f8fafc; box-shadow: 0 10px 25px rgba(0,0,0,0.5);">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
                <h3 style="margin: 0; font-size: 18px; color: #38bdf8; display: inline-flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color:#38bdf8;"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg> PipeWire Audio Matrix</h3>
                <button onclick="document.getElementById('audio-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 20px; cursor: pointer;">✕</button>
            </div>
            
            <div style="font-size: 12px; color: #94a3b8; margin-bottom: 8px; text-transform: uppercase; font-weight: 700;">Preset Profiles</div>
            <div id="audio-presets-bar" style="display: flex; gap: 6px; overflow-x: auto; padding-bottom: 8px; margin-bottom: 12px;">
                <!-- Loaded dynamically -->
            </div>

            <div style="font-size: 12px; color: #94a3b8; margin-bottom: 8px; text-transform: uppercase; font-weight: 700;">Output Sinks & Volume</div>
            <div id="audio-sinks-list" style="overflow-y: auto; flex: 1; display: flex; flex-direction: column; gap: 8px;">
                <!-- Loaded dynamically -->
            </div>
        </div>
    </div>

    <!-- Waypipe Remote Apps Modal -->
    <div id="waypipe-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(8px); z-index: 10000; align-items: center; justify-content: center; padding: 16px;">
        <div style="background: #1e293b; border: 1px solid #38bdf8; border-radius: 12px; max-width: 440px; width: 100%; max-height: 85vh; display: flex; flex-direction: column; padding: 20px; color: #f8fafc; box-shadow: 0 10px 25px rgba(0,0,0,0.5);">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
                <h3 style="margin: 0; font-size: 18px; color: #38bdf8; display: flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Remote Waypipe Apps</h3>
                <button onclick="document.getElementById('waypipe-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 20px; cursor: pointer;">✕</button>
            </div>

            <div style="font-size: 12px; color: #94a3b8; margin-bottom: 6px; text-transform: uppercase; font-weight: 700;">Target Node</div>
            <select id="waypipe-node-select" style="background: #000000; color: #f8fafc; border: 1px solid #334155; padding: 10px; border-radius: 8px; font-size: 14px; margin-bottom: 12px;">
                <option value="inspiron">inspiron (ThinkPad/LAN)</option>
                <option value="zb">zb (Workstation)</option>
                <option value="bl">bl (Node)</option>
                <option value="vps">vps (Cloud)</option>
            </select>

            <div style="font-size: 12px; color: #94a3b8; margin-bottom: 6px; text-transform: uppercase; font-weight: 700;">Quick App Launchers</div>
            <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 12px;">
                <button onclick="launchWaypipeApp('qpwgraph')" style="background: #000000; color: #38bdf8; border: 1px solid #334155; padding: 10px; border-radius: 8px; font-weight: 600; cursor: pointer; text-align: left; display: flex; align-items: center; gap: 6px;"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg> qpwgraph</button>
                <button onclick="launchWaypipeApp('obs')" style="background: #000000; color: #38bdf8; border: 1px solid #334155; padding: 10px; border-radius: 8px; font-weight: 600; cursor: pointer; text-align: left; display: flex; align-items: center; gap: 6px;"><svg class="chip-icon" viewBox="0 0 24 24"><polygon points="23 7 16 12 23 17 23 7"/><rect x="1" y="5" width="15" height="14" rx="2" ry="2"/></svg> OBS Studio</button>
                <button onclick="launchWaypipeApp('nautilus')" style="background: #000000; color: #38bdf8; border: 1px solid #334155; padding: 10px; border-radius: 8px; font-weight: 600; cursor: pointer; text-align: left; display: flex; align-items: center; gap: 6px;"><svg class="chip-icon" viewBox="0 0 24 24"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg> Nautilus Files</button>
                <button onclick="launchWaypipeApp('alacritty')" style="background: #000000; color: #38bdf8; border: 1px solid #334155; padding: 10px; border-radius: 8px; font-weight: 600; cursor: pointer; text-align: left; display: flex; align-items: center; gap: 6px;"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg> Terminal</button>
            </div>

            <div style="font-size: 12px; color: #94a3b8; margin-bottom: 6px; text-transform: uppercase; font-weight: 700;">Custom Command</div>
            <div style="display: flex; gap: 8px;">
                <input type="text" id="waypipe-custom-cmd" placeholder="e.g. firefox" style="flex: 1; background: #000000; color: #fff; border: 1px solid #334155; padding: 10px; border-radius: 8px;">
                <button onclick="launchWaypipeApp(document.getElementById('waypipe-custom-cmd').value)" style="background: #0284c7; color: #fff; border: none; padding: 10px 16px; border-radius: 8px; font-weight: 600;">Launch</button>
            </div>
        </div>
    </div>

    <!-- Hardware & Power Modal -->
    <div id="hardware-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(8px); z-index: 10000; align-items: center; justify-content: center; padding: 16px;">
        <div style="background: #1e293b; border: 1px solid #38bdf8; border-radius: 12px; max-width: 440px; width: 100%; max-height: 85vh; display: flex; flex-direction: column; padding: 20px; color: #f8fafc; box-shadow: 0 10px 25px rgba(0,0,0,0.5);">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h3 style="margin: 0; font-size: 18px; color: #38bdf8; display: flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg> Hardware & Power</h3>
                <button onclick="document.getElementById('hardware-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 20px; cursor: pointer;">✕</button>
            </div>

            <div style="font-size: 13px; color: #94a3b8; margin-bottom: 8px; font-weight: bold;">ThinkPad Fan Control</div>
            <div style="display: flex; gap: 8px; margin-bottom: 12px;">
                <button onclick="setFanMode('auto')" style="flex: 1; background: #000000; color: #38bdf8; border: 1px solid #334155; padding: 10px; border-radius: 8px; font-weight: 600; cursor: pointer;">Auto</button>
                <button onclick="setFanMode('manual')" style="flex: 1; background: #000000; color: #f59e0b; border: 1px solid #334155; padding: 10px; border-radius: 8px; font-weight: 600; cursor: pointer;">Manual Override</button>
            </div>
            
            <div id="fan-slider-container" style="display: none; margin-bottom: 24px;">
                <div style="display: flex; justify-content: space-between; margin-bottom: 6px; font-size: 12px; color: #cbd5e1;">
                    <span>Off (0)</span>
                    <span id="fan-level-display" style="font-weight: bold; color: #38bdf8;">Level 4</span>
                    <span>Max (8)</span>
                </div>
                <input type="range" id="fan-slider" min="0" max="8" value="4" oninput="updateFanLevel(this.value)" style="width: 100%; accent-color: #38bdf8;">
            </div>

            <div style="font-size: 13px; color: #94a3b8; margin-bottom: 8px; font-weight: bold; margin-top: 12px;">CPU Governor (Scaling)</div>
            <select onchange="setCpuGovernor(this.value)" style="background: #000000; color: #f8fafc; border: 1px solid #334155; padding: 10px; border-radius: 8px; font-size: 14px; margin-bottom: 24px;">
                <option value="powersave">Powersave (Battery / Balanced)</option>
                <option value="performance">Performance (Max)</option>
            </select>

            <div style="font-size: 13px; color: #94a3b8; margin-bottom: 8px; font-weight: bold; display: flex; justify-content: space-between; align-items: center;">
                <span>Battery Health & History</span>
                <span id="battery-status-badge" style="background: #000000; padding: 2px 6px; border-radius: 4px; font-size: 11px; border: 1px solid #334155;">--</span>
            </div>
            <div style="background: #000000; border: 1px solid #334155; border-radius: 8px; padding: 12px; margin-bottom: 12px;">
                <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 12px; font-size: 12px; color: #cbd5e1;">
                    <div><span style="color: #94a3b8;">Charge:</span> <span id="batt-charge-text" style="color: #38bdf8; font-weight: bold;">--%</span></div>
                    <div><span style="color: #94a3b8;">Draw:</span> <span id="batt-draw-text" style="color: #f87171; font-weight: bold;">-- W</span></div>
                    <div><span style="color: #94a3b8;">Health:</span> <span id="batt-health-text" style="color: #10b981; font-weight: bold;">--%</span></div>
                    <div><span style="color: #94a3b8;">Cycles:</span> <span id="batt-cycles-text" style="color: #f59e0b; font-weight: bold;">--</span></div>
                </div>
                <div style="position: relative; width: 100%; height: 80px; background: #020617; border-radius: 4px; border: 1px solid #1e293b; overflow: hidden;">
                    <canvas id="battery-history-canvas" style="position: absolute; top: 0; left: 0; width: 100%; height: 100%;"></canvas>
                </div>
                <div style="text-align: right; font-size: 10px; color: #64748b; margin-top: 4px;">Discharge History (Session)</div>
            </div>
        </div>
    </div>

    <!-- Awesomux Viewport Grid Modal -->
    <div id="awesomux-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(10px); z-index: 10010; padding: 20px; overflow-y: auto;">
        <div style="max-width: 900px; margin: 0 auto; background: #1e293b; border: 1.5px solid #38bdf8; border-radius: 16px; padding: 20px; box-shadow: 0 20px 50px rgba(0,0,0,0.8); color: #f8fafc;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h2 style="color: #38bdf8; font-size: 18px; margin: 0; display: flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg> Awesomux Viewport Grid</h2>
                <button onclick="document.getElementById('awesomux-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 24px; cursor: pointer;">✕</button>
            </div>
            <div id="awesomux-grid" style="display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: 14px; max-height: 70vh; overflow-y: auto;">
                <!-- Populated dynamically via JS -->
            </div>
        </div>
    </div>

    <!-- Term Configurator & Theme Selector Modal -->
    <div id="theme-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(10px); z-index: 10010; padding: 20px; overflow-y: auto;">
        <div style="max-width: 500px; margin: 0 auto; background: #1e293b; border: 1.5px solid #38bdf8; border-radius: 16px; padding: 20px; box-shadow: 0 20px 50px rgba(0,0,0,0.8); color: #f8fafc;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h2 style="color: #38bdf8; font-size: 18px; margin: 0; display: flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><path d="M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg> Term Configurator & Themes</h2>
                <button onclick="document.getElementById('theme-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 24px; cursor: pointer;">✕</button>
            </div>
            <div style="margin-bottom: 16px;">
                <label style="color: #94a3b8; font-size: 13px; font-weight: bold; display: block; margin-bottom: 8px;">Color Theme Preset:</label>
                <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;">
                    <button class="cmd-chip -tmux" onclick="applyThemePreset('cyan-slate')">Cyan Slate (Default)</button>
                    <button class="cmd-chip -tmux" onclick="applyThemePreset('neon-cyber')">Neon Cyberpunk</button>
                    <button class="cmd-chip -tmux" onclick="applyThemePreset('oled-black')">OLED High-Contrast</button>
                    <button class="cmd-chip -tmux" onclick="applyThemePreset('dracula')">Dracula Purple</button>
                    <button class="cmd-chip -tmux" onclick="applyThemePreset('solarized')">Solarized Dark</button>
                    <button class="cmd-chip -tmux" onclick="applyThemePreset('monokai')">Monokai Pro</button>
                </div>
            </div>
            <div style="margin-bottom: 16px;">
                <label style="color: #94a3b8; font-size: 13px; font-weight: bold; display: block; margin-bottom: 8px;">Terminal Font Family:</label>
                <select id="font-family-select" class="dictation-input" style="width: 100%; font-family: monospace; background: #000000; border: 1px solid #334155; color: #38bdf8; padding: 8px 12px; border-radius: 8px;" onchange="updateTermFontFamily(this.value)">
                    <option value="'JetBrains Mono', 'Fira Code', 'SF Mono', monospace">JetBrains Mono / SF Mono (Default)</option>
                    <option value="'Fira Code', monospace">Fira Code</option>
                    <option value="'Cascadia Code', 'Consolas', monospace">Cascadia Code / Consolas</option>
                    <option value="'Menlo', 'Monaco', monospace">Menlo / Monaco</option>
                    <option value="monospace">System Monospace</option>
                </select>
            </div>
            <div style="margin-bottom: 16px;">
                <label style="color: #94a3b8; font-size: 13px; font-weight: bold; display: block; margin-bottom: 8px;">Terminal Font Size: <span id="font-size-val">16px</span></label>
                <input type="range" id="font-size-slider" min="10" max="24" value="16" oninput="updateTermFontSize(this.value)" style="width: 100%;">
            </div>
            <div style="margin-bottom: 16px;">
                <label style="color: #94a3b8; font-size: 13px; font-weight: bold; display: block; margin-bottom: 8px;">Auto-Scroll Snap Timeout:</label>
                <select id="auto-scroll-timeout-select" class="dictation-input" style="width: 100%; font-family: monospace; background: #000000; border: 1px solid #334155; color: #38bdf8; padding: 8px 12px; border-radius: 8px;" onchange="updateAutoScrollTimeoutSetting(this.value)">
                    <option value="3000">3 Seconds Inactivity (Default)</option>
                    <option value="5000">5 Seconds Inactivity</option>
                    <option value="10000">10 Seconds Inactivity</option>
                    <option value="0">Disabled (Manual Jump to Bottom)</option>
                </select>
            </div>
            <div style="margin-bottom: 16px;">
                <button class="action-btn -highlight" onclick="autoDetectHostTheme()" style="width: 100%; padding: 10px; border-radius: 8px; font-weight: bold;"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg> Auto-Detect Native Host Theme</button>
            </div>
        </div>
    </div>

    <!-- Multi-Pane Layout & Split-Screen Manager Modal -->
    <div id="layout-modal" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(10px); z-index: 10010; padding: 20px; overflow-y: auto;">
        <div style="max-width: 540px; margin: 0 auto; background: #1e293b; border: 1.5px solid #38bdf8; border-radius: 16px; padding: 20px; box-shadow: 0 20px 50px rgba(0,0,0,0.8); color: #f8fafc;">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
                <h2 style="color: #38bdf8; font-size: 18px; margin: 0; display: flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="9" x2="21" y2="9"/><line x1="9" y1="21" x2="9" y2="9"/></svg> Multi-Pane Layout Manager</h2>
                <button onclick="document.getElementById('layout-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 24px; cursor: pointer;">✕</button>
            </div>
            
            <div style="margin-bottom: 16px;">
                <label style="color: #94a3b8; font-size: 12px; font-weight: bold; text-transform: uppercase; display: block; margin-bottom: 8px;">Split Active Pane:</label>
                <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;">
                    <button class="cmd-chip -tmux" style="padding: 10px; font-size: 13px;" onclick="triggerAction('tmux-split-v'); document.getElementById('layout-modal').style.display='none';"><svg class="chip-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="12" y1="3" x2="12" y2="21"/></svg> Split Vertical (Right)</button>
                    <button class="cmd-chip -tmux" style="padding: 10px; font-size: 13px;" onclick="triggerAction('tmux-split-h'); document.getElementById('layout-modal').style.display='none';"><svg class="chip-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="12" x2="21" y2="12"/></svg> Split Horizontal (Down)</button>
                </div>
            </div>

            <div style="margin-bottom: 16px;">
                <label style="color: #94a3b8; font-size: 12px; font-weight: bold; text-transform: uppercase; display: block; margin-bottom: 8px;">Tmux Layout Presets:</label>
                <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;">
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-layout tiled')"><svg class="chip-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg> Tiled Grid</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-layout even-vertical')"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="3" y1="8" x2="21" y2="8"/><line x1="3" y1="16" x2="21" y2="16"/></svg> Even Vertical</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-layout even-horizontal')"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="8" y1="3" x2="8" y2="21"/><line x1="16" y1="3" x2="16" y2="21"/></svg> Even Horizontal</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-layout main-vertical')"><svg class="chip-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="12" y1="3" x2="12" y2="21"/></svg> Main Vertical</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-layout main-horizontal')"><svg class="chip-icon" viewBox="0 0 24 24"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="3" y1="12" x2="21" y2="12"/></svg> Main Horizontal</button>
                </div>
            </div>

            <div style="margin-bottom: 16px;">
                <label style="color: #94a3b8; font-size: 12px; font-weight: bold; text-transform: uppercase; display: block; margin-bottom: 8px;">Pane Navigation & Focus:</label>
                <div style="display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px;">
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-pane -L')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="15 18 9 12 15 6"/></svg> Left</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-pane -R')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></svg> Right</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-pane -U')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="18 15 12 9 6 15"/></svg> Up</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux select-pane -D')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg> Down</button>
                </div>
            </div>

            <div>
                <label style="color: #94a3b8; font-size: 12px; font-weight: bold; text-transform: uppercase; display: block; margin-bottom: 8px;">Pane Operations:</label>
                <div style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px;">
                    <button class="cmd-chip -tmux" onclick="triggerAction('tmux-zoom')"><svg class="chip-icon" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/><line x1="11" y1="8" x2="11" y2="14"/><line x1="8" y1="11" x2="14" y2="11"/></svg> Zoom Pane</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('tmux-sync-panes')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg> Sync All Panes</button>
                    <button class="cmd-chip -tmux" onclick="triggerAction('cmd:tmux rotate-window')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/></svg> Rotate Panes</button>
                    <button class="cmd-chip -tmux" style="border-color: #f87171; color: #f87171;" onclick="triggerAction('tmux-kill-pane')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg> Close Active Pane</button>
                </div>
            </div>
        </div>
    </div>

    <!-- Mission Control Visual Workspace Switcher Overlay -->
    <div id="mission-control-modal" style="display: none; position: fixed; inset: 0; background: rgba(10,15,29,0.94); backdrop-filter: blur(20px); -webkit-backdrop-filter: blur(20px); z-index: 10090; flex-direction: column; overflow: hidden; animation: mcFadeIn 0.25s cubic-bezier(0.16, 1, 0.3, 1);">
        <!-- Mission Control Header Bar -->
        <div style="padding: 14px 20px; background: rgba(0, 0, 0, 0.95); border-bottom: 1.5px solid #38bdf8; display: flex; justify-content: space-between; align-items: center; gap: 14px; flex-wrap: wrap;">
            <div style="display: flex; align-items: center; gap: 10px;">
                <span style="font-size: 18px; color: #38bdf8; font-weight: 800; letter-spacing: 0.5px; display: flex; align-items: center; gap: 8px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><rect x="3" y="3" width="7" height="7"/><rect x="14" y="3" width="7" height="7"/><rect x="14" y="14" width="7" height="7"/><rect x="3" y="14" width="7" height="7"/></svg> Mission Control</span>
                <span id="mc-sessions-count-badge" style="background: #0284c7; color: #fff; border-radius: 12px; padding: 2px 9px; font-size: 11px; font-weight: 700;">0 Workspaces</span>
            </div>
            
            <div style="display: flex; align-items: center; gap: 8px; flex: 1; max-width: 420px; min-width: 220px;">
                <input type="text" id="mc-search-input" class="dictation-input" placeholder="Search workspaces or active commands..." style="margin-bottom: 0; font-size: 13px; padding: 8px 12px; width: 100%; border: 1.5px solid #38bdf8;" oninput="renderMissionControlGrid()">
            </div>

            <div style="display: flex; align-items: center; gap: 8px;">
                <button class="small-btn -primary" onclick="promptCreateNewWorkspace()" style="padding: 6px 12px; font-size: 12px; font-weight: 700;"><svg class="btn-icon" viewBox="0 0 24 24"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg> New Workspace</button>
                <button class="small-btn" onclick="loadMissionControlData()" style="padding: 6px 10px;"><svg class="btn-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg> Refresh</button>
                <button onclick="closeMissionControlModal()" style="background: none; border: none; color: #94a3b8; font-size: 22px; cursor: pointer; padding: 0 4px;" title="Close (Esc)">✕</button>
            </div>
        </div>

        <!-- Mission Control Grid Area -->
        <div id="mc-grid-scroll-area" style="flex: 1; overflow-y: auto; padding: 20px; scrollbar-width: thin;">
            <div id="mc-grid-container" style="display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 16px;">
                <!-- Cards dynamically rendered here -->
            </div>
        </div>
    </div>

    <!-- Fast Tmux Session Switcher & Workspace Manager Modal -->
    <div id="session-manager-modal" class="modal-backdrop-dismissible" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.88); backdrop-filter: blur(12px); z-index: 10080; align-items: center; justify-content: center; padding: clamp(6px, 1.5vw, 12px); box-sizing: border-box;">
        <div style="background: #1e293b; border: 1.5px solid #38bdf8; border-radius: 14px; width: min(96vw, 720px); max-width: 100%; max-height: calc(100dvh - 16px); display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 20px 50px rgba(0,0,0,0.8); box-sizing: border-box;">
            <!-- Modal Header -->
            <div style="padding: 14px 16px; background: rgba(0, 0, 0, 0.9); border-bottom: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap;">
                <div style="display: flex; align-items: center; gap: 10px;">
                    <span style="color: #38bdf8; font-weight: 800; font-size: 16px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><rect x="4" y="4" width="16" height="16" rx="2"/><polyline points="8 10 12 14 8 18"/></svg> tmux Sessions & Workspaces</span>
                    <span id="session-manager-count-badge" style="background: #0284c7; color: #fff; border-radius: 12px; padding: 2px 8px; font-size: 11px; font-weight: 700;">0 Sessions</span>
                </div>
                <div style="display: flex; align-items: center; gap: 8px;">
                    <button class="small-btn -primary" onclick="loadSessionManagerData()"><svg class="btn-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg> Refresh</button>
                    <button onclick="document.getElementById('session-manager-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 20px; cursor: pointer;">✕</button>
                </div>
            </div>

            <!-- Gesture Mode & Create Session Form -->
            <div style="padding: 12px 16px; background: rgba(0, 0, 0, 0.6); border-bottom: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;">
                <!-- New Session Form -->
                <div style="display: flex; gap: 6px; align-items: center; flex: 1; min-width: 260px;">
                    <input type="text" id="new-session-name-input" class="dictation-input" placeholder="New tmux session name..." style="margin-bottom: 0; font-size: 12px; padding: 6px 10px; flex: 1;" onkeypress="if(event.key==='Enter') handleCreateNewSession();">
                    <button class="small-btn -primary" onclick="handleCreateNewSession()"><svg class="btn-icon" viewBox="0 0 24 24"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg> Create Session</button>
                </div>

                <!-- Gesture Mode Control Removed and moved to Quick Keys -->
            </div>

            <!-- Session List Container -->
            <div id="session-manager-list" style="flex: 1; overflow-y: auto; padding: 14px; display: flex; flex-direction: column; gap: 10px;">
                <div style="color: #94a3b8; font-size: 13px; text-align: center; padding: 20px;">Loading sessions...</div>
            </div>

            <!-- Quick Presets Footer -->
            <div style="padding: 10px 16px; background: #000000; border-top: 1px solid #334155; display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;">
                <span style="font-size: 11px; color: #94a3b8; font-weight: bold;"><svg class="nav-icon" viewBox="0 0 24 24"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg> Quick Presets:</span>
                <div style="display: flex; gap: 6px; flex-wrap: wrap;">
                    <button class="small-btn" onclick="quickCreateSessionPreset('work')"><svg class="chip-icon" viewBox="0 0 24 24"><rect x="2" y="7" width="20" height="14" rx="2"/><path d="M16 21V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v16"/></svg> work</button>
                    <button class="small-btn" onclick="quickCreateSessionPreset('dev')"><svg class="chip-icon" viewBox="0 0 24 24"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg> dev</button>
                    <button class="small-btn" onclick="quickCreateSessionPreset('logs')"><svg class="chip-icon" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></svg> logs</button>
                    <button class="small-btn" onclick="quickCreateSessionPreset('monitor')"><svg class="chip-icon" viewBox="0 0 24 24"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg> monitor</button>
                </div>
            </div>
        </div>
    </div>

    <!-- Computer / Node Sockets & Sessions View Modal -->
    <div id="node-view-modal" class="modal-backdrop-dismissible" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.88); backdrop-filter: blur(12px); z-index: 10080; align-items: center; justify-content: center; padding: clamp(6px, 1.5vw, 12px); box-sizing: border-box;">
        <div style="background: #1e293b; border: 1.5px solid #38bdf8; border-radius: 14px; width: min(96vw, 860px); max-width: 100%; max-height: calc(100dvh - 16px); display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 20px 50px rgba(0,0,0,0.8); box-sizing: border-box;">
            <!-- Modal Header -->
            <div style="padding: 14px 16px; background: rgba(0, 0, 0, 0.9); border-bottom: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;">
                <div style="display: flex; align-items: center; gap: 10px; flex-wrap: wrap;">
                    <span style="color: #38bdf8; font-weight: 800; font-size: 16px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8;"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg> Node & Fleet Management</span>
                    
                    <div style="display: flex; align-items: center; gap: 6px; background: #000000; border: 1.5px solid #38bdf8; border-radius: 8px; padding: 2px 8px;">
                        <span style="font-size: 11px; color: #94a3b8; font-weight: bold;">Scope:</span>
                        <select id="node-scope-select" onchange="changeNodeScope(this.value)" style="background: transparent; color: #38bdf8; border: none; font-size: 12px; font-weight: bold; outline: none; cursor: pointer;">
                            <option value="all">[ALL] Nodes & Sockets</option>
                            <option value="local">[Local] Node Only (tp)</option>
                            <option value="tailnet">[Fleet] Tailnet Remotes</option>
                            <option value="selected">[Scope Set] Selected Only</option>
                        </select>
                    </div>

                    <div style="display: inline-flex; background: #000000; border: 1px solid #334155; border-radius: 8px; padding: 2px;">
                        <button id="node-view-top-btn" class="drawer-tab active" onclick="switchNodeViewMode('top')" style="border-radius: 6px; padding: 4px 10px;"><svg class="nav-icon" viewBox="0 0 24 24"><line x1="4" y1="21" x2="4" y2="14"/><line x1="4" y1="10" x2="4" y2="3"/><line x1="12" y1="21" x2="12" y2="12"/><line x1="12" y1="8" x2="12" y2="3"/><line x1="20" y1="21" x2="20" y2="16"/><line x1="20" y1="12" x2="20" y2="3"/><line x1="1" y1="14" x2="7" y2="14"/><line x1="9" y1="8" x2="15" y2="8"/><line x1="17" y1="16" x2="23" y2="16"/></svg> Grid Cards</button>
                        <button id="node-view-list-btn" class="drawer-tab" onclick="switchNodeViewMode('list')" style="border-radius: 6px; padding: 4px 10px;"><svg class="nav-icon" viewBox="0 0 24 24"><line x1="8" y1="6" x2="21" y2="6"/><line x1="8" y1="12" x2="21" y2="12"/><line x1="8" y1="18" x2="21" y2="18"/><line x1="3" y1="6" x2="3.01" y2="6"/><line x1="3" y1="12" x2="3.01" y2="12"/><line x1="3" y1="18" x2="3.01" y2="18"/></svg> Table List</button>
                    </div>
                </div>
                <div style="display: flex; align-items: center; gap: 8px;">
                    <button class="small-btn -primary" onclick="openSessionManagerModal()" title="Open Session Manager"><svg class="btn-icon" viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="16" rx="2"/><polyline points="8 10 12 14 8 18"/></svg> Sessions</button>
                    <button class="small-btn -primary" onclick="toggleSwipeNavSetting()" id="swipe-nav-toggle-btn" title="Toggle PWA Session Swipe Navigation"><svg class="nav-icon" viewBox="0 0 24 24"><path d="M18 11V6a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v0"/><path d="M14 10V4a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v6"/><path d="M10 10.5V6a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v8"/><path d="M18 8a2 2 0 0 1 2 2v4a8 8 0 0 1-8 8h-2c-2.8 0-4.5-.86-5.99-2.34l-3.6-3.6a2 2 0 0 1 2.83-2.83l1.76 1.76V6a2 2 0 0 1 4 0v5"/></svg> Swipe: ON</button>
                    <button class="small-btn -primary" onclick="loadNodeSocketsData()" title="Refresh Nodes"><svg class="btn-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg> Refresh</button>
                    <button onclick="document.getElementById('node-view-modal').style.display='none'" style="background: none; border: none; color: #94a3b8; font-size: 20px; cursor: pointer;">✕</button>
                </div>
            </div>

            <!-- Filter & Search Bar -->
            <div style="padding: 10px 16px; background: rgba(0, 0, 0, 0.5); border-bottom: 1px solid #334155; display: flex; gap: 10px; align-items: center;">
                <input type="text" id="node-socket-search-input" class="dictation-input" placeholder="Search computer, node, socket, or session..." style="margin-bottom: 0; font-size: 13px; padding: 8px 12px;" oninput="renderNodeSocketsView()">
            </div>

            <!-- Scrollable Content Area -->
            <div id="node-sockets-content-area" style="flex: 1; overflow-y: auto; padding: 14px;">
                <!-- Rendered dynamically in 'top' or 'list' view mode -->
            </div>

            <!-- Multi-Select Floating Action Toolbar & Output Cards Container -->
            <div id="node-sockets-toolbar" style="display: none; padding: 12px 16px; background: #000000; border-top: 1.5px solid #38bdf8; flex-direction: column; gap: 10px;">
                <div style="display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;">
                    <div style="display: flex; align-items: center; gap: 8px;">
                        <span id="node-selected-count-badge" style="background: #0284c7; color: #ffffff; border-radius: 12px; padding: 2px 10px; font-size: 11px; font-weight: 700;">0 Selected</span>
                        <span style="font-size: 12px; color: #94a3b8;">Multi-Session Controls</span>
                    </div>
                    <div style="display: flex; gap: 6px; align-items: center; flex-wrap: wrap;">
                        <input type="text" id="multi-cmd-input" class="dictation-input" placeholder="Type command for selected..." style="width: 200px; margin-bottom: 0; padding: 6px 10px; font-size: 12px;">
                        <button class="small-btn -primary" onclick="executeMultiAction('cmd')"><svg class="btn-icon" viewBox="0 0 24 24"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Send to Selected</button>
                        <button class="small-btn" onclick="executeMultiAction('attach')"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M21 10c0 7-9 13-9 13s-9-6-9-13a9 9 0 0 1 18 0z"/><circle cx="12" cy="10" r="3"/></svg> Attach Active</button>
                        <button class="small-btn" onclick="executeMultiAction('sync')"><svg class="btn-icon" viewBox="0 0 24 24"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg> Sync Panes</button>
                        <button class="small-btn -danger" onclick="executeMultiAction('kill')"><svg class="btn-icon" viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg> Kill Selected</button>
                    </div>
                </div>

                <!-- Expandable Multi-Session Execution Output Cards Container -->
                <div id="multi-action-results-box" style="display: none; flex-direction: column; gap: 6px; max-height: 240px; overflow-y: auto; background: #1e293b; border: 1px solid #334155; border-radius: 8px; padding: 8px 10px; margin-top: 4px;">
                </div>
    <!-- Ctrl+K / Cmd+K Quick Command & Window Palette Modal -->
    <div id="command-palette-modal" class="modal-backdrop-dismissible" style="display: none; position: fixed; inset: 0; background: rgba(15,23,42,0.85); backdrop-filter: blur(12px); z-index: 10095; align-items: flex-start; justify-content: center; padding-top: 60px; padding-left: 16px; padding-right: 16px;">
        <div style="background: rgba(30, 41, 59, 0.95); border: 1.5px solid rgba(56, 189, 248, 0.4); border-radius: 16px; width: 100%; max-width: 640px; box-shadow: 0 25px 60px rgba(0,0,0,0.8); display: flex; flex-direction: column; overflow: hidden;">
            <div style="display: flex; align-items: center; gap: 10px; padding: 14px 16px; border-bottom: 1px solid rgba(56, 189, 248, 0.2); background: rgba(0, 0, 0, 0.6);">
                <svg class="nav-icon" viewBox="0 0 24 24" style="width: 20px; height: 20px; color: #38bdf8;"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
                <input id="cmd-palette-input" type="text" placeholder="Type a window, node, command, or shortcut (e.g., tp, git, zoom)..." style="flex: 1; background: transparent; border: none; outline: none; color: #f8fafc; font-size: 15px; font-weight: 600; font-family: inherit;" oninput="filterCommandPaletteItems(this.value)">
                <button onclick="closeCommandPaletteModal()" style="background: none; border: none; color: #94a3b8; font-size: 18px; cursor: pointer;">✕</button>
            </div>
            <div id="cmd-palette-results" style="max-height: 380px; overflow-y: auto; padding: 8px 10px; display: flex; flex-direction: column; gap: 4px;">
            </div>
            <div style="padding: 8px 16px; background: #000000; border-top: 1px solid #1e293b; display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: #64748b;">
                <span>Navigation: <kbd style="background: #1e293b; color: #94a3b8; padding: 1px 4px; border-radius: 3px;">▲/▼</kbd> Navigate &nbsp; <kbd style="background: #1e293b; color: #94a3b8; padding: 1px 4px; border-radius: 3px;">↵</kbd> Select</span>
                <span>SysControl PWA Palette</span>
            </div>
        </div>
    </div>

    <!-- PWA Session Swipe HUD Toast -->
    <div id="swipe-nav-hud" style="position: fixed; top: 48px; left: 50%; transform: translateX(-50%) translateY(-20px); opacity: 0; pointer-events: none; z-index: 10090; background: rgba(0, 0, 0, 0.92); border: 1.5px solid #38bdf8; color: #7dd3fc; border-radius: 20px; padding: 6px 16px; font-size: 13px; font-weight: bold; box-shadow: 0 8px 24px rgba(0,0,0,0.6), 0 0 16px rgba(56, 189, 248, 0.4); transition: all 0.25s cubic-bezier(0.16, 1, 0.3, 1); display: flex; align-items: center; gap: 8px;">
        <span id="swipe-nav-hud-text">◀ Next Session</span>
    </div>
    <div id="trix-gesture-hud" style="position: fixed; top: 88px; left: 50%; transform: translateX(-50%) translateY(-10px); opacity: 0; pointer-events: none; z-index: 10091; background: rgba(2, 6, 23, 0.94); border: 1.5px solid #38bdf8; color: #e2e8f0; border-radius: 14px; padding: 8px 14px; font-size: 11px; font-family: monospace; box-shadow: 0 10px 30px rgba(0,0,0,0.75); transition: all 0.2s cubic-bezier(0.16, 1, 0.3, 1); display: flex; flex-direction: column; align-items: center; gap: 4px; max-width: 92vw;">
        <div id="trix-gesture-hud-path" style="display: flex; align-items: center; gap: 4px; flex-wrap: wrap; justify-content: center;"></div>
        <div id="trix-gesture-hud-siblings" style="color: #7dd3fc; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 86vw;"></div>
    </div>

    <script>
    let currentTmuxSocket = localStorage.getItem('syscontrol_active_socket') || 'default';
    let currentNodeViewMode = localStorage.getItem('syscontrol_node_view_mode') || 'top';
    let currentScopeSetting = localStorage.getItem('syscontrol_node_scope') || 'all';
    let isSwipeNavEnabled = localStorage.getItem('syscontrol_swipe_nav_enabled') !== 'false';
    let nodeSocketsData = [];
    let selectedNodeSessions = new Set();

    async function switchActiveTmuxSocket(sockName) {
        if (!sockName) return;
        currentTmuxSocket = sockName;
        if (window.trixNavState) {
            window.trixNavState.socket = sockName;
            window.trixNavState.window = '';
            window.trixNavState.pane = '';
        }
        try { localStorage.setItem('syscontrol_active_socket', sockName); } catch(e){}
        try {
            await fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    action: 'tmux-switch-socket',
                    node: window.trixNavState ? window.trixNavState.node : 'local',
                    socket: sockName
                })
            });
        } catch(e) {}
        showSwipeHUDToast(`Active Socket: [${sockName}]`);
        updateTmuxWindowPillBar();
        updateActiveNodeBadge();
        loadNodeTTYSwitcher();
        const modal = document.getElementById('session-manager-modal');
        if (modal && modal.style.display !== 'none') {
            loadSessionManagerData();
        }
    }

    function triggerHaptic(type = 'tap') {
        if ('vibrate' in navigator) {
            try {
                if (type === 'tap') navigator.vibrate(8);
                else if (type === 'swipe') navigator.vibrate(15);
                else if (type === 'action') navigator.vibrate([15, 30, 20]);
            } catch(e) {}
        }
    }

    let commandPaletteIndex = 0;
    let commandPaletteItems = [];

    function openCommandPaletteModal() {
        triggerHaptic('tap');
        const modal = document.getElementById('command-palette-modal');
        if (modal) {
            modal.style.display = 'flex';
            const input = document.getElementById('cmd-palette-input');
            if (input) {
                input.value = '';
                setTimeout(() => input.focus(), 50);
            }
            buildPaletteCatalog();
        }
    }

    function closeCommandPaletteModal() {
        const modal = document.getElementById('command-palette-modal');
        if (modal) modal.style.display = 'none';
    }

    async function buildPaletteCatalog() {
        commandPaletteItems = [
            { id: 'act-paste', title: 'Paste iPhone Clipboard to Terminal', category: 'Action', action: () => pasteClipboardToTerminal() },
            { id: 'act-keyboard', title: 'Toggle Mobile Soft Keyboard', category: 'Action', action: () => triggerMobileKeyboard() },
            { id: 'act-fzf-suite', title: '⚡ FZF OS Suite & Quick Tools Drawer', category: 'Modal', action: () => openFzfSuiteModal() },
            { id: 'act-nodes', title: 'Computer Node Manager', category: 'Modal', action: () => openNodeViewModal() },
            { id: 'act-mission', title: 'Mission Control Workspaces Grid', category: 'Modal', action: () => openMissionControlModal() },
            { id: 'act-buffer', title: 'Live Text Buffer Overlay', category: 'Overlay', action: () => toggleTopBufferOverlay(true) },
            { id: 'act-zoom', title: 'Zoom Active Pane', category: 'tmux', action: () => triggerAction('tmux-zoom') },
            { id: 'act-sync', title: 'Synchronize Panes', category: 'tmux', action: () => triggerAction('tmux-sync-panes') },
            { id: 'act-split-h', title: '││ Split Pane Horizontally', category: 'tmux', action: () => triggerAction('tmux-split-h') },
            { id: 'act-split-v', title: '── Split Pane Vertically', category: 'tmux', action: () => triggerAction('tmux-split-v') },
            { id: 'act-new-win', title: 'New TTY Window', category: 'tmux', action: () => triggerAction('tmux-new-window') },
            { id: 'act-layouts', title: 'TTY Layouts Picker', category: 'Modal', action: () => openLayoutModal() },
            { id: 'act-drawer', title: 'Toggle Control Drawer', category: 'UI', action: () => toggleSidebar() }
        ];

        // Render static actions immediately (0ms response)
        renderPaletteItems('');

        try {
            const res = await fetch('/api/tmux/hierarchy');
            const data = await res.json();
            if (data && data.windows) {
                data.windows.forEach(w => {
                    commandPaletteItems.push({
                        id: `win-${w.id}`,
                        title: `Window: ${w.session}:${w.name} (${w.panes_count || 1} panes)`,
                        category: 'Window',
                        action: () => selectTmuxWindow(w.id)
                    });
                });
                renderPaletteItems(document.getElementById('cmd-palette-input')?.value || '');
            }
        } catch(e) {}

        try {
            const res = await fetch('/api/nodes/sockets');
            const data = await res.json();
            if (data && data.nodes) {
                data.nodes.forEach(n => {
                    commandPaletteItems.push({
                        id: `node-${n.hostname}`,
                        title: `Computer Node: ${n.hostname} (${n.online ? 'Online' : 'Offline'})`,
                        category: 'Node',
                        action: () => switchNodeTTY(n.hostname, n.ip)
                    });
                });
                renderPaletteItems(document.getElementById('cmd-palette-input')?.value || '');
            }
        } catch(e) {}
    }

    function filterCommandPaletteItems(query) {
        renderPaletteItems(query);
    }

    function renderPaletteItems(query) {
        const container = document.getElementById('cmd-palette-results');
        if (!container) return;

        const q = (query || '').toLowerCase().trim();
        const filtered = commandPaletteItems.filter(item => {
            return item.title.toLowerCase().includes(q) || item.category.toLowerCase().includes(q);
        });

        if (filtered.length === 0) {
            container.innerHTML = '<div style="padding: 16px; text-align: center; color: #64748b; font-size: 13px;">No matching windows, nodes, or actions found</div>';
            return;
        }

        commandPaletteIndex = 0;
        container.innerHTML = filtered.slice(0, 15).map((item, idx) => `
            <div class="cmd-palette-item ${idx === 0 ? '-active' : ''}" data-id="${item.id}" onpointerdown="executePaletteItem('${item.id}', event)" onclick="executePaletteItem('${item.id}', event)" style="display: flex; align-items: center; justify-content: space-between; padding: 10px 12px; border-radius: 8px; cursor: pointer; user-select: none; touch-action: manipulation; transition: all 0.15s ease; background: ${idx === 0 ? 'rgba(56, 189, 248, 0.15)' : 'transparent'}; border: 1px solid ${idx === 0 ? 'rgba(56, 189, 248, 0.4)' : 'transparent'};">
                <span style="font-size: 13px; color: ${idx === 0 ? '#38bdf8' : '#f8fafc'}; font-weight: 700; pointer-events: none;">${item.title}</span>
                <span style="font-size: 10px; background: #000000; color: #94a3b8; border: 1px solid #334155; padding: 2px 6px; border-radius: 4px; font-weight: 700; text-transform: uppercase; pointer-events: none;">${item.category}</span>
            </div>
        `).join('');
    }

    let isExecutingPaletteItem = false;
    function executePaletteItem(id, event) {
        if (event) {
            event.preventDefault();
            event.stopPropagation();
        }
        if (isExecutingPaletteItem) return;
        isExecutingPaletteItem = true;
        setTimeout(() => { isExecutingPaletteItem = false; }, 400);

        triggerHaptic('action');
        const item = commandPaletteItems.find(i => i.id === id);
        if (item && typeof item.action === 'function') {
            closeCommandPaletteModal();
            try {
                item.action();
            } catch (err) {
                console.error("Failed to execute palette action:", err);
            }
        }
    }

    document.addEventListener('keydown', (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
            e.preventDefault();
            openCommandPaletteModal();
        } else if (e.key === 'Escape') {
            closeCommandPaletteModal();
        }
    });

    function openNodeViewModal() {
        const modal = document.getElementById('node-view-modal');
        if (modal) {
            modal.style.display = 'flex';
            loadNodeSocketsData();
            updateSwipeNavBtnUI();

            const headerSel = document.getElementById('header-node-scope-select');
            const modalSel = document.getElementById('node-scope-select');
            if (headerSel) headerSel.value = currentScopeSetting;
            if (modalSel) modalSel.value = currentScopeSetting;
        }
    }

    function changeNodeScope(scopeVal) {
        currentScopeSetting = scopeVal;
        localStorage.setItem('syscontrol_node_scope', scopeVal);

        const headerSel = document.getElementById('header-node-scope-select');
        const modalSel = document.getElementById('node-scope-select');
        if (headerSel && headerSel.value !== scopeVal) headerSel.value = scopeVal;
        if (modalSel && modalSel.value !== scopeVal) modalSel.value = scopeVal;

        updateActiveNodeBadge();
        renderNodeSocketsView();
        showSwipeHUDToast(`Scope: [${scopeVal.toUpperCase()}]`);
    }

    function updateActiveNodeBadge() {
        const badge = document.getElementById('active-node-badge');
        if (!badge) return;

        let localNode = nodeSocketsData.find(n => n.is_self) || { hostname: 'tp', online: true };
        let activeName = localNode.hostname;
        let icon = localNode.online ? '<span class="status-dot -active"></span>' : '<span class="status-dot -danger"></span>';
        let activeSock = typeof currentTmuxSocket !== 'undefined' ? (currentTmuxSocket || 'default') : 'default';

        let scopeLabel = '[ALL]';
        if (currentScopeSetting === 'local') scopeLabel = '[Local]';
        else if (currentScopeSetting === 'tailnet') scopeLabel = '[Fleet]';
        else if (currentScopeSetting === 'selected') scopeLabel = '[Scope Set]';

        let html = `${icon} <span style="font-weight: 800; color: #38bdf8;">[${escapeHtml(activeSock)}]</span> <span style="opacity: 0.5;">:</span> ${escapeHtml(activeName)} <span style="opacity: 0.85; font-size: 10px; color: #38bdf8;">${scopeLabel}</span>`;
        if (badge.innerHTML !== html) badge.innerHTML = html;
    }

    function getFilteredNodesByScope() {
        if (!nodeSocketsData || nodeSocketsData.length === 0) return [];
        
        if (currentScopeSetting === 'local') {
            return nodeSocketsData.filter(n => n.is_self);
        } else if (currentScopeSetting === 'tailnet') {
            return nodeSocketsData.filter(n => !n.is_self);
        } else if (currentScopeSetting === 'selected') {
            return nodeSocketsData.filter(node => {
                return (node.sockets || []).some(sock => {
                    return (sock.sessions || []).some(sess => {
                        return selectedNodeSessions.has(`${node.hostname}:${sock.socket_name}:${sess.name}`);
                    });
                });
            });
        }
        return nodeSocketsData;
    }

    function updateSwipeNavBtnUI() {
        const btn = document.getElementById('swipe-nav-toggle-btn');
        if (btn) {
            btn.textContent = isSwipeNavEnabled ? 'Swipe Nav: ON' : 'Swipe Nav: OFF';
            btn.className = isSwipeNavEnabled ? 'small-btn -primary' : 'small-btn';
        }
    }

    function toggleSwipeNavSetting() {
        isSwipeNavEnabled = !isSwipeNavEnabled;
        localStorage.setItem('syscontrol_swipe_nav_enabled', isSwipeNavEnabled ? 'true' : 'false');
        updateSwipeNavBtnUI();
        showSwipeHUDToast(isSwipeNavEnabled ? 'Session Swipe Nav Enabled' : 'Session Swipe Nav Disabled');
    }

    function switchNodeViewMode(mode) {
        currentNodeViewMode = mode;
        localStorage.setItem('syscontrol_node_view_mode', mode);
        
        document.getElementById('node-view-top-btn')?.classList.toggle('active', mode === 'top');
        document.getElementById('node-view-list-btn')?.classList.toggle('active', mode === 'list');
        
        renderNodeSocketsView();
    }

    async function loadNodeSocketsData() {
        const area = document.getElementById('node-sockets-content-area');
        if (area) area.innerHTML = '<div style="color: #94a3b8; font-size: 13px; text-align: center; padding: 20px;">Loading node sockets and sessions...</div>';
        
        try {
            const res = await fetch('/api/nodes/sockets');
            const data = await res.json();
            if (data.status === 'ok' && data.nodes) {
                nodeSocketsData = data.nodes;
                updateActiveNodeBadge();
                renderNodeSocketsView();
            } else {
                if (area) area.innerHTML = '<div style="color: #ef4444; font-size: 13px; text-align: center; padding: 20px;">Failed to load node sockets</div>';
            }
        } catch (e) {
            if (area) area.innerHTML = '<div style="color: #ef4444; font-size: 13px; text-align: center; padding: 20px;">Network error loading node sockets</div>';
        }
    }

    function toggleSelectAllNode(nodeHost, checkState) {
        const node = nodeSocketsData.find(n => n.hostname === nodeHost);
        if (!node || !node.sockets) return;
        
        node.sockets.forEach(sock => {
            (sock.sessions || []).forEach(sess => {
                const key = `${nodeHost}:${sock.socket_name}:${sess.name}`;
                if (checkState) {
                    selectedNodeSessions.add(key);
                } else {
                    selectedNodeSessions.delete(key);
                }
            });
        });
        renderNodeSocketsView();
    }

    function toggleSelectIndividualSession(nodeHost, sockName, sessName, checkState) {
        const key = `${nodeHost}:${sockName}:${sessName}`;
        if (checkState) {
            selectedNodeSessions.add(key);
        } else {
            selectedNodeSessions.delete(key);
        }
        renderNodeSocketsView();
    }

    function updateMultiSelectToolbarUI() {
        const toolbar = document.getElementById('node-sockets-toolbar');
        const badge = document.getElementById('node-selected-count-badge');
        if (!toolbar || !badge) return;

        const count = selectedNodeSessions.size;
        if (count > 0) {
            toolbar.style.display = 'flex';
            badge.textContent = count;
        } else {
            toolbar.style.display = 'none';
        }
    }

    let mcPollInterval = null;

    function openMissionControlModal() {
        const modal = document.getElementById('mission-control-modal');
        if (modal) {
            modal.style.display = 'flex';
            loadMissionControlData();
            if (mcPollInterval) clearInterval(mcPollInterval);
            mcPollInterval = setInterval(loadMissionControlData, 3000);

            setTimeout(() => {
                const search = document.getElementById('mc-search-input');
                if (search) search.focus();
            }, 80);
        }
    }

    function closeMissionControlModal() {
        if (mcPollInterval) {
            clearInterval(mcPollInterval);
            mcPollInterval = null;
        }
        const modal = document.getElementById('mission-control-modal');
        if (modal) modal.style.display = 'none';
    }

    async function loadMissionControlData() {
        const container = document.getElementById('mc-grid-container');
        const badge = document.getElementById('mc-sessions-count-badge');
        
        try {
            const res = await fetch('/api/tmux/hierarchy');
            const data = await res.json();
            if (data.status === 'ok' && data.sessions) {
                missionControlData = data;
                if (badge) badge.textContent = `${data.sessions.length} Workspaces (${(data.windows || []).length} Windows)`;
                renderMissionControlGrid();
            } else {
                if (container && !missionControlData) container.innerHTML = '<div style="color: #ef4444; font-size: 13px; text-align: center; padding: 30px; grid-column: 1 / -1;">Failed to load workspaces</div>';
            }
        } catch (e) {
            if (container && !missionControlData) container.innerHTML = '<div style="color: #ef4444; font-size: 13px; text-align: center; padding: 30px; grid-column: 1 / -1;">Network error loading workspaces</div>';
        }
    }

    function copyPreviewSnippet(rawText) {
        if (typeof triggerHaptic === 'function') triggerHaptic('tap');
        if (!rawText) return;
        try {
            navigator.clipboard.writeText(rawText);
            if (typeof showSwipeHUDToast === 'function') {
                showSwipeHUDToast('Copied terminal preview to clipboard!');
            } else if (typeof showToast === 'function') {
                showToast('Copied terminal preview to clipboard!');
            }
        } catch (e) {
            alert('Copied output:\n' + rawText.substring(0, 200));
        }
    }

    function renderMissionControlGrid() {
        const container = document.getElementById('mc-grid-container');
        if (!container) return;

        const query = (document.getElementById('mc-search-input')?.value || '').toLowerCase().trim();
        const { sessions = [], windows = [], panes = [] } = missionControlData;

        let filtered = sessions;
        if (query) {
            filtered = sessions.filter(s => {
                const matchName = s.name.toLowerCase().includes(query);
                const sessWins = windows.filter(w => w.session === s.name);
                const matchWins = sessWins.some(w => w.name.toLowerCase().includes(query));
                const sessPanes = panes.filter(p => p.session === s.name);
                const matchPanes = sessPanes.some(p => (p.cmd || '').toLowerCase().includes(query) || (p.title || '').toLowerCase().includes(query));
                const matchSnippet = (s.snippet || []).some(line => line.toLowerCase().includes(query));
                return matchName || matchWins || matchPanes || matchSnippet;
            });
        }

        if (!filtered || filtered.length === 0) {
            container.innerHTML = `<div style="color: #94a3b8; font-size: 14px; text-align: center; padding: 40px; grid-column: 1 / -1;">No matching workspaces found for "${escapeHtml(query)}"</div>`;
            return;
        }

        container.innerHTML = filtered.map(s => {
            const isAttached = s.attached;
            const sessWins = windows.filter(w => w.session === s.name);
            const activeWin = sessWins.find(w => w.active) || sessWins[0];
            const escapedName = s.name.replace(/'/g, "\\'");
            
            // Prefer active window's 10-line snippet, falling back to session snippet
            let previewLines = (activeWin && activeWin.snippet && activeWin.snippet.length > 0) ? activeWin.snippet : ((s.snippet && s.snippet.length > 0) ? s.snippet : ['[Workspace terminal ready - tap to attach]']);
            const rawSnippetText = previewLines.join('\n');
            const safeRawSnippet = rawSnippetText.replace(/'/g, "\\'").replace(/"/g, '&quot;');
            const previewTextHtml = previewLines.map(line => `<div style="white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-family: monospace; line-height: 1.3;">${escapeHtml(line)}</div>`).join('');

            const winsBadgeListHtml = sessWins.map(w => {
                const winEscaped = `${s.name}:${w.index}`.replace(/'/g, "\\'");
                const activeStyle = w.active ? 'background: rgba(56, 189, 248, 0.25); color: #38bdf8; border: 1px solid #0284c7;' : 'background: rgba(30, 41, 59, 0.6); color: #94a3b8; border: 1px solid rgba(148, 163, 184, 0.15);';
                return `<button class="small-btn" style="padding: 2px 7px; font-size: 10px; font-weight: 700; ${activeStyle}" onclick="event.stopPropagation(); selectTmuxWindow('${winEscaped}'); closeMissionControlModal();" title="Select Window ${w.index}: ${escapeHtml(w.name)}">${w.active ? '🟢' : '⚪'} ${w.index}: ${escapeHtml(w.name)}</button>`;
            }).join(' ');

            return `
                <div class="mc-card ${isAttached ? 'active-workspace' : ''}" onclick="switchTmuxSessionName('${escapedName}')" style="background: rgba(0, 0, 0, 0.9); border: 1.5px solid ${isAttached ? '#38bdf8' : 'rgba(56, 189, 248, 0.2)'}; border-radius: 16px; padding: 14px; display: flex; flex-direction: column; gap: 10px; box-shadow: 0 10px 30px rgba(0,0,0,0.5);">
                    <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px;">
                        <div style="display: flex; align-items: center; gap: 8px;">
                            <span style="font-size: 16px; color: #38bdf8; font-weight: 800; font-family: monospace;"><svg class="chip-icon" viewBox="0 0 24 24" style="color:#38bdf8;"><rect x="4" y="4" width="16" height="16" rx="2"/><polyline points="8 10 12 14 8 18"/></svg> ${escapeHtml(s.name)}</span>
                            ${isAttached ? '<span style="background: #0284c7; color: #fff; border-radius: 4px; padding: 2px 7px; font-size: 10px; font-weight: 800; letter-spacing: 0.5px;">ATTACHED</span>' : '<span style="background: #334155; color: #94a3b8; border-radius: 4px; padding: 2px 7px; font-size: 10px;">DETACHED</span>'}
                        </div>
                        <span style="font-size: 11px; color: #94a3b8; font-family: monospace;">${s.windows_count} win</span>
                    </div>

                    <!-- Window Selection Tabs Bar -->
                    <div style="display: flex; gap: 4px; overflow-x: auto; padding-bottom: 2px;" onclick="event.stopPropagation();">
                        ${winsBadgeListHtml}
                    </div>

                    <!-- 10-Line Live ASCII Terminal Viewport -->
                    <div class="mc-preview-box" style="background: #090d16; border: 1px solid #1e293b; border-radius: 10px; padding: 8px 10px; font-size: 11px; color: #38bdf8; max-height: 160px; overflow-y: auto; box-shadow: inset 0 2px 8px rgba(0,0,0,0.8);">
                        <div style="font-size: 10px; color: #64748b; font-weight: bold; margin-bottom: 4px; border-bottom: 1px solid #1e293b; padding-bottom: 4px; display: flex; justify-content: space-between;">
                            <span>📺 PANE TERMINAL SNAPSHOT (10-Line Live)</span>
                            <span>${activeWin ? escapeHtml(activeWin.name) : 'main'}</span>
                        </div>
                        <div style="font-family: monospace; color: #7dd3fc; line-height: 1.35;">
                            ${previewTextHtml}
                        </div>
                    </div>

                    <!-- Interactive Workspace Card Action Bar -->
                    <div style="display: flex; justify-content: space-between; align-items: center; gap: 6px;" onclick="event.stopPropagation();">
                        <button class="small-btn -primary" style="flex: 1; padding: 7px 10px; font-weight: 700;" onclick="switchTmuxSessionName('${escapedName}')">🚀 Focus</button>
                        <button class="small-btn" style="padding: 7px 10px; background: rgba(56, 189, 248, 0.15); color: #38bdf8; border: 1px solid #0284c7;" onclick="triggerAction('tmux-split-v'); closeMissionControlModal();" title="Split Pane Vertically">✂️ Split</button>
                        <button class="small-btn" style="padding: 7px 10px;" onclick="copyPreviewSnippet('${safeRawSnippet}')" title="Copy 10-line Terminal Output">📋 Copy</button>
                        <button class="small-btn" style="padding: 7px 10px;" onclick="promptRenameSession('${escapedName}')" title="Rename Workspace">✏️</button>
                        <button class="small-btn -danger" style="padding: 7px 10px;" onclick="killTmuxSession('${escapedName}')" title="Kill Workspace">✕</button>
                    </div>
                </div>
            `;
        }).join('');
    }

    function promptCreateNewWorkspace() {
        const val = prompt('Enter name for new workspace session:');
        if (val && val.trim()) {
            fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'tmux-new-session', session: val.trim() })
            }).then(r => r.json()).then(data => {
                if (data.success) {
                    showSwipeHUDToast(`Workspace \'${val.trim()}' Created!`);
                    loadMissionControlData();
                    updateTmuxWindowPillBar();
                } else {
                    alert('Error creating workspace: ' + (data.message || 'Unknown error'));
                }
            });
        }
    }

    function escapeHtml(str) {
        if (!str) return '';
        return String(str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    document.addEventListener('keydown', (e) => {
        if (e.altKey && (e.key === 'm' || e.key === 'M')) {
            e.preventDefault();
            const modal = document.getElementById('mission-control-modal');
            if (modal && modal.style.display === 'flex') {
                closeMissionControlModal();
            } else {
                openMissionControlModal();
            }
        } else if (e.key === 'Escape') {
            const modal = document.getElementById('mission-control-modal');
            if (modal && modal.style.display === 'flex') {
                closeMissionControlModal();
            }
        }
    });

    function openSessionManagerModal() {
        const modal = document.getElementById('session-manager-modal');
        if (modal) {
            modal.style.display = 'flex';
            loadSessionManagerData();
            const sel = document.getElementById('gesture-mode-select');
            if (sel) sel.value = gestureModeSetting;
        }
    }

    async function loadSessionManagerData() {
        const list = document.getElementById('session-manager-list');
        const badge = document.getElementById('session-manager-count-badge');
        if (list) list.innerHTML = '<div style="color: #94a3b8; font-size: 13px; text-align: center; padding: 20px;">Loading sessions...</div>';
        
        try {
            const res = await fetch(`/api/tmux/hierarchy?socket=${encodeURIComponent(currentTmuxSocket || 'default')}`);
            const data = await res.json();
            if (data.status === 'ok' && data.sessions) {
                if (badge) badge.textContent = `${data.sessions.length} Sessions [${currentTmuxSocket || 'default'}]`;
                renderSessionManagerList(data.sessions, data.windows);
            } else {
                if (list) list.innerHTML = '<div style="color: #ef4444; font-size: 13px; text-align: center; padding: 20px;">Failed to load tmux sessions</div>';
            }
        } catch (e) {
            if (list) list.innerHTML = '<div style="color: #ef4444; font-size: 13px; text-align: center; padding: 20px;">Network error loading sessions</div>';
        }
    }

    function renderSessionManagerList(sessions, windows) {
        const list = document.getElementById('session-manager-list');
        if (!list) return;

        if (!sessions || sessions.length === 0) {
            list.innerHTML = '<div style="color: #94a3b8; font-size: 13px; text-align: center; padding: 20px;">No active tmux sessions found for socket \'' + escapeHtml(currentTmuxSocket || 'default') + '\'. Create one below!</div>';
            return;
        }

        const escapedSock = (currentTmuxSocket || 'default').replace(/'/g, "\\'");

        list.innerHTML = sessions.map(s => {
            const sessWins = (windows || []).filter(w => w.session === s.name);
            const winListStr = sessWins.map(w => `${w.active ? '<span class="status-dot -active"></span>' : '<span class="status-dot -idle"></span>'} ${w.name}`).join('  |  ') || '1 window';
            const escapedName = s.name.replace(/'/g, "\\'");

            return `
                <div style="background: #000000; border: 1.5px solid ${s.attached ? '#38bdf8' : '#334155'}; border-radius: 10px; padding: 12px; display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap;">
                    <div style="display: flex; flex-direction: column; gap: 4px; flex: 1; min-width: 200px;">
                        <div style="display: flex; align-items: center; gap: 8px;">
                            <span style="font-size: 15px; color: #38bdf8; font-weight: 800; font-family: monospace; display: inline-flex; align-items: center; gap: 4px;"><svg class="menu-icon" viewBox="0 0 24 24" style="color: #38bdf8; width: 16px; height: 16px;"><rect x="4" y="4" width="16" height="16" rx="2"/><polyline points="8 10 12 14 8 18"/></svg> ${s.name}</span>
                            ${s.attached ? '<span style="background: #0284c7; color: #fff; border-radius: 4px; padding: 1px 6px; font-size: 10px; font-weight: 700;">ATTACHED</span>' : '<span style="background: #334155; color: #94a3b8; border-radius: 4px; padding: 1px 6px; font-size: 10px;">DETACHED</span>'}
                            <span style="font-size: 11px; color: #94a3b8;">(${s.windows_count} windows)</span>
                        </div>
                        <div style="font-size: 11px; color: #64748b; font-family: monospace;">${winListStr}</div>
                    </div>

                    <div style="display: flex; gap: 6px; align-items: center;">
                        <button class="small-btn -primary" onclick="switchTmuxSessionName('${escapedName}', '${escapedSock}')">Switch & Attach <svg class="run-icon-svg" viewBox="0 0 24 24" style="margin-left:2px;"><polygon points="5 3 19 12 5 21 5 3"/></svg></button>
                        <button class="small-btn" onclick="promptRenameSession('${escapedName}')"><svg class="btn-icon" viewBox="0 0 24 24"><path d="M12 20h9"/><path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z"/></svg> Rename</button>
                        <button class="small-btn -danger" onclick="killTmuxSession('${escapedName}')"><svg class="btn-icon" viewBox="0 0 24 24"><polyline points="3 6 5 6 21 6"/><path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"/><line x1="10" y1="11" x2="10" y2="17"/><line x1="14" y1="11" x2="14" y2="17"/></svg> Kill</button>
                    </div>
                </div>
            `;
        }).join('');
    }

    async function switchTmuxSessionName(sessName, socketName) {
        const targetSock = socketName || currentTmuxSocket || 'default';
        currentTmuxSocket = targetSock;
        if (window.trixNavState) {
            window.trixNavState.socket = targetSock;
            window.trixNavState.session = sessName;
        }
        try {
            localStorage.setItem('syscontrol_active_socket', targetSock);
            localStorage.setItem('syscontrol_active_session', sessName);
        } catch(e){}

        await fetch('/api/action', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                action: 'tmux-switch-session',
                node: window.trixNavState ? window.trixNavState.node : 'local',
                session: sessName,
                socket: targetSock
            })
        });
        showSwipeHUDToast(`Switched to Session: ${sessName} [${targetSock}]`);
        const modal = document.getElementById('session-manager-modal');
        if (modal) modal.style.display = 'none';
        const nodeModal = document.getElementById('node-view-modal');
        if (nodeModal) nodeModal.style.display = 'none';
        if (typeof updateTmuxWindowPillBar === 'function') updateTmuxWindowPillBar();
        if (typeof updateActiveNodeBadge === 'function') updateActiveNodeBadge();
        if (typeof loadNodeTTYSwitcher === 'function') loadNodeTTYSwitcher();
        if (typeof loadNodeSocketsData === 'function') loadNodeSocketsData();
        try { document.getElementById('term-frame')?.contentWindow?.focus(); } catch(e){}
    }

    async function handleCreateNewSession() {
        const input = document.getElementById('new-session-name-input');
        const val = (input?.value || '').trim();
        if (!val) {
            alert('Please enter a session name');
            return;
        }
        try {
            const res = await fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'tmux-new-session', session: val, socket: currentTmuxSocket })
            });
            const data = await res.json();
            if (data.success) {
                showSwipeHUDToast(`Session '${val}' Created! [${currentTmuxSocket}]`);
                if (input) input.value = '';
                loadSessionManagerData();
                updateTmuxWindowPillBar();
            } else {
                alert('Error creating session: ' + (data.message || 'Unknown error'));
            }
        } catch (e) {
            alert('Failed to connect to server');
        }
    }

    async function quickCreateSessionPreset(name) {
        try {
            const res = await fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'tmux-new-session', session: name, socket: currentTmuxSocket })
            });
            const data = await res.json();
            if (data.success) {
                showSwipeHUDToast(`Session '${name}' Created! [${currentTmuxSocket}]`);
                loadSessionManagerData();
                updateTmuxWindowPillBar();
            }
        } catch (e) {}
    }

    function toggleSwipeNavSetting() {
        window.isSwipeNavEnabled = !window.isSwipeNavEnabled;
        try { localStorage.setItem('syscontrol_swipe_nav_enabled', window.isSwipeNavEnabled); } catch(e){}
        updateSwipeNavBtnUI();
        showSwipeHUDToast(window.isSwipeNavEnabled ? 'PWA Session Swipe: ENABLED' : 'PWA Session Swipe: DISABLED');
    }

    function updateSwipeNavBtnUI() {
        const btn = document.getElementById('swipe-nav-toggle-btn');
        if (btn) {
            btn.innerHTML = window.isSwipeNavEnabled ? '<svg class="nav-icon" viewBox="0 0 24 24"><path d="M18 11V6a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v0"/><path d="M14 10V4a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v6"/><path d="M10 10.5V6a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v8"/><path d="M18 8a2 2 0 0 1 2 2v4a8 8 0 0 1-8 8h-2c-2.8 0-4.5-.86-5.99-2.34l-3.6-3.6a2 2 0 0 1 2.83-2.83l1.76 1.76V6a2 2 0 0 1 4 0v5"/></svg> Swipe: ON' : '<svg class="nav-icon" viewBox="0 0 24 24"><path d="M18 11V6a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v0"/><path d="M14 10V4a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v6"/><path d="M10 10.5V6a2 2 0 0 0-2-2v0a2 2 0 0 0-2 2v8"/><path d="M18 8a2 2 0 0 1 2 2v4a8 8 0 0 1-8 8h-2c-2.8 0-4.5-.86-5.99-2.34l-3.6-3.6a2 2 0 0 1 2.83-2.83l1.76 1.76V6a2 2 0 0 1 4 0v5"/></svg> Swipe: OFF';
            btn.style.background = window.isSwipeNavEnabled ? '#0284c7' : '#334155';
            btn.style.borderColor = window.isSwipeNavEnabled ? '#38bdf8' : '#475569';
        }
    }

    function setGestureModeSetting(mode) {
        window.gestureModeSetting = mode;
        try { localStorage.setItem('syscontrol_gesture_mode', mode); } catch(e){}
        const badge = document.getElementById('gesture-mode-badge');
        if (badge) badge.innerText = `Mode: ${mode.toUpperCase()}`;
        showSwipeHUDToast(`Swipe Mode set to: ${mode.toUpperCase()}`);
    }

    async function killTmuxSession(sessName) {
        if (!confirm(`Are you sure you want to kill tmux session '${sessName}'?`)) return;
        try {
            await fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'tmux-kill-session', session: sessName, socket: currentTmuxSocket })
            });
            showSwipeHUDToast(`Killed session: ${sessName}`);
            loadSessionManagerData();
            updateTmuxWindowPillBar();
        } catch (e) {}
    }

    function promptRenameSession(oldName) {
        const newName = prompt(`Enter new session name for '${oldName}':`, oldName);
        if (newName && newName !== oldName) {
            fetch('/api/action', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action: 'tmux-rename-session', old_session: oldName, new_session: newName, socket: currentTmuxSocket })
            }).then(() => {
                showSwipeHUDToast(`Renamed session to ${newName}`);
                loadSessionManagerData();
                updateTmuxWindowPillBar();
            });
        }
    }

    function renderNodeSocketsView() {
        const area = document.getElementById('node-sockets-content-area');
        if (!area) return;

        const filterVal = (document.getElementById('node-socket-search-input')?.value || '').toLowerCase().trim();
        updateMultiSelectToolbarUI();
        updateActiveNodeBadge();

        const scopedNodes = getFilteredNodesByScope();

        if (!scopedNodes || scopedNodes.length === 0) {
            area.innerHTML = `<div style="color: #94a3b8; font-size: 13px; text-align: center; padding: 20px;">No nodes or sockets match scope [${currentScopeSetting.toUpperCase()}]</div>`;
            return;
        }

        // Fleet Metrics Banner Summary
        let totalFleetNodes = scopedNodes.length;
        let onlineCount = scopedNodes.filter(n => n.online).length;
        let totalSockets = 0;
        let totalSessions = 0;
        scopedNodes.forEach(n => {
            (n.sockets || []).forEach(s => {
                totalSockets++;
                totalSessions += (s.sessions || []).length;
            });
        });

        let htmlBanner = `
            <div style="background: rgba(0, 0, 0, 0.7); border: 1px solid #334155; border-radius: 10px; padding: 10px 14px; margin-bottom: 12px; display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap;">
                <div style="display: flex; gap: 12px; align-items: center; flex-wrap: wrap;">
                    <span style="font-size: 12px; color: #f8fafc; font-weight: bold; display: inline-flex; align-items: center; gap: 4px;"><svg class="nav-icon" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg> Fleet: <span style="color: #38bdf8;">${totalFleetNodes} Nodes</span> (${onlineCount} Online)</span>
                    <span style="color: #475569;">•</span>
                    <span style="font-size: 12px; color: #f8fafc; font-weight: bold; display: inline-flex; align-items: center; gap: 4px;"><svg class="nav-icon" viewBox="0 0 24 24"><path d="M12 2v6"/><path d="M6 8h12"/><path d="M7 8v4a5 5 0 0 0 10 0V8"/><path d="M12 17v5"/></svg> Sockets: <span style="color: #86efac;">${totalSockets}</span></span>
                    <span style="color: #475569;">•</span>
                    <span style="font-size: 12px; color: #f8fafc; font-weight: bold; display: inline-flex; align-items: center; gap: 4px;"><svg class="nav-icon" viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="16" rx="2"/><polyline points="8 10 12 14 8 18"/></svg> Sessions: <span style="color: #fde047;">${totalSessions}</span></span>
                </div>
                <div style="display: flex; gap: 6px; align-items: center;">
                    <button class="small-btn -primary" onclick="openSessionManagerModal()"><svg class="btn-icon" viewBox="0 0 24 24"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg> + New Session</button>
                </div>
            </div>
        `;

        if (currentNodeViewMode === 'top') {
            let html = htmlBanner + '<div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(min(300px, 100%), 1fr)); gap: 12px; width: 100%; box-sizing: border-box;">';
            
            scopedNodes.forEach(node => {
                const cleanIp = (node.ip && node.ip !== 'undefined') ? node.ip : '';
                const allSessions = [];
                (node.sockets || []).forEach(sock => {
                    (sock.sessions || []).forEach(sess => {
                        allSessions.push({ socket: sock.socket_name, session: sess });
                    });
                });

                if (filterVal) {
                    const matchNode = node.hostname.toLowerCase().includes(filterVal) || cleanIp.toLowerCase().includes(filterVal);
                    const matchSess = allSessions.some(s => s.session.name.toLowerCase().includes(filterVal) || s.socket.toLowerCase().includes(filterVal));
                    if (!matchNode && !matchSess) return;
                }

                const allSelected = allSessions.length > 0 && allSessions.every(s => selectedNodeSessions.has(`${node.hostname}:${s.socket}:${s.session.name}`));

                html += `
                    <div style="background: #000000; border: 1.5px solid ${allSelected ? '#38bdf8' : '#334155'}; border-radius: 12px; padding: 14px; display: flex; flex-direction: column; gap: 10px; box-shadow: 0 4px 16px rgba(0,0,0,0.3);">
                        <div style="display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #1e293b; padding-bottom: 10px; flex-wrap: wrap; gap: 8px;">
                            <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap;">
                                <input type="checkbox" ${allSelected ? 'checked' : ''} onchange="toggleSelectAllNode('${node.hostname}', this.checked)" title="Select [ALL] sockets & sessions for ${node.hostname}" style="width: 16px; height: 16px; cursor: pointer; accent-color: #38bdf8;">
                                <span style="color: #38bdf8; font-weight: bold; font-size: 15px; display: inline-flex; align-items: center; gap: 6px;">${node.online ? '<span class="status-dot -active"></span>' : '<span class="status-dot -danger"></span>'} ${node.hostname}</span>
                                ${cleanIp ? `<span style="font-size: 11px; font-family: monospace; background: #1e293b; color: #94a3b8; border: 1px solid #334155; padding: 2px 8px; border-radius: 6px; cursor: pointer; display: inline-flex; align-items: center; gap: 4px;" onclick="navigator.clipboard.writeText('${cleanIp}'); if(typeof showToast==='function') showToast('Copied IP ${cleanIp}');" title="Click to copy IP">${cleanIp} <svg class="chip-icon" viewBox="0 0 24 24" style="width: 11px; height: 11px;"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg></span>` : '<span style="font-size: 10px; color: #64748b;">(No IP)</span>'}
                            </div>
                            <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap;">
                                <button class="small-btn -primary" style="padding: 3px 10px; font-size: 11px; font-weight: 700;" onclick="switchNodeTTY('${node.hostname}', '${cleanIp}');" title="Switch TTY to this node">Connect 📡</button>
                                ${cleanIp ? `<button class="small-btn" style="padding: 3px 10px; font-size: 11px; background: rgba(168, 85, 247, 0.2); color: #c084fc; border: 1px solid rgba(168, 85, 247, 0.4);" onclick="window.open('http://${cleanIp}:8090', '_blank')" title="Launch WebRTC Remote Portal">Portal 🌐</button>` : ''}
                                <span style="font-size: 10px; color: #64748b; font-weight: 600; background: #1e293b; padding: 2px 6px; border-radius: 4px;">${node.is_self ? 'Local Host' : node.os}</span>
                            </div>
                        </div>

                        <div style="display: flex; flex-direction: column; gap: 8px;">
                `;

                if (allSessions.length === 0) {
                    let emptySockHtml = '';
                    (node.sockets || []).forEach(sock => {
                        emptySockHtml += `
                            <div style="display: flex; justify-content: space-between; align-items: center; background: rgba(30, 41, 59, 0.6); border: 1px dashed #475569; border-radius: 8px; padding: 6px 12px; margin-top: 4px;">
                                <span style="font-family: monospace; font-size: 12px; color: #94a3b8; font-weight: 600;">socket: ${sock.socket_name} <span style="opacity: 0.6; font-size: 10px;">(0 sessions)</span></span>
                                <button class="small-btn -primary" style="padding: 2px 8px; font-size: 10px; font-weight: 700;" onclick="currentTmuxSocket='${sock.socket_name}'; openSessionManagerModal();">+ New Session</button>
                            </div>
                        `;
                    });
                    html += emptySockHtml || '<span style="font-size: 11px; color: #64748b; font-style: italic; padding: 4px 0;">No active tmux sessions on node</span>';
                } else {
                    allSessions.forEach(s => {
                        const key = `${node.hostname}:${s.socket}:${s.session.name}`;
                        const isChecked = selectedNodeSessions.has(key);
                        const escapedSess = s.session.name.replace(/'/g, "\\'");
                        const isAttached = s.session.attached || s.session.active_web;
                        const isWebActive = s.session.active_web;
                        
                        html += `
                            <div style="display: flex; justify-content: space-between; align-items: center; background: ${isWebActive ? 'rgba(16, 185, 129, 0.2)' : (isAttached ? 'rgba(2, 132, 199, 0.18)' : '#1e293b')}; border: 1px solid ${isChecked ? '#38bdf8' : (isWebActive ? 'rgba(16, 185, 129, 0.5)' : (isAttached ? 'rgba(56, 189, 248, 0.4)' : '#334155'))}; border-radius: 8px; padding: 8px 12px; transition: all 0.15s ease;">
                                <div style="display: flex; align-items: center; gap: 8px; min-width: 0;">
                                    <input type="checkbox" ${isChecked ? 'checked' : ''} onchange="toggleSelectIndividualSession('${node.hostname}', '${s.socket}', '${escapedSess}', this.checked)" style="cursor: pointer; accent-color: #38bdf8;">
                                    <span style="font-family: monospace; font-size: 13px; color: #f8fafc; font-weight: bold; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;">${s.socket}:${s.session.name}</span>
                                    <span style="font-size: 11px; color: #94a3b8; flex-shrink: 0;">(${s.session.windows_count} win)</span>
                                </div>
                                <div style="display: flex; gap: 6px; align-items: center; flex-shrink: 0;">
                                    ${isWebActive ? '<span style="font-size: 9px; font-weight: 800; background: #10b981; color: #fff; padding: 2px 6px; border-radius: 4px; letter-spacing: 0.5px;">ACTIVE TTY</span>' : (isAttached ? '<span style="font-size: 9px; font-weight: 800; background: #0284c7; color: #fff; padding: 2px 6px; border-radius: 4px; letter-spacing: 0.5px;">ATTACHED</span>' : '')}
                                    <button class="small-btn -primary" style="padding: 3px 10px; font-size: 11px; font-weight: 700;" onclick="switchTmuxSessionName('${escapedSess}', '${s.socket}');">Switch ▶</button>
                                </div>
                            </div>
                        `;
                    });

                    // Also list any additional empty sockets for this node that have 0 sessions
                    (node.sockets || []).forEach(sock => {
                        if (!sock.sessions || sock.sessions.length === 0) {
                            html += `
                                <div style="display: flex; justify-content: space-between; align-items: center; background: rgba(30, 41, 59, 0.4); border: 1px dashed #334155; border-radius: 8px; padding: 6px 12px; margin-top: 2px;">
                                    <span style="font-family: monospace; font-size: 11px; color: #64748b;">socket: ${sock.socket_name} (empty)</span>
                                    <button class="small-btn" style="padding: 2px 8px; font-size: 10px;" onclick="currentTmuxSocket='${sock.socket_name}'; openSessionManagerModal();">+ New Session</button>
                                </div>
                            `;
                        }
                    });
                }

                html += '</div></div>';
            });

            html += '</div>';
            area.innerHTML = html;

        } else {
            let html = `
                <div class="node-table-wrapper" style="width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; border-radius: 8px; border: 1px solid #334155;">
                    <table style="width: 100%; border-collapse: collapse; font-size: 12px; color: #f8fafc; min-width: 540px;">
                        <thead>
                            <tr style="background: #000000; border-bottom: 2px solid #38bdf8; text-align: left; color: #94a3b8; font-size: 11px; text-transform: uppercase;">
                                <th style="padding: 8px 10px; width: 40px; white-space: nowrap;">Select</th>
                                <th style="padding: 8px 10px; white-space: nowrap;">Computer / Node & Sockets</th>
                                <th style="padding: 8px 10px; white-space: nowrap;">Tailscale IP</th>
                                <th style="padding: 8px 10px; white-space: nowrap;">Status</th>
                                <th style="padding: 8px 10px; white-space: nowrap;">Windows</th>
                                <th style="padding: 8px 10px; text-align: right; white-space: nowrap;">Actions</th>
                            </tr>
                        </thead>
                        <tbody>
            `;

            scopedNodes.forEach(node => {
                const cleanIp = (node.ip && node.ip !== 'undefined') ? node.ip : '';
                const allSessions = [];
                (node.sockets || []).forEach(sock => {
                    (sock.sessions || []).forEach(sess => {
                        allSessions.push({ socket: sock.socket_name, session: sess });
                    });
                });

                if (filterVal) {
                    const matchNode = node.hostname.toLowerCase().includes(filterVal) || cleanIp.toLowerCase().includes(filterVal);
                    const matchSess = allSessions.some(s => s.session.name.toLowerCase().includes(filterVal) || s.socket.toLowerCase().includes(filterVal));
                    if (!matchNode && !matchSess) return;
                }

                const allSelected = allSessions.length > 0 && allSessions.every(s => selectedNodeSessions.has(`${node.hostname}:${s.socket}:${s.session.name}`));

                html += `
                    <tr style="background: rgba(30, 41, 59, 0.7); border-top: 1px solid #334155; font-weight: bold;">
                        <td style="padding: 8px 10px; white-space: nowrap;">
                            <input type="checkbox" ${allSelected ? 'checked' : ''} onchange="toggleSelectAllNode('${node.hostname}', this.checked)" title="Select [ALL] sockets/sessions of ${node.hostname}" style="cursor: pointer; accent-color: #38bdf8;">
                        </td>
                        <td style="padding: 8px 10px; color: #38bdf8; white-space: nowrap; font-size: 13px;">
                            <svg class="nav-icon" viewBox="0 0 24 24" style="vertical-align: middle;"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg> <span style="font-weight: 800;">${node.hostname}</span> ${node.is_self ? '<span style="font-size: 10px; color: #86efac; margin-left: 4px;">(Local)</span>' : ''}
                        </td>
                        <td style="padding: 8px 10px; font-family: monospace; color: #cbd5e1; white-space: nowrap;">${cleanIp || '-'}</td>
                        <td style="padding: 8px 10px; white-space: nowrap;">${node.online ? '<span style="color:#86efac; display:inline-flex; align-items:center; gap:4px;"><span class="status-dot -active"></span> Online</span>' : '<span style="color:#fca5a5; display:inline-flex; align-items:center; gap:4px;"><span class="status-dot -danger"></span> Offline</span>'}</td>
                        <td style="padding: 8px 10px; color: #94a3b8; white-space: nowrap;">${allSessions.length} sessions</td>
                        <td style="padding: 8px 10px; text-align: right; white-space: nowrap;">
                            <button class="small-btn -primary" style="padding: 3px 10px; font-size: 11px; font-weight: 700; margin-right: 4px;" onclick="switchNodeTTY('${node.hostname}', '${cleanIp}');" title="Switch TTY to this node">Connect 📡</button>
                            <button class="small-btn" onclick="toggleSelectAllNode('${node.hostname}', !${allSelected})">${allSelected ? 'Deselect All' : 'Select [ALL]'}</button>
                        </td>
                    </tr>
                `;

                if (allSessions.length === 0) {
                    html += `
                        <tr>
                            <td></td>
                            <td colspan="5" style="padding: 6px 10px 6px 30px; color: #64748b; font-style: italic; white-space: nowrap;">No active sockets or sessions</td>
                        </tr>
                    `;
                } else {
                    allSessions.forEach(s => {
                        const key = `${node.hostname}:${s.socket}:${s.session.name}`;
                        const isChecked = selectedNodeSessions.has(key);
                        const escapedSess = s.session.name.replace(/'/g, "\\'");
                        const isAttached = s.session.attached || s.session.active_web;
                        const isWebActive = s.session.active_web;

                        html += `
                            <tr style="background: ${isChecked ? 'rgba(2, 132, 199, 0.15)' : '#000000'}; border-top: 1px solid #1e293b;">
                                <td style="padding: 6px 10px 6px 24px; white-space: nowrap;">
                                    <input type="checkbox" ${isChecked ? 'checked' : ''} onchange="toggleSelectIndividualSession('${node.hostname}', '${s.socket}', '${escapedSess}', this.checked)" style="cursor: pointer; accent-color: #38bdf8;">
                                </td>
                                <td style="padding: 6px 10px; font-family: monospace; color: #f8fafc; white-space: nowrap;">
                                    <span style="color: #64748b; margin-right: 4px;">↳</span> <span style="color: #94a3b8; font-weight: 600;">${s.socket}</span> <span style="color: #38bdf8; margin-left: 4px; font-weight: 700;">[ session: ${s.session.name} ]</span>
                                </td>
                                <td style="padding: 6px 10px; color: #64748b; white-space: nowrap;">-</td>
                                <td style="padding: 6px 10px; white-space: nowrap;">${isWebActive ? '<span style="font-size: 10px; color: #10b981; font-weight: bold; display:inline-flex; align-items:center; gap:3px;"><span class="status-dot -active"></span> Active TTY</span>' : (isAttached ? '<span style="font-size: 10px; color: #38bdf8; font-weight: bold; display:inline-flex; align-items:center; gap:3px;"><span class="status-dot -active"></span> Attached</span>' : '<span style="color: #64748b; display:inline-flex; align-items:center; gap:3px;"><span class="status-dot -idle"></span> Detached</span>')}</td>
                                <td style="padding: 6px 10px; font-family: monospace; white-space: nowrap;">${s.session.windows_count} win</td>
                                <td style="padding: 6px 10px; text-align: right; white-space: nowrap;">
                                    <button class="small-btn -primary" style="padding: 3px 10px; font-size: 11px; font-weight: 700;" onclick="switchTmuxSessionName('${escapedSess}', '${s.socket}');">Switch ▶</button>
                                </td>
                            </tr>
                        `;
                    });
                }
            });

            html += '</tbody></table></div>';
            area.innerHTML = html;
        }
    }

    async function executeMultiAction(actionType) {
        if (selectedNodeSessions.size === 0) return;
        
        let cmdVal = '';
        if (actionType === 'cmd') {
            const input = document.getElementById('multi-cmd-input');
            cmdVal = (input?.value || '').trim();
            if (!cmdVal) {
                alert('Please enter a command to execute across selected sessions.');
                return;
            }
        }

        const targets = Array.from(selectedNodeSessions).map(key => {
            const parts = key.split(':');
            return { node: parts[0], socket: parts[1], session: parts[2] };
        });

        const resultsBox = document.getElementById('multi-action-results-box');
        if (resultsBox) {
            resultsBox.style.display = 'flex';
            resultsBox.innerHTML = '<div style="color: #94a3b8; font-size: 11px; padding: 6px;">Executing command across selected sessions...</div>';
        }

        try {
            const res = await fetch('/api/action/multi', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ targets: targets, action: actionType, cmd: cmdVal })
            });
            const data = await res.json();
            if (data.status === 'ok' && data.results) {
                showSwipeHUDToast(`Action \'${actionType}' completed on ${targets.length} session(s)`);
                if (actionType === 'cmd') {
                    const input = document.getElementById('multi-cmd-input');
                    if (input) input.value = '';
                }
                renderMultiActionResultsCards(data.results);
                loadNodeSocketsData();
            } else {
                alert('Multi-action error: ' + (data.error || 'Unknown error'));
            }
        } catch (e) {
            alert('Failed to connect to multi-action server endpoint.');
        }
    }

    function renderMultiActionResultsCards(results) {
        const container = document.getElementById('multi-action-results-box');
        if (!container) return;
        container.style.display = 'flex';

        container.innerHTML = results.map((r, idx) => {
            const rawOutput = r.output || r.error || 'No output';
            const lines = rawOutput.split('\n');
            const truncatedSnippet = lines.slice(-3).join('\n');
            const hasMoreLines = lines.length > 3;
            const safeOutput = escapeHtml(rawOutput);
            const safeSnippet = escapeHtml(truncatedSnippet);
            const statusBadge = r.success 
                ? '<span style="background:rgba(34,197,94,0.2); color:#86efac; border:1px solid #22c55e; border-radius:4px; padding:1px 6px; font-size:10px; font-weight:bold;"><span class="status-dot -active"></span> SUCCESS</span>'
                : '<span style="background:rgba(239,68,68,0.2); color:#fca5a5; border:1px solid #ef4444; border-radius:4px; padding:1px 6px; font-size:10px; font-weight:bold;"><span class="status-dot -danger"></span> FAILED</span>';

            return `
                <div style="background: #000000; border: 1px solid ${r.success ? '#22c55e' : '#ef4444'}; border-radius: 8px; padding: 8px 10px; margin-top: 4px; width: 100%;">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                        <div style="display: flex; align-items: center; gap: 8px;">
                            <span style="font-family: monospace; font-size: 12px; color: #38bdf8; font-weight: bold;"><svg class="chip-icon" viewBox="0 0 24 24"><path d="M12 2v6"/><path d="M6 8h12"/><path d="M7 8v4a5 5 0 0 0 10 0V8"/><path d="M12 17v5"/></svg> ${r.socket}:${r.session}</span>
                            ${statusBadge}
                        </div>
                        <div style="display: flex; gap: 6px; align-items: center;">
                            <button class="small-btn" onclick="copySessionOutputToClipboard(${idx})" title="Copy output"><svg class="btn-icon" viewBox="0 0 24 24"><rect x="9" y="9" width="13" height="13" rx="2" ry="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg> Copy</button>
                            ${hasMoreLines ? `<button class="small-btn -primary" id="expand-btn-${idx}" onclick="toggleExpandSessionOutput(${idx})"><svg class="btn-icon" viewBox="0 0 24 24"><polyline points="6 9 12 15 18 9"/></svg> Expand</button>` : ''}
                        </div>
                    </div>
                    <div id="output-snippet-${idx}" style="font-family: monospace; font-size: 11px; color: #cbd5e1; white-space: pre-wrap; word-break: break-all; background: #1e293b; padding: 6px; border-radius: 6px; max-height: 80px; overflow-y: auto;">${safeSnippet}</div>
                    <div id="output-full-${idx}" style="display: none; font-family: monospace; font-size: 11px; color: #cbd5e1; white-space: pre-wrap; word-break: break-all; background: #1e293b; padding: 6px; border-radius: 6px; max-height: 250px; overflow-y: auto;">${safeOutput}</div>
                </div>
            `;
        }).join('');
    }

    function toggleExpandSessionOutput(idx) {
        const snippet = document.getElementById(`output-snippet-${idx}`);
        const full = document.getElementById(`output-full-${idx}`);
        const btn = document.getElementById(`expand-btn-${idx}`);
        if (!snippet || !full || !btn) return;

        if (full.style.display === 'none') {
            full.style.display = 'block';
            snippet.style.display = 'none';
            btn.innerHTML = 'Collapse <svg class=\"btn-icon\" viewBox=\"0 0 24 24\"><polyline points=\"18 15 12 9 6 15\"/></svg>';
        } else {
            full.style.display = 'none';
            snippet.style.display = 'block';
            btn.innerHTML = '<svg class=\"btn-icon\" viewBox=\"0 0 24 24\"><polyline points=\"6 9 12 15 18 9\"/></svg> Expand';
        }
    }

    function copySessionOutputToClipboard(idx) {
        const full = document.getElementById(`output-full-${idx}`);
        const snippet = document.getElementById(`output-snippet-${idx}`);
        const textToCopy = full?.textContent || snippet?.textContent || '';
        
        if (textToCopy) {
            navigator.clipboard.writeText(textToCopy).then(() => {
                showSwipeHUDToast('Output copied to clipboard!');
            }).catch(() => {
                alert('Copied output to clipboard');
            });
        }
    }

    function showSwipeHUDToast(message) {
        const hud = document.getElementById('swipe-nav-hud');
        const text = document.getElementById('swipe-nav-hud-text');
        if (!hud || !text) return;

        text.textContent = message;
        hud.style.opacity = '1';
        hud.style.transform = 'translateX(-50%) translateY(0)';

        if (window._swipeHudTimer) clearTimeout(window._swipeHudTimer);
        window._swipeHudTimer = setTimeout(() => {
            hud.style.opacity = '0';
            hud.style.transform = 'translateX(-50%) translateY(-20px)';
        }, 1200);
    }

    function syncNodeViewFromHash() {
        const hash = window.location.hash;
        if (hash.includes('node-view=list')) {
            openNodeViewModal();
            switchNodeViewMode('list');
        } else if (hash.includes('node-view=top') || hash.includes('node-view')) {
            openNodeViewModal();
            switchNodeViewMode('top');
        }
    }
    window.addEventListener('hashchange', syncNodeViewFromHash);

    function openLayoutModal() {
        document.getElementById('layout-modal').style.display = 'flex';
    }

    function openAwesomuxModal() {
        document.getElementById('awesomux-modal').style.display = 'flex';
        loadAwesomuxGrid();
    }

    function loadAwesomuxGrid() {
        fetch('/api/tmux/hierarchy')
            .then(r => r.json())
            .then(data => {
                const grid = document.getElementById('awesomux-grid');
                if (!grid) return;
                grid.innerHTML = '';
                if (data.status === 'ok' && data.windows) {
                    data.windows.forEach(w => {
                        const card = document.createElement('div');
                        card.style.background = w.active ? 'rgba(2, 132, 199, 0.25)' : '#000000';
                        card.style.border = w.active ? '1.5px solid #38bdf8' : '1px solid #334155';
                        card.style.borderRadius = '10px';
                        card.style.padding = '12px';
                        card.style.cursor = 'pointer';

                        card.innerHTML = `
                            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                                <span style="color: #38bdf8; font-weight: bold; font-size: 14px;">${w.session}:${w.index} (${w.name})</span>
                                <span style="font-size: 11px; background: #1e293b; color: #94a3b8; padding: 2px 6px; border-radius: 4px;">${w.panes_count} Pane(s)</span>
                            </div>
                            <div style="font-size: 11px; font-family: monospace; color: #94a3b8;">${w.active ? '<span class="status-dot -active"></span> ACTIVE WINDOW' : '<span class="status-dot -idle"></span> IDLE'}</div>
                        `;

                        card.onclick = () => {
                            selectTmuxWindow(w.session + ':' + w.index);
                            document.getElementById('awesomux-modal').style.display = 'none';
                        };
                        grid.appendChild(card);
                    });
                }
            });
    }

    function openThemeModal() {
        document.getElementById('theme-modal').style.display = 'flex';
    }

    const themeMap = {
        'cyan-slate': { name: 'Cyan Slate', bg: '#000000', text: '#f8fafc', accent: '#38bdf8' },
        'neon-cyber': { name: 'Neon Cyberpunk', bg: '#0d0221', text: '#00f0ff', accent: '#ff007f' },
        'oled-black': { name: 'OLED High-Contrast', bg: '#000000', text: '#00ff66', accent: '#00ff66' },
        'dracula': { name: 'Dracula Purple', bg: '#282a36', text: '#f8f8f2', accent: '#bd93f9' },
        'solarized': { name: 'Solarized Dark', bg: '#002b36', text: '#93a1a1', accent: '#2aa198' },
        'monokai': { name: 'Monokai Pro', bg: '#2d2a2e', text: '#fcfcfa', accent: '#ffd866' }
    };

    function applySystemThemeConfig(themeObj) {
        if (!themeObj) return;
        const root = document.documentElement;
        const bg = themeObj.bg || '#000000';
        const text = themeObj.text || themeObj.fg || '#f8fafc';
        const accent = themeObj.accent || '#38bdf8';
        const name = themeObj.name || themeObj.theme || 'System Theme';

        root.style.setProperty('--theme-bg', bg);
        root.style.setProperty('--theme-text', text);
        root.style.setProperty('--theme-accent', accent);

        let glow = 'rgba(56, 189, 248, 0.45)';
        let border = 'rgba(56, 189, 248, 0.35)';
        if (accent.startsWith('#') && (accent.length === 7 || accent.length === 4)) {
            let hex = accent.slice(1);
            if (hex.length === 3) hex = hex.split('').map(c => c + c).join('');
            const r = parseInt(hex.slice(0, 2), 16);
            const g = parseInt(hex.slice(2, 4), 16);
            const b = parseInt(hex.slice(4, 6), 16);
            glow = `rgba(${r}, ${g}, ${b}, 0.5)`;
            border = `rgba(${r}, ${g}, ${b}, 0.35)`;
        }
        root.style.setProperty('--theme-accent-glow', glow);
        root.style.setProperty('--theme-border', border);
        root.style.setProperty('--theme-surface', bg.startsWith('#000') ? 'rgba(10, 10, 10, 0.88)' : 'rgba(0, 0, 0, 0.88)');
        root.style.setProperty('--theme-bg-gradient', `radial-gradient(circle at center, ${bg}dd, ${bg}ff)`);

        document.body.style.backgroundColor = bg;
        document.body.style.color = text;

        const lockBadge = document.getElementById('idle-theme-name-badge');
        if (lockBadge) {
            const formatted = name.replace(/-/g, ' ').replace(/\b\w/g, l => l.toUpperCase());
            lockBadge.textContent = formatted.includes('Mode') ? formatted : `${formatted} Mode`;
        }

        const inst = getXtermInstance();
        if (inst && typeof inst.setOption === 'function') {
            try {
                inst.setOption('theme', {
                    background: bg,
                    foreground: text,
                    cursor: accent,
                    selectionBackground: glow
                });
            } catch(e) {}
        }
    }

    function applyThemePreset(preset) {
        const t = themeMap[preset];
        if (!t) return;
        t.theme = preset;
        applySystemThemeConfig(t);

        localStorage.setItem('syscontrol_pwa_theme', JSON.stringify({ theme: preset, details: t }));
        fetch('/api/theme', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ theme: preset, details: t })
        }).catch(() => {});

        if (typeof showToast === 'function') showToast(`Lock & System Theme: ${t.name}`);
    }

    function updateTermFontSize(val) {
        const span = document.getElementById('font-size-val');
        if (span) span.textContent = val + 'px';
        localStorage.setItem('syscontrol_pwa_font_size', val);
        const termInst = getXtermInstance();
        if (termInst && typeof termInst.setOption === 'function') {
            try { termInst.setOption('fontSize', parseInt(val, 10)); } catch(e) {}
        }
        if (typeof showToast === 'function') showToast(`Terminal Font Size: ${val}px`);
    }

    function updateTermFontFamily(font) {
        localStorage.setItem('syscontrol_pwa_font_family', font);
        const termInst = getXtermInstance();
        if (termInst && typeof termInst.setOption === 'function') {
            try { termInst.setOption('fontFamily', font); } catch(e) {}
        }
        if (typeof showToast === 'function') showToast('Terminal Font Family updated');
    }

    function autoDetectHostTheme() {
        fetch('/api/theme/detect')
            .then(r => r.json())
            .then(data => {
                if (data.status === 'ok' && data.theme) {
                    const t = data.theme;
                    const hostConfig = {
                        name: `${t.source || 'Host'} Theme`,
                        bg: t.bg || '#000000',
                        text: t.fg || '#f8fafc',
                        accent: t.accent || '#38bdf8'
                    };
                    applySystemThemeConfig(hostConfig);
                    localStorage.setItem('syscontrol_pwa_theme', JSON.stringify({ theme: 'host-detected', details: hostConfig }));
                    if (typeof showToast === 'function') showToast(`Lock Screen Theme synced from Host (${t.source})`);
                }
            }).catch(() => {});
    }

    document.addEventListener('DOMContentLoaded', () => {
        if (typeof startAdaptivePingTelemetry === 'function') {
            startAdaptivePingTelemetry();
        }
        try {
            const saved = localStorage.getItem('syscontrol_pwa_theme');
            if (saved) {
                const parsed = JSON.parse(saved);
                if (parsed.details) {
                    applySystemThemeConfig(parsed.details);
                } else if (parsed.theme && themeMap[parsed.theme]) {
                    applyThemePreset(parsed.theme);
                }
            } else {
                applyThemePreset('cyan-slate');
            }
        } catch(e) {
            applyThemePreset('cyan-slate');
        }
    });

    function openWaypipeModal() {
        const m = document.getElementById('waypipe-modal');
        m.style.display = 'flex';
        fetch('/api/nodes').then(r => r.json()).then(data => {
            if (data.nodes && data.nodes.length > 0) {
                const sel = document.getElementById('waypipe-node-select');
                sel.innerHTML = '';
                data.nodes.forEach(n => {
                    const opt = document.createElement('option');
                    opt.value = n.hostname;
                    opt.textContent = `${n.hostname} (${n.ip})`;
                    sel.appendChild(opt);
                });
            }
        }).catch(() => {});
    }

    function launchWaypipeApp(cmd) {
        if (!cmd) return;
        const host = document.getElementById('waypipe-node-select').value;
        fetch('/api/waypipe/launch', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({host: host, command: cmd})
        }).then(r => r.json()).then(d => {
            alert(`Launched '${cmd}' on node '${host}' via waypipe!`);
            document.getElementById('waypipe-modal').style.display = 'none';
        }).catch(err => alert('Launch error: ' + err));
    }
    function toggleServerIdleModal() {
        const m = document.getElementById('idle-modal');
        m.style.display = m.style.display === 'none' ? 'flex' : 'none';
        if (m.style.display === 'flex') {
            fetch('/api/idle')
                .then(r => r.json())
                .then(d => {
                    const st = document.getElementById('idle-modal-status');
                    const h = d.health || {};
                    let healthText = Object.keys(h).map(k => `<b>${k}</b>: ${h[k]}`).join(' | ');
                    st.innerHTML = (d.active ? '<span class="status-dot -active"></span> <b>Active Idle Mode</b> (' + d.profile + ')' : '<span class="status-dot -idle"></span> <b>Desktop Active</b> (Normal Mode)') + '<br><span style="font-size: 11px; color: #94a3b8;">' + healthText + '</span>';
                });
        }
    }

    function toggleHardwareModal() {
        const m = document.getElementById('hardware-modal');
        m.style.display = m.style.display === 'none' ? 'flex' : 'none';
    }
    
    function setFanMode(mode) {
        if (mode === 'auto') {
            document.getElementById('fan-slider-container').style.display = 'none';
            fetch('/api/hardware/fan', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({level: 'auto'})
            });
        } else {
            document.getElementById('fan-slider-container').style.display = 'block';
            const val = document.getElementById('fan-slider').value;
            updateFanLevel(val);
        }
    }
    
    function updateFanLevel(val) {
        document.getElementById('fan-level-display').innerText = val == 8 ? 'Full Speed' : `Level ${val}`;
        fetch('/api/hardware/fan', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({level: val == 8 ? 'full-speed' : val})
        });
    }
    
    function setCpuGovernor(gov) {
        fetch('/api/hardware/cpu', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({governor: gov})
        }).then(r => r.json()).then(d => {
            if(d.status === "error") alert("Error: " + d.error);
        });
    }

    function bootEssentialServices() {
        fetch('/api/idle/enable', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: 'boot-services'})
        }).then(r => r.json()).then(d => {
            alert('Essential Services Booted!');
            toggleServerIdleModal();
        });
    }

    function lockDesktopSession() {
        fetch('/api/idle/enable', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: 'lock'})
        }).then(r => r.json()).then(d => {
            document.getElementById('idle-modal').style.display = 'none';
        });
    }

    function enableServerIdle(profile) {
        fetch('/api/idle/enable', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({profile: profile})
        }).then(r => r.json()).then(d => {
            alert('Server Idle mode enabled: ' + profile);
            document.getElementById('idle-modal').style.display = 'none';
        });
    }

    function toggleDisplayPower() {
        fetch('/api/idle/enable', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({action: 'dpms', profile: 'toggle'})
        }).then(r => r.json()).then(d => {
            alert('Sent toggle command to display.');
        });
    }

    function wakeServerIdle() {
        fetch('/api/idle/wake', {method: 'POST'})
            .then(r => r.json())
            .then(d => {
                alert('Workstation woke to full desktop mode!');
                document.getElementById('idle-modal').style.display = 'none';
            });
    }

    function softSuspendSystem() {
        fetch('/api/power/soft-suspend', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({lock_screen: true, dpms_off: true, freeze_cgroups: true})
        }).then(r => r.json()).then(d => {
            alert(`Software suspend active (${d.frozen_count || 0} cgroup(s) frozen). Tailnet & web portal remain online.`);
        }).catch(err => alert('Software suspend failed: ' + err));
    }

    function thawSystemRuntimes() {
        fetch('/api/power/thaw', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({unlock: false, wake_tmux: true})
        }).then(r => r.json()).then(d => {
            alert(`Un-thawed ${d.thawed_count || 0} cgroup(s); ${(d.tmux_sockets || []).length} tmux socket(s) active.`);
        }).catch(err => alert('Thaw failed: ' + err));
    }

    function wakeAllFleetModal() {
        fetch('/api/power/wake-all', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({include_self: true})
        }).then(r => r.json()).then(d => {
            alert(`Fleet wake complete: ${d.woken || 0}/${d.total || 0} device(s) woken/thawed.`);
        }).catch(err => alert('Fleet wake failed: ' + err));
    }

    function openAudioPatchbayModal() {
        const m = document.getElementById('audio-modal');
        m.style.display = 'flex';
        loadAudioPresets();
        loadAudioMatrix();
    }

    function loadAudioPresets() {
        fetch('/api/audio-patchbay/profiles')
            .then(r => r.json())
            .then(data => {
                const bar = document.getElementById('audio-presets-bar');
                bar.innerHTML = '';
                const profiles = data.profiles || {};
                const activeId = data.active_profile_id;
                for (const pid in profiles) {
                    const p = profiles[pid];
                    const isActive = pid === activeId;
                    const btn = document.createElement('button');
                    btn.className = 'cmd-chip -tmux';
                    btn.style.background = isActive ? '#0284c7' : '#000000';
                    btn.style.border = isActive ? '1px solid #38bdf8' : '1px solid #475569';
                    btn.innerHTML = (isActive ? '★ ' : '') + (p.name || pid);
                    btn.onclick = () => applyAudioProfile(pid);
                    bar.appendChild(btn);
                }
            });
    }

    function applyAudioProfile(pid) {
        fetch('/api/audio-patchbay/apply_profile', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({profile_id: pid})
        }).then(r => r.json()).then(d => {
            loadAudioPresets();
            loadAudioMatrix();
        });
    }

    function loadAudioMatrix() {
        fetch('/api/audio-patchbay/matrix')
            .then(r => r.json())
            .then(data => {
                const list = document.getElementById('audio-sinks-list');
                list.innerHTML = '';
                (data.sinks || []).forEach(sink => {
                    const card = document.createElement('div');
                    card.style.background = '#000000';
                    card.style.border = sink.is_default ? '1px solid #38bdf8' : '1px solid #334155';
                    card.style.borderRadius = '8px';
                    card.style.padding = '10px';

                    card.innerHTML = `
                        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                            <span style="font-weight: 600; font-size: 13px; color: ${sink.is_default ? '#38bdf8' : '#e2e8f0'}">${sink.is_default ? '★ ' : ''}${sink.name}</span>
                            <span style="font-size: 11px; color: #94a3b8; font-family: monospace;">ID ${sink.id}</span>
                        </div>
                        <div style="display: flex; align-items: center; gap: 10px;">
                            <input type="range" min="0" max="1.5" step="0.05" value="${sink.volume}" style="flex: 1;" onchange="setSinkVolume(${sink.id}, this.value)">
                            <span style="font-size: 12px; font-family: monospace; width: 40px; text-align: right;">${Math.round(sink.volume * 100)}%</span>
                        </div>
                    `;
                    list.appendChild(card);
                });
            });
    }

    function setSinkVolume(id, vol) {
        fetch('/api/audio-patchbay/volume', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({node_id: id, volume: parseFloat(vol)})
        });
    }

    window.batteryHistory = [];
    
    function drawBatteryGraph() {
        const canvas = document.getElementById('battery-history-canvas');
        if (!canvas) return;
        
        // Match actual container size
        const rect = canvas.parentElement.getBoundingClientRect();
        if (canvas.width !== rect.width || canvas.height !== rect.height) {
            canvas.width = rect.width;
            canvas.height = rect.height;
        }
        
        const ctx = canvas.getContext('2d');
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        
        if (window.batteryHistory.length < 2) return;
        
        const maxDraw = Math.max(...window.batteryHistory.map(d => d.draw), 1.0); // At least 1W scale
        const w = canvas.width / 1200; // 60 minutes * 20 (3 sec intervals)
        
        // Draw discharge area
        ctx.beginPath();
        ctx.moveTo(0, canvas.height);
        window.batteryHistory.forEach((d, i) => {
            const x = i * w;
            const y = canvas.height - ((d.draw / maxDraw) * canvas.height * 0.8);
            ctx.lineTo(x, y);
        });
        ctx.lineTo(window.batteryHistory.length * w, canvas.height);
        ctx.fillStyle = 'rgba(248, 113, 113, 0.2)'; // f87171 transparent
        ctx.fill();
        
        // Draw discharge line
        ctx.beginPath();
        window.batteryHistory.forEach((d, i) => {
            const x = i * w;
            const y = canvas.height - ((d.draw / maxDraw) * canvas.height * 0.8);
            if (i === 0) ctx.moveTo(x, y);
            else ctx.lineTo(x, y);
        });
        ctx.strokeStyle = '#f87171';
        ctx.lineWidth = 1.5;
        ctx.stroke();
    }

    function updateSysTelemetry() {
        fetch('/api/sysinfo')
            .then(r => r.json())
            .then(d => {
                const el = document.getElementById('sys-telemetry-chip');
                if (el) {
                    let pwr = d.power_w > 0 ? ` | ${d.power_w} W` : ``;
                    let html = `<svg class="chip-icon" viewBox="0 0 24 24"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg> ${d.cpu_mhz} MHz | CPU: ${d.cpu_pct}% | RAM: ${d.mem_pct}% | <svg class="chip-icon" viewBox="0 0 24 24"><path d="M14 14.76V3.5a2.5 2.5 0 0 0-5 0v11.26a4.5 4.5 0 1 0 5 0z"/></svg> ${d.temp_c}°C | Fan: ${d.fan_rpm} RPM${pwr}`;
                    if (el.innerHTML !== html) el.innerHTML = html;
                }
                
                // Update Battery Health & History UI
                if (document.getElementById('battery-status-badge')) {
                    document.getElementById('battery-status-badge').innerText = d.battery_status;
                    document.getElementById('batt-charge-text').innerText = `${d.battery_pct}%`;
                    document.getElementById('batt-draw-text').innerText = `${d.power_w} W`;
                    document.getElementById('batt-health-text').innerText = `${d.battery_health_pct}%`;
                    document.getElementById('batt-cycles-text').innerText = d.battery_cycle_count;
                    
                    window.batteryHistory.push({ draw: d.power_w, pct: d.battery_pct });
                    if (window.batteryHistory.length > 1200) window.batteryHistory.shift();
                    
                    if (document.getElementById('hardware-modal').style.display !== 'none') {
                        drawBatteryGraph();
                    }
                }
            }).catch(() => {});
    }
    setInterval(() => { if (typeof updateTmuxWindowPillBar === 'function') updateTmuxWindowPillBar(); }, 3000);
    updateSysTelemetry();
    </script>
"""

def is_prefix_sequence(prefix, suffix):
    prefix = prefix.lower()
    suffix = suffix.lower()
    if not prefix:
        return True
    for sub_len in range(min(len(suffix), len(prefix)), 0, -1):
        initial_sub = suffix[:sub_len]
        if prefix.startswith(initial_sub):
            if is_prefix_sequence(prefix[sub_len:], suffix):
                return True
    return False

def dedupe_repetitions(text):
    if not text:
        return ""
    length = len(text)
    if length >= 4 and length % 2 == 0:
        if text[:length // 2].lower() == text[length // 2:].lower():
            return text[length // 2:]
    return text

def clean_progressive_dictation(text):
    if not text:
        return ""
    text = dedupe_repetitions(text.strip())
    for length in range(2, len(text)):
        suffix = text[len(text) - length:]
        prefix = text[:len(text) - length]
        if is_prefix_sequence(prefix, suffix):
            return dedupe_repetitions(suffix)
    return text

def sanitize_dictation_text(text):
    if not text:
        return ""
    text = text.strip()
    text = text.replace("“", '"').replace("”", '"').replace("‘", "'").replace("’", "'")
    text = text.replace("—", "--").replace("–", "-")
    return text

def get_most_recent_conv_dir():
    brain_dir = os.path.expanduser("~/.gemini/antigravity-cli/brain")
    if not os.path.exists(brain_dir):
        return None
    try:
        dirs = [d for d in os.listdir(brain_dir) if os.path.isdir(os.path.join(brain_dir, d))]
        uuid_pattern = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
        uuids = [d for d in dirs if re.match(uuid_pattern, d)]
        if not uuids:
            return None
        uuids.sort(key=lambda d: os.path.getmtime(os.path.join(brain_dir, d)), reverse=True)
        return os.path.join(brain_dir, uuids[0])
    except Exception:
        return None

def is_display_off():
    # 1. Check server_idle_state.json (set by mod+shift+e / server-idle script)
    state_file = "/tmp/server_idle_state.json"
    if os.path.exists(state_file):
        try:
            with open(state_file, "r") as f:
                data = json.load(f)
                if data.get("active", False):
                    return True
        except Exception:
            pass

    # 2. Check niri IPC outputs DPMS status
    try:
        res = subprocess.run(["niri", "msg", "-j", "outputs"], capture_output=True, text=True, timeout=1)
        if res.returncode == 0 and res.stdout.strip():
            outputs = json.loads(res.stdout)
            if outputs and isinstance(outputs, dict):
                active_outputs = 0
                for name, out in outputs.items():
                    if isinstance(out, dict):
                        if out.get("power") == "on" or out.get("logical_position") is not None or out.get("current_mode") is not None:
                            active_outputs += 1
                if active_outputs == 0:
                    return True
    except Exception:
        pass

    return False

def make_kitty_graphics_sequence(img_bytes, passthrough=True):
    try:
        tmp_path = f"/tmp/kitty_gen_{time.time()}.png"
        with open(tmp_path, "wb") as f:
            f.write(img_bytes)
        
        res = subprocess.run(['chafa', '-f', 'kitty', tmp_path], capture_output=True, timeout=2)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass

        if res.returncode == 0 and res.stdout:
            raw_seq = res.stdout
            if passthrough:
                parts = raw_seq.split(b'\x1b\\')
                wrapped = []
                for p in parts:
                    if p:
                        wrapped.append(b'\x1bPtmux;' + p.replace(b'\x1b', b'\x1b\x1b') + b'\x1b\\\x1b\\')
                return b''.join(wrapped)
            return raw_seq
    except Exception:
        pass

    try:
        b64 = base64.b64encode(img_bytes).decode('ascii')
        chunk_size = 4096
        chunks = [b64[i:i+chunk_size] for i in range(0, len(b64), chunk_size)]
        seq_parts = []
        for idx, chunk in enumerate(chunks):
            is_last = (idx == len(chunks) - 1)
            m = 0 if is_last else 1
            hdr = f"a=T,f=100,m={m}" if idx == 0 else f"m={m}"
            if passthrough:
                raw_cmd = f"\x1bPtmux;\x1b\x1b_G{hdr};{chunk}\x1b\\\x1b\\"
            else:
                raw_cmd = f"\x1b_G{hdr};{chunk}\x1b\\"
            seq_parts.append(raw_cmd.encode('ascii'))
        return b''.join(seq_parts)
    except Exception:
        return b""

def get_ttyd_client_info(socket_name=None):
    ttyd_pids = set()
    try:
        res = subprocess.run(['pgrep', '-f', 'ttyd'], capture_output=True, text=True, timeout=1)
        if res.returncode == 0:
            for p in res.stdout.split():
                if p.isdigit():
                    ttyd_pids.add(int(p))
    except Exception:
        pass

    if not ttyd_pids:
        return None, None, None, None, None

    def is_pid_child_of_ttyd(pid):
        curr = pid
        visited = set()
        while curr and curr > 1 and curr not in visited:
            visited.add(curr)
            if curr in ttyd_pids:
                return True
            try:
                with open(f"/proc/{curr}/stat", "r") as f:
                    content = f.read()
                    rpar = content.rfind(')')
                    if rpar != -1:
                        after = content[rpar + 1:].strip().split()
                        curr = int(after[1])
                    else:
                        break
            except Exception:
                break
        return False

    sockets_to_check = []
    if socket_name and socket_name != "default":
        sockets_to_check.append(socket_name)
    sockets_to_check.append("default")

    custom_dir = os.path.expanduser("~/.config/tmux/sockets")
    if os.path.exists(custom_dir):
        for s in os.listdir(custom_dir):
            if s not in sockets_to_check:
                sockets_to_check.append(s)
    tmp_dir = f"/tmp/tmux-{os.getuid()}"
    if os.path.exists(tmp_dir):
        for s in os.listdir(tmp_dir):
            if s not in sockets_to_check:
                sockets_to_check.append(s)

    env = clean_tmux_env()
    for sock in sockets_to_check:
        prefix = ["tmux", "-L", sock] if sock != "default" else ["tmux"]
        try:
            res = subprocess.run(prefix + ['list-clients', '-F', '#{client_name}|#{client_pid}|#{session_name}|#{window_index}.#{pane_index}|#{client_tty}'], capture_output=True, text=True, timeout=2, env=env)
            if res.returncode == 0 and res.stdout.strip():
                lines = res.stdout.strip().splitlines()
                for line in lines:
                    parts = line.split('|')
                    if len(parts) >= 5:
                        c_name, c_pid_str, sess, win_pane, c_tty = parts[0], parts[1], parts[2], parts[3], parts[4]
                        if c_pid_str.isdigit() and is_pid_child_of_ttyd(int(c_pid_str)):
                            return c_name, f"{sess}:{win_pane}", sess, c_tty, sock
        except Exception:
            pass

    return None, None, None, None, None

def get_active_tmux_target(socket_name=None):
    sock = None if (not socket_name or socket_name == "default") else socket_name
    prefix = tmux_prefix_for(socket_name)
    env = clean_tmux_env()

    res_tuple = get_ttyd_client_info(socket_name=socket_name)
    target = res_tuple[1]
    if target:
        try:
            res_chk = subprocess.run(prefix + ["display-message", "-p", "-t", target, "#{session_name}:#{window_index}.#{pane_index}"], capture_output=True, text=True, timeout=1, env=env)
            if res_chk.returncode == 0 and res_chk.stdout.strip():
                return res_chk.stdout.strip()
        except Exception:
            pass



    # 2. Try display-message on server
    try:
        res = subprocess.run(prefix + ["display-message", "-p", "#{session_name}:#{window_index}.#{pane_index}"], capture_output=True, text=True, timeout=1, env=env)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass

    # 2. Query list-panes -a to find active pane in tmux server
    try:
        res = subprocess.run(prefix + ["list-panes", "-a", "-F", "#{session_name}:#{window_index}.#{pane_index} #{pane_active}"], capture_output=True, text=True, timeout=1, env=env)
        if res.returncode == 0 and res.stdout.strip():
            for line in res.stdout.strip().split('\n'):
                parts = line.strip().split()
                if len(parts) == 2 and parts[1] == '1':
                    return parts[0]
            first_line = res.stdout.strip().split('\n')[0]
            return first_line.split()[0]
    except Exception:
        pass

    # 3. Query list-sessions to get first active session name
    try:
        res = subprocess.run(prefix + ["list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, timeout=1, env=env)
        if res.returncode == 0 and res.stdout.strip():
            first_sess = res.stdout.strip().split('\n')[0]
            return f"{first_sess}:1.1"
    except Exception:
        pass

    return "main:1.1"

def send_tmux_cmd(args, socket_name=None):
    try:
        sock = None if (not socket_name or socket_name == "default") else socket_name
        env = clean_tmux_env()
        prefix = tmux_prefix_for(socket_name)
        try:
            subprocess.run(prefix + ["set-option", "-g", "exit-empty", "off"], capture_output=True, env=env)
            subprocess.run(prefix + ["set-option", "-g", "destroy-unattached", "off"], capture_output=True, env=env)
        except Exception:
            pass

        if args and args[0] == "copy-mode":
            try:
                subprocess.run(prefix + ["unbind-key", "-T", "copy-mode", "g"], capture_output=True, env=env)
                subprocess.run(prefix + ["unbind-key", "-T", "copy-mode", "G"], capture_output=True, env=env)
                subprocess.run(prefix + ["unbind-key", "-T", "copy-mode", "C-g"], capture_output=True, env=env)
                subprocess.run(prefix + ["unbind-key", "-T", "copy-mode-vi", "g"], capture_output=True, env=env)
                subprocess.run(prefix + ["unbind-key", "-T", "copy-mode-vi", "G"], capture_output=True, env=env)
                subprocess.run(prefix + ["unbind-key", "-T", "copy-mode-vi", "C-g"], capture_output=True, env=env)
                subprocess.run(prefix + ["set-option", "-g", "window-size", "latest"], capture_output=True, env=env)
                subprocess.run(prefix + ["set-option", "-g", "aggressive-resize", "on"], capture_output=True, env=env)
            except Exception:
                pass

        clean_args = []
        target = get_active_tmux_target(socket_name=sock)
        session_target = target.split(":")[0] if (target and ":" in target) else target

        cmd_name = args[0] if args else ""

        i = 0
        while i < len(args):
            if args[i] == "-t" and i + 1 < len(args):
                target_val = args[i+1]
                if not target_val or target_val == "None":
                    i += 2
                    continue
                if target_val == "main":
                    if cmd_name in ("new-window", "next-window", "previous-window", "rename-window"):
                        use_target = session_target or "0"
                    else:
                        use_target = target or session_target or "0"
                    if use_target and use_target != "None":
                        clean_args.extend(["-t", use_target])
                    i += 2
                else:
                    clean_args.extend(["-t", target_val])
                    i += 2
            else:
                clean_args.append(args[i])
                i += 1

        has_t_flag = "-t" in clean_args
        if not has_t_flag and target and target != "None" and cmd_name not in ("list-clients", "list-sessions", "list-windows", "list-panes", "server-info"):
            use_t = session_target if cmd_name in ("new-window", "switch-client") else target
            if use_t and use_t != "None":
                clean_args = [clean_args[0], "-t", use_t] + clean_args[1:]

        cmd = tmux_prefix_for(socket_name)
        cmd.extend(clean_args)
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5, env=env)
        if res.returncode == 0:
            return True, res.stdout.strip()

        if "-t" in clean_args:
            fb_args = [clean_args[0]]
            skip = False
            for a in clean_args[1:]:
                if skip:
                    skip = False
                    continue
                if a == "-t":
                    skip = True
                    continue
                fb_args.append(a)
            fb_cmd = tmux_prefix_for(socket_name)
            fb_cmd.extend(fb_args)
            res_fb = subprocess.run(fb_cmd, capture_output=True, text=True, timeout=5, env=env)
            if res_fb.returncode == 0:
                return True, res_fb.stdout.strip()
            return False, (res_fb.stderr.strip() or res_fb.stdout.strip() or "tmux command failed")

        return False, (res.stderr.strip() or res.stdout.strip() or "tmux command failed")
    except Exception as e:
        return False, str(e)

def smart_tmux_scroll(action, socket_name=None, target_override=None):
    if not socket_name or socket_name in ("undefined", "null", "none"):
        socket_name = "default"
    
    sock = normalize_sock_name(socket_name)
    sock_path = os.path.join(AGENT_SOCKET_DIR, sock) if sock else f"/tmp/tmux-{os.getuid()}/default"
    if not os.path.exists(sock_path) and sock != "default":
        sock = "default"

    prefix = ["tmux", "-L", sock] if sock else ["tmux"]
    env = clean_tmux_env()

    c_name, ttyd_target, sess, c_tty, _ = get_ttyd_client_info(socket_name=sock)
    target_pane = target_override or ttyd_target or get_active_tmux_target(socket_name=sock) or "main:1.1"

    t_args = ["-t", target_pane]
    in_mode = "0"
    scroll_pos = "0"
    try:
        res = subprocess.run(prefix + ["display-message"] + t_args + ["-p", "#{pane_in_mode}|#{scroll_position}"], capture_output=True, text=True, timeout=1, env=env)
        if res.returncode == 0 and res.stdout.strip():
            parts = res.stdout.strip().split("|")
            if len(parts) >= 2:
                in_mode = parts[0]
                scroll_pos = parts[1] if parts[1] else "0"
    except Exception:
        pass

    action_clean = str(action).lower().replace("_", "-")
    is_up = action_clean in ("tmux-scroll-up", "scroll-up", "scrollup", "scroll-line-up", "scroll-page-up")

    if in_mode == "1":
        if is_up:
            send_tmux_cmd(["send-keys"] + t_args + ["-X", "page-up"], socket_name=sock)
        else:
            try:
                sp = int(scroll_pos) if (scroll_pos and scroll_pos.isdigit()) else 0
            except Exception:
                sp = 0
            if sp <= 2:
                send_tmux_cmd(["send-keys"] + t_args + ["-X", "cancel"], socket_name=sock)
            else:
                send_tmux_cmd(["send-keys"] + t_args + ["-X", "page-down"], socket_name=sock)
    else:
        if is_up:
            subprocess.run(prefix + ["copy-mode", "-u"] + t_args, capture_output=True, env=env)
            send_tmux_cmd(["send-keys"] + t_args + ["-X", "page-up"], socket_name=sock)
        else:
            send_tmux_cmd(["copy-mode"] + t_args, socket_name=sock)
            send_tmux_cmd(["send-keys"] + t_args + ["-X", "cursor-down"], socket_name=sock)

    send_tmux_cmd(["refresh-client"], socket_name=sock)
    return True, f"Smart scroll '{action}' executed on {target_pane}"


def proxy_raw_tcp(client_socket, raw_head=b""):
    target_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        target_sock.connect((TTYD_HOST, TTYD_PORT))
        if raw_head:
            target_sock.sendall(raw_head)

        sockets = [client_socket, target_sock]
        while True:
            readable, _, errored = select.select(sockets, [], sockets, 15.0)
            if errored:
                break
            for s in readable:
                other = target_sock if s is client_socket else client_socket
                data = s.recv(16384)
                if not data:
                    return
                other.sendall(data)
    except Exception:
        pass
    finally:
        target_sock.close()
        client_socket.close()


def proxy_tailnet_websocket(handler):
    """Tunnel a WebSocket upgrade under /tailnet/<node>/<service>/<rest> to the upstream service."""
    import ssl

    req_tenant, _ = _resolve_request_tenant(handler)
    if not req_tenant:
        handler.send_response(401)
        handler.send_header("Content-Type", "text/plain; charset=utf-8")
        handler.end_headers()
        handler.wfile.write(b"Unauthorized: tenant token required")
        handler.close_connection = True
        return

    raw_path = handler.path
    path_only, _, query_str = raw_path.partition("?")
    parts = [p for p in path_only.split("/") if p]
    if len(parts) < 2 or parts[0] != "tailnet":
        handler.send_response(400)
        handler.end_headers()
        handler.close_connection = True
        return

    hub_mod = _load_hub_module()
    if len(parts) == 2:
        node_name = None
        service_name = urllib.parse.unquote(parts[1])
        rest_path = ""
    else:
        first = urllib.parse.unquote(parts[1])
        peer_names = {
            (p.get("name") or "").lower()
            for p in hub_mod.list_tailscale_peers()
            if p.get("name")
        }
        is_local_svc = (
            first.lower() not in peer_names
            and (
                first.lower() in hub_mod.DEFAULT_PRESETS
                or hub_mod.RouteRegistry().get(first) is not None
                or first.isdigit()
            )
        )
        if is_local_svc:
            node_name = None
            service_name = first
            rest_path = "/".join(parts[2:])
        else:
            node_name = first
            service_name = urllib.parse.unquote(parts[2])
            rest_path = "/".join(parts[3:])

    target_node, base_url, _ = hub_mod.resolve_service_target(service_name, node=node_name)
    if not hub_mod.is_tenant_allowed(req_tenant, node=target_node, service=service_name):
        handler.send_response(403)
        handler.send_header("Content-Type", "text/plain; charset=utf-8")
        handler.end_headers()
        handler.wfile.write(b"Forbidden for tenant on target service")
        handler.close_connection = True
        return

    parsed = urllib.parse.urlparse(base_url)
    upstream_host = parsed.hostname or "127.0.0.1"
    is_tls = parsed.scheme == "https"
    upstream_port = parsed.port or (443 if is_tls else 80)
    base_prefix = parsed.path.rstrip("/")
    upstream_path = f"{base_prefix}/{rest_path}" if rest_path else (base_prefix or "/")
    if query_str:
        upstream_path = f"{upstream_path}?{query_str}"

    req_line = f"{handler.command} {upstream_path} HTTP/1.1\r\n"
    header_data = req_line.encode("latin-1")
    for k, v in handler.headers.items():
        if k.lower() == "host":
            header_data += f"Host: {upstream_host}:{upstream_port}\r\n".encode("latin-1")
        else:
            header_data += f"{k}: {v}\r\n".encode("latin-1")
    header_data += b"\r\n"

    raw_sock = None
    target_sock = None
    try:
        raw_sock = socket.create_connection((upstream_host, upstream_port), timeout=10)
        if is_tls:
            ctx = ssl._create_unverified_context()
            target_sock = ctx.wrap_socket(raw_sock, server_hostname=upstream_host)
        else:
            target_sock = raw_sock
        target_sock.settimeout(None)
        target_sock.sendall(header_data)

        sockets = [handler.connection, target_sock]
        while True:
            readable, _, errored = select.select(sockets, [], sockets, 30.0)
            if errored:
                break
            for s in readable:
                other = target_sock if s is handler.connection else handler.connection
                data = s.recv(16384)
                if not data:
                    return
                other.sendall(data)
    except Exception:
        pass
    finally:
        try:
            if target_sock is not None:
                target_sock.close()
            elif raw_sock is not None:
                raw_sock.close()
        except Exception:
            pass
        try:
            handler.connection.close()
        except Exception:
            pass
        handler.close_connection = True

def generate_onboarding_html(client_ip, user_agent, host_header=None):
    if host_header:
        host_clean = host_header.split('/')[0]
        url = f"http://{host_clean}" if not (host_clean.startswith("http://") or host_clean.startswith("https://")) else host_clean
    else:
        url = f"http://{get_primary_host_ip()}:7681"
    try:
        res = subprocess.run(["qrencode", "-t", "SVG", url], capture_output=True, text=True, timeout=3)
        qr_svg = res.stdout
    except Exception:
        qr_svg = "<p style='color:red;'>qrencode unavailable</p>"

    ip_type = "Tailscale Mesh Peer" if client_ip.startswith("100.") else "Local LAN Network"
    
    if "iPhone" in user_agent:
        default_name = "iPhone (Tailscale)"
    elif "iPad" in user_agent:
        default_name = "iPad (Tailscale)"
    elif "Android" in user_agent:
        default_name = "Android Smartphone"
    elif "Macintosh" in user_agent:
        default_name = "MacBook (Tailscale)"
    else:
        default_name = "Tailscale Device"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
    <title>SysControl - Smartphone PWA Registration</title>
    <style>
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            background-color: #000000;
            color: #f8fafc;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            display: flex;
            justify-content: center;
            align-items: center;
            min-height: 100vh;
            padding: 20px;
        }}
        .card {{
            background: #1e293b;
            border: 1.5px solid #38bdf8;
            border-radius: 20px;
            padding: 24px;
            max-width: 440px;
            width: 100%;
            text-align: center;
            box-shadow: 0 20px 40px rgba(0,0,0,0.6);
        }}
        .qr-container {{
            background: #ffffff;
            padding: 16px;
            border-radius: 16px;
            display: inline-block;
            margin: 20px 0;
            box-shadow: 0 4px 16px rgba(56, 189, 248, 0.35);
        }}
        .qr-container svg {{
            width: 200px;
            height: 200px;
            display: block;
        }}
        .info-pill {{
            background: #000000;
            color: #38bdf8;
            border: 1px solid #334155;
            padding: 8px 14px;
            border-radius: 12px;
            font-size: 13px;
            font-weight: 600;
            margin: 8px 0 16px 0;
            display: inline-block;
        }}
        .input-field {{
            width: 100%;
            background: #000000;
            color: #f8fafc;
            border: 1.5px solid #38bdf8;
            border-radius: 12px;
            padding: 14px;
            font-size: 16px;
            margin: 12px 0 16px 0;
            outline: none;
            text-align: center;
        }}
        .btn-register {{
            width: 100%;
            background: linear-gradient(135deg, #0284c7, #0369a1);
            color: #ffffff;
            border: none;
            border-radius: 12px;
            padding: 16px;
            font-size: 16px;
            font-weight: 700;
            cursor: pointer;
            box-shadow: 0 4px 15px rgba(2, 132, 199, 0.4);
        }}
        .btn-register:active {{
            transform: scale(0.98);
        }}
    </style>
</head>
<body>
    <div class="card">
        <h2 style="color:#38bdf8; display:flex; align-items:center; justify-content:center; gap:8px;"><svg viewBox="0 0 24 24" style="width:22px; height:22px; fill:none; stroke:#38bdf8; stroke-width:2; stroke-linecap:round; stroke-linejoin:round;"><rect x="5" y="2" width="14" height="20" rx="2" ry="2"/><line x1="12" y1="18" x2="12.01" y2="18"/></svg> Smartphone PWA Setup</h2>
        <p style="color: #94a3b8; font-size: 14px; margin-top: 6px;">Scan QR Code or register this device for instant PWA terminal access</p>
        
        <div class="qr-container">
            {qr_svg}
        </div>

        <div>
            <span class="info-pill">IP: {client_ip} ({ip_type})</span>
        </div>
        
        <form id="reg-form" onsubmit="registerDevice(event)">
            <input type="text" id="dev-name" class="input-field" value="{default_name}" placeholder="Smartphone Device Name">
            <button type="submit" class="btn-register" style="display:inline-flex; align-items:center; justify-content:center; gap:6px;"><svg viewBox="0 0 24 24" style="width:16px; height:16px; fill:none; stroke:currentColor; stroke-width:2; stroke-linecap:round; stroke-linejoin:round;"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg> Register Device & Launch PWA</button>
        </form>
    </div>

    <script>
        async function registerDevice(e) {{
            e.preventDefault();
            const name = document.getElementById('dev-name').value;
            const res = await fetch('/api/register-device', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ device_name: name }})
            }});
            const data = await res.json();
            if (data.status === 'ok') {{
                window.location.href = '/';
            }}
</body>
</html>"""

def _load_lock_portal():
    if PWA_DIR not in sys.path:
        sys.path.insert(0, PWA_DIR)
    import lock_portal
    return lock_portal


def _load_power_state():
    cli_src = os.path.abspath(os.path.join(PWA_DIR, "..", "..", "cli", "src"))
    if cli_src not in sys.path:
        sys.path.insert(0, cli_src)
    from lock import power_state
    return power_state


def _load_state_monitor():
    cli_src = os.path.abspath(os.path.join(PWA_DIR, "..", "..", "cli", "src"))
    if cli_src not in sys.path:
        sys.path.insert(0, cli_src)
    from lock import state_monitor
    return state_monitor


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

class PWARequestHandler(http.server.BaseHTTPRequestHandler):
    def handle_one_request(self):
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return
            
            if hasattr(self.server, 'allowed_ips') and self.server.allowed_ips:
                client_ip = self.client_address[0]
                allowed = False
                for pattern in self.server.allowed_ips:
                    if fnmatch.fnmatch(client_ip, pattern):
                        allowed = True
                        break
                if not allowed:
                    self.send_response(403)
                    self.end_headers()
                    self.wfile.write(b"403 Forbidden - IP not whitelisted")
                    self.close_connection = True
                    return

            if hasattr(self.server, 'auth_password') and self.server.auth_password:
                auth_header = self.headers.get('Authorization')
                if not auth_header or not auth_header.startswith('Basic '):
                    self.send_response(401)
                    self.send_header('WWW-Authenticate', 'Basic realm="SysControl PWA"')
                    self.end_headers()
                    self.wfile.write(b"Authentication required")
                    self.close_connection = True
                    return
                try:
                    encoded = auth_header.split(' ')[1]
                    decoded = base64.b64decode(encoded).decode('utf-8')
                    if ':' in decoded:
                        user, pwd = decoded.split(':', 1)
                        if pwd != self.server.auth_password:
                            raise ValueError()
                    else:
                        raise ValueError()
                except Exception:
                    self.send_response(401)
                    self.send_header('WWW-Authenticate', 'Basic realm="SysControl PWA"')
                    self.end_headers()
                    self.wfile.write(b"Authentication failed")
                    self.close_connection = True
                    return

            upgrade_hdr = self.headers.get('Upgrade', '').lower()
            if upgrade_hdr == 'websocket' and self.path.startswith('/tailnet/'):
                proxy_tailnet_websocket(self)
                return
            if upgrade_hdr == 'websocket' or self.path.startswith('/ws') or ('/ws' in self.path and not self.path.startswith('/tailnet/')):
                ws_tenant, _ = _resolve_request_tenant(self)
                if not ws_tenant or ws_tenant.get("id") != "owner":
                    code = 403 if ws_tenant else 401
                    self.send_response(code)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"Owner token required for TTY WebSocket")
                    self.close_connection = True
                    return
                req_line_str = self.raw_requestline.decode('latin-1')
                parts = req_line_str.split(' ')
                if len(parts) >= 3:
                    path_and_query = parts[1]
                    query = ('?' + path_and_query.split('?', 1)[1]) if '?' in path_and_query else ''
                    new_req_line = f"{parts[0]} /ws{query} {parts[2]}"
                    header_data = new_req_line.encode('latin-1')
                    for k, v in self.headers.items():
                        header_data += f"{k}: {v}\r\n".encode('latin-1')
                    header_data += b"\r\n"
                else:
                    header_data = self.raw_requestline
                    for k, v in self.headers.items():
                        header_data += f"{k}: {v}\r\n".encode('latin-1')
                    header_data += b"\r\n"
                
                proxy_raw_tcp(self.connection, raw_head=header_data)
                self.close_connection = True
                return

            mname = 'do_' + self.command
            if not hasattr(self, mname):
                self.send_error(510, f"Unsupported method ({self.command!r})")
                return
            method = getattr(self, mname)
            method()
            self.wfile.flush()
        except (TimeoutError, socket.timeout):
            self.log_error("Request timed out: %r", self.raw_requestline)
            self.close_connection = True

    def _send_portal_response(self, status, ctype, body, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/lock-qr", "/lock-qr/") or parsed.path.startswith("/api/lock-qr/"):
            query_params = urllib.parse.parse_qs(parsed.query)
            client_ip = _get_client_ip(self)
            portal = _load_lock_portal()
            try:
                res = portal.handle_get(parsed.path, query_params, headers=dict(self.headers), client_ip=client_ip)
            except TypeError:
                res = portal.handle_get(parsed.path, query_params, headers=dict(self.headers))
            if res is not None:
                extra_headers = []
                if parsed.path in ("/lock-qr", "/lock-qr/") and res[0] == 200:
                    has_hub_cookie = any(
                        p.strip().startswith("pixos_hub_token=") and p.strip().split("=", 1)[1].strip()
                        for p in (self.headers.get("Cookie", "") or "").split(";")
                    )
                    if not has_hub_cookie:
                        nonce = (query_params.get("t") or query_params.get("nonce") or [""])[0].strip()
                        qr_valid = False
                        if nonce:
                            try:
                                if PIXOS_CLI_SRC not in sys.path:
                                    sys.path.insert(0, PIXOS_CLI_SRC)
                                from lock import mobile_auth
                                qr_valid = bool(mobile_auth.validate_qr_challenge(nonce))
                            except Exception:
                                qr_valid = False
                        if qr_valid or _is_trusted_tailnet_client(client_ip)[0]:
                            cookie_hdr = _owner_hub_cookie_header()
                            if cookie_hdr:
                                extra_headers.append(("Set-Cookie", cookie_hdr))
                self._send_portal_response(*res, extra_headers=extra_headers)
                return

        if parsed.path == "/lock-qr/open":
            query_params = urllib.parse.parse_qs(parsed.query)
            nonce = (query_params.get("t") or query_params.get("nonce") or [""])[0].strip()
            raw_next = (query_params.get("next") or ["/hub/"])[0] or "/hub/"
            next_path = (
                raw_next
                if (raw_next.startswith("/") and not raw_next.startswith("//") and "\r" not in raw_next and "\n" not in raw_next)
                else "/hub/"
            )
            client_ip = _get_client_ip(self)
            authorized = client_ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")
            if not authorized and nonce:
                if PIXOS_CLI_SRC not in sys.path:
                    sys.path.insert(0, PIXOS_CLI_SRC)
                from lock import mobile_auth
                authorized = bool(mobile_auth.validate_qr_challenge(nonce))
            if not authorized:
                tok, _ = _extract_hub_token(self)
                if tok and _load_hub_module().resolve_tenant_by_token(tok):
                    authorized = True
            if not authorized and _is_trusted_tailnet_client(client_ip)[0]:
                authorized = True
            if not authorized:
                self.send_response(302)
                self.send_header("Location", "/lock-qr?reason=expired")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            cookie_hdr = _owner_hub_cookie_header()
            self.send_response(302)
            self.send_header("Location", next_path)
            self.send_header("Cache-Control", "no-store")
            if cookie_hdr:
                self.send_header("Set-Cookie", cookie_hdr)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if parsed.path == "/api/power/state":
            ps = _load_power_state()
            payload = json.dumps({"ok": True, "power": ps.get_power_state()}).encode("utf-8")
            self._send_portal_response(200, "application/json; charset=utf-8", payload)
            return

        if parsed.path == "/api/power/fleet":
            ps = _load_power_state()
            payload = json.dumps({
                "ok": True,
                "power": ps.get_power_state(),
                "nodes": ps.list_fleet_power_nodes(),
            }).encode("utf-8")
            self._send_portal_response(200, "application/json; charset=utf-8", payload)
            return

        if parsed.path == "/api/state/overview":
            sm = _load_state_monitor()
            payload = json.dumps({"ok": True, **sm.collect_state_overview()}).encode("utf-8")
            self._send_portal_response(200, "application/json; charset=utf-8", payload)
            return

        req_path = self.path.split('?')[0]
        
        if req_path in ("/legacy", "/legacy/"):
            legacy_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
            try:
                with open(legacy_file, "rb") as f:
                    html_bytes = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
            except OSError as e:
                err = f"Legacy index.html not found: {e}".encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
            return

        if req_path in ("/hub", "/hub/"):
            req_tenant, from_query = _resolve_request_tenant(self)
            if not req_tenant:
                html_bytes = render_hub_auth_gate_html().encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
                return
            html_bytes = render_hub_portal_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if from_query and req_tenant.get("token"):
                tok_q = urllib.parse.quote(req_tenant["token"], safe="")
                self.send_header("Set-Cookie", f"pixos_hub_token={tok_q}; Max-Age=2592000; Path=/; HttpOnly; SameSite=Lax")
            elif getattr(self, "_should_set_owner_cookie", False):
                cookie_hdr = _owner_hub_cookie_header()
                if cookie_hdr:
                    self.send_header("Set-Cookie", cookie_hdr)
            self.send_header("Content-Length", str(len(html_bytes)))
            self.end_headers()
            self.wfile.write(html_bytes)
            return

        if req_path == "/api/hub/overview":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "error": "Unauthorized"}, code=401)
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            refresh = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
            req_tid = params.get("tenant", [None])[0]
            eff_tid = req_tid if req_tenant.get("id") == "owner" else req_tenant.get("id")
            return _send_hub_json(self, handle_api_hub_overview(refresh=refresh, tenant=eff_tid))

        if req_path == "/api/hub/state":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "error": "Unauthorized"}, code=401)
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            refresh = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
            sm = _load_state_monitor()
            return _send_hub_json(self, sm.collect_fleet_state_overview(refresh=refresh))

        if req_path == "/api/hub/tenants":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "error": "Unauthorized"}, code=401)
            hub_mod = _load_hub_module()
            if req_tenant.get("id") != "owner":
                pub = {k: v for k, v in req_tenant.items() if k != "token"}
                return _send_hub_json(self, {"status": "ok", "tenants": [pub]})
            pubs = [{k: v for k, v in t.items() if k != "token"} for t in hub_mod.load_tenants().values()]
            return _send_hub_json(self, {"status": "ok", "tenants": pubs})

        if req_path == "/api/hub/pair":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant or req_tenant.get("id") != "owner":
                return _send_hub_json(self, {"status": "error", "error": "Owner session required"}, code=403 if req_tenant else 401)
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            tid = (params.get("tenant", ["owner"])[0] or "owner").strip().lower()
            hub_mod = _load_hub_module()
            t = hub_mod.load_tenants().get(tid)
            if not t:
                return _send_hub_json(self, {"status": "error", "error": f"Unknown tenant '{tid}'"}, code=404)
            st = hub_mod.collect_hub_state(refresh_fleet=False, tenant=tid)
            pair_url = f"{st['hub_url']}?tenant={urllib.parse.quote(tid)}&token={urllib.parse.quote(t.get('token', ''))}"
            return _send_hub_json(self, {"status": "ok", "tenant": tid, "pair_url": pair_url})

        if req_path == "/api/hub/runtime":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "error": "Unauthorized"}, code=401)
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            node_name = params.get("node", [None])[0]
            if node_name and not _load_hub_module().is_tenant_allowed(req_tenant, node=node_name):
                return _send_hub_json(self, {"status": "error", "error": "Forbidden"}, code=403)
            return _send_hub_json(self, handle_api_hub_runtime(node_name=node_name, action="status"))

        if req_path == "/api/hub/device-qr":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "error": "Unauthorized"}, code=401)
            query = self.path.split("?", 1)[1] if "?" in self.path else ""
            params = urllib.parse.parse_qs(query)
            device = (params.get("device", [None])[0] or socket.gethostname()).strip()
            portal = (params.get("portal", ["hub"])[0] or "hub").strip().lower()
            mode = (params.get("mode", ["fleet"])[0] or "fleet").strip().lower()
            if portal not in ("hub", "pwa", "node", "lock-qr", "waypipe"):
                return _send_hub_json(self, {"status": "error", "ok": False, "error": f"Invalid portal: {portal}"}, code=400)
            if PIXOS_CLI_SRC not in sys.path:
                sys.path.insert(0, PIXOS_CLI_SRC)
            from lock import mobile_auth, qr_surface
            nodes = _load_power_state().list_fleet_power_nodes()
            token = None
            if portal == "lock-qr":
                ch = mobile_auth.issue_qr_challenge(mode=mode)
                token = ch.get("nonce")
            info = qr_surface.resolve_device_qr_urls(
                device,
                nodes=nodes,
                portal=portal,
                mode=mode,
                token=token,
            )
            svg = ""
            svg_error = None
            try:
                svg = qr_surface.generate_qr_svg(info["preferred_url"])
            except Exception as exc:
                svg_error = str(exc)
            payload = {"status": "ok", "ok": True, **info, "svg": svg}
            if svg_error:
                payload["svg_error"] = svg_error
            return _send_hub_json(self, payload)

        if req_path == "/api/hub/waypipe":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "error": "Unauthorized"}, code=401)
            return _send_hub_json(self, _load_lock_portal().get_waypipe_status())

        if req_path == "/tailnet" or req_path.startswith("/tailnet/"):
            handle_tailnet_proxy(self, method="GET")
            return

        if req_path.startswith(("/node/", "/win/", "/session/", "/pane/", "/socket/")):
            pass # Serve main PWA HTML below

        if req_path == "/api/tmux/hierarchy":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            sock_name = params.get("socket", [None])[0]
            node_name = params.get("node", [None])[0]
            force_refresh = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
            res_data = handle_api_tmux_hierarchy(socket_name=sock_name, node_name=node_name, force_refresh=force_refresh)
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/tmux/sessions":
            try:
                query = self.path.split('?')[1] if '?' in self.path else ""
                params = urllib.parse.parse_qs(query)
                sock_name = params.get("socket", [None])[0]
                sock = normalize_sock_name(sock_name)
                prefix = tmux_prefix_for(sock_name)

                res_tuple = get_ttyd_client_info(socket_name=sock_name)
                web_client_sess = res_tuple[2]
                web_client_sock = res_tuple[4]

                res = subprocess.run(prefix + ["list-sessions", "-F", "#{session_name}|#{session_windows}|#{session_attached}|#{session_created}"], capture_output=True, text=True, timeout=2, env=clean_tmux_env())
                sessions = []
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.strip().splitlines():
                        parts = line.strip().split("|")
                        if len(parts) >= 3:
                            att_count = int(parts[2]) if parts[2].isdigit() else (1 if parts[2] == "1" else 0)
                            is_web_active = (web_client_sess == parts[0]) and (normalize_sock_name(web_client_sock) == normalize_sock_name(sock_name))
                            is_attached = (att_count > 0) or is_web_active
                            sessions.append({
                                "name": parts[0],
                                "windows_count": int(parts[1]) if parts[1].isdigit() else 1,
                                "attached": is_attached,
                                "active_web": is_web_active,
                                "created": parts[3] if len(parts) > 3 else ""
                            })
                res_bytes = json.dumps({"status": "ok", "socket": sock_name or "default", "sessions": sessions}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Error listing sessions: {e}")
            return

        if req_path == "/api/nodes/sockets":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            target_node = params.get("node", [None])[0]
            refresh = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
            res_data = handle_api_node_sockets(target_node=target_node, refresh=refresh)
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/agent/inbox":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            status_data = get_agent_inbox_status()
            res_bytes = json.dumps(status_data).encode('utf-8')
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/transcript/sessions":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            try:
                limit = int(params.get("limit", [50])[0])
            except (TypeError, ValueError):
                limit = 50
            source = params.get("source", [None])[0]
            res_data = handle_api_transcript_sessions(
                limit=limit, source=source)
            res_bytes = json.dumps(res_data).encode('utf-8')
            code = 200 if res_data.get("status") != "error" else 503
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/transcript/search":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            q = params.get("q", params.get("query", [""]))[0]
            try:
                limit = int(params.get("limit", [30])[0])
            except (TypeError, ValueError):
                limit = 30
            source = params.get("source", [None])[0]
            res_data = handle_api_transcript_search(
                q, limit=limit, source=source)
            res_bytes = json.dumps(res_data).encode('utf-8')
            code = 200 if res_data.get("status") != "error" else 503
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/transcript/session":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            sid = params.get("id", [None])[0]
            include_thinking = params.get(
                "include_thinking", ["0"])[0] in ("1", "true", "yes")
            try:
                limit = int(params.get("limit", [200])[0])
            except (TypeError, ValueError):
                limit = 200
            res_data = handle_api_transcript_session(
                sid, include_thinking=include_thinking, limit=limit)
            res_bytes = json.dumps(res_data).encode('utf-8')
            code = 200 if res_data.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/theme/detect":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            node_name = params.get("node", [None])[0]
            node_ip = params.get("ip", [None])[0]
            res_data = get_system_node_theme(node_name, node_ip)
            res_bytes = json.dumps({"status": "ok", "theme": res_data}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/theme":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            theme_bytes = b'{"theme": "cyan-slate", "font_size": 16}'
            if os.path.exists(THEME_CONFIG_FILE):
                try:
                    with open(THEME_CONFIG_FILE, "rb") as f:
                        theme_bytes = f.read()
                except Exception:
                    pass
            self.send_header("Content-Length", str(len(theme_bytes)))
            self.end_headers()
            self.wfile.write(theme_bytes)
            return
        
        if req_path in ("/setup", "/register", "/qr") or "setup" in self.path or "qr" in self.path:
            client_ip = self.client_address[0]
            ua = self.headers.get("User-Agent", "")
            host_hdr = self.headers.get("Host", "")
            onboarding_html = generate_onboarding_html(client_ip, ua, host_header=host_hdr)
            content_bytes = onboarding_html.encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content_bytes)))
            self.end_headers()
            self.wfile.write(content_bytes)
            return

        if req_path == "/api/tmux/windows":
            try:
                query = self.path.split('?')[1] if '?' in self.path else ""
                params = urllib.parse.parse_qs(query)
                sock_name = params.get("socket", [None])[0]
                sock = None if (not sock_name or sock_name == "default") else sock_name
                prefix = tmux_prefix_for(sock_name)
                res = subprocess.run(prefix + ["list-windows", "-a", "-F", "#{session_name}:#{window_index} #{window_name} #{window_active} #{window_panes}"], capture_output=True, text=True, timeout=2, env=clean_tmux_env())
                windows = []
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.strip().splitlines():
                        parts = line.strip().split(maxsplit=3)
                        if len(parts) >= 4:
                            windows.append({
                                "id": parts[0],
                                "name": parts[1],
                                "active": parts[2] == "1",
                                "panes": int(parts[3]) if parts[3].isdigit() else 1
                            })
                res_bytes = json.dumps({"status": "ok", "socket": sock_name or "default", "windows": windows}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Error listing windows: {e}")
            return

        if req_path == "/api/tmux/sessions":
            try:
                res = subprocess.run(["tmux", "list-sessions", "-F", "#{session_name}|#{session_windows}|#{session_attached}|#{session_created}"], capture_output=True, text=True, timeout=2)
                sessions = []
                if res.returncode == 0 and res.stdout.strip():
                    for line in res.stdout.strip().splitlines():
                        parts = line.strip().split("|")
                        if len(parts) >= 3:
                            sessions.append({
                                "name": parts[0],
                                "windows_count": int(parts[1]) if parts[1].isdigit() else 1,
                                "attached": parts[2] == "1",
                                "created": parts[3] if len(parts) > 3 else ""
                            })
                res_bytes = json.dumps({"status": "ok", "sessions": sessions}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Error listing sessions: {e}")
            return

        if req_path == "/api/nodes":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            try:
                with NODE_CACHE_LOCK:
                    cached_nodes = list(NODE_CACHE)
                if not cached_nodes:
                    cached_nodes = scan_mesh_nodes()
                res_bytes = json.dumps({"status": "ok", "nodes": cached_nodes}).encode('utf-8')
            except Exception as e:
                res_bytes = json.dumps({"status": "error", "error": str(e)}).encode('utf-8')
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/drafts":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            drafts_content = b"[]"
            if os.path.exists(DRAFTS_FILE):
                try:
                    with open(DRAFTS_FILE, "rb") as f:
                        drafts_content = f.read()
                except Exception:
                    pass
            self.send_header("Content-Length", str(len(drafts_content)))
            self.end_headers()
            self.wfile.write(drafts_content)
            return

        if req_path == "/api/drafts/export":
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", "attachment; filename=\"syscontrol_drafts_history.json\"")
            drafts_content = b"[]"
            if os.path.exists(DRAFTS_FILE):
                try:
                    with open(DRAFTS_FILE, "rb") as f:
                        drafts_content = f.read()
                except Exception:
                    pass
            self.send_header("Content-Length", str(len(drafts_content)))
            self.end_headers()
            self.wfile.write(drafts_content)
            return

        if req_path == "/api/projects":
            try:
                fav_file = os.path.expanduser('~/.config/syscontrol/favorite_projects.txt')
                favorites = set()
                if os.path.exists(fav_file):
                    with open(fav_file) as f:
                        favorites = set(line.strip() for line in f if line.strip())

                repos = []
                search_roots = ['/home/super', '/home/super/Projects', '/home/super/Work', '/home/super/web']
                seen = set()

                for s_root in search_roots:
                    if not os.path.exists(s_root): continue
                    for root, dirs, files in os.walk(s_root):
                        depth = root.count(os.sep) - s_root.count(os.sep)
                        if depth > 3:
                            dirs.clear()
                            continue
                        if '.git' in dirs:
                            dirs.remove('.git')
                            if root in seen: continue
                            seen.add(root)
                            mtime = os.path.getmtime(root)
                            try:
                                res = subprocess.run(['git', '-C', root, 'log', '-1', '--format=%ct'], capture_output=True, text=True, timeout=1)
                                if res.returncode == 0 and res.stdout.strip().isdigit():
                                    mtime = int(res.stdout.strip())
                            except Exception:
                                pass
                            repos.append({
                                'path': root,
                                'name': os.path.basename(root),
                                'mtime': mtime,
                                'mtime_str': time.strftime('%Y-%m-%d %H:%M', time.localtime(mtime)),
                                'is_fav': root in favorites
                            })

                for fav in favorites:
                    if os.path.exists(fav) and fav not in seen:
                        seen.add(fav)
                        repos.append({
                            'path': fav,
                            'name': os.path.basename(fav),
                            'mtime': os.path.getmtime(fav),
                            'mtime_str': time.strftime('%Y-%m-%d %H:%M', time.localtime(os.path.getmtime(fav))),
                            'is_fav': True
                        })

                # --- TMUX AGENT DETECTION & RANKING ---
                tmux_agents = {}
                try:
                    res = subprocess.run([
                        'tmux', 'list-panes', '-a',
                        '-F', '#{session_name}|#{window_index}|#{pane_index}|#{window_name}|#{pane_current_path}|#{pane_current_command}|#{pane_title}|#{pane_pid}'
                    ], capture_output=True, text=True, timeout=2)
                    if res.returncode == 0 and res.stdout:
                        uuid_pattern = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.IGNORECASE)
                        for line in res.stdout.splitlines():
                            parts = line.split('|')
                            if len(parts) < 8: continue
                            sess, win_idx, pane_idx, win, path, cmd, title, pid = (
                                parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], parts[6], parts[7]
                            )
                            if not path or not os.path.exists(path): continue
                            norm_path = os.path.abspath(path)
                            
                            is_agent = False
                            sess_lower = sess.lower()
                            title_win = (win + ' ' + title).lower()
                            
                            if sess_lower.startswith('agy-') or sess_lower.startswith('agent') or sess_lower.startswith('swarm') or any(k in sess_lower for k in ['agent', 'agy', 'swarm', 'claude', 'codex']):
                                is_agent = True
                            elif any(k in (win + ' ' + title) for k in ['🏃 working', '😴 idle', '🚀 initializing']):
                                is_agent = True
                            elif any(k in title_win for k in ['agent', 'agy', 'swarm', 'claude', 'codex', 'antigravity']):
                                is_agent = True
                            elif uuid_pattern.search(win + ' ' + title):
                                is_agent = True
                            elif cmd.lower() in ['agy', 'agent', 'antigravity', 'claude', 'codex']:
                                is_agent = True
                                
                            if is_agent:
                                status = 'working' if '🏃 working' in (win + ' ' + title) else (
                                    'initializing' if '🚀 initializing' in (win + ' ' + title) else (
                                        'idle' if '😴 idle' in (win + ' ' + title) else 'active'
                                    )
                                )
                                if norm_path not in tmux_agents:
                                    tmux_agents[norm_path] = []
                                tmux_agents[norm_path].append({
                                    'session': sess,
                                    'target': f"{sess}:{win_idx}.{pane_idx}",
                                    'window': win,
                                    'title': title,
                                    'cmd': cmd,
                                    'status': status
                                })
                except Exception:
                    pass

                # Match tmux pane paths to scanned repos using longest prefix match
                repo_paths = sorted([r['path'] for r in repos], key=lambda p: len(p), reverse=True)
                for r in repos:
                    r['agents'] = []

                for pane_path, ag_list in tmux_agents.items():
                    matched_repo = None
                    for r_path in repo_paths:
                        if pane_path == r_path or pane_path.startswith(r_path + '/'):
                            matched_repo = r_path
                            break
                    if matched_repo:
                        for r in repos:
                            if r['path'] == matched_repo:
                                r['agents'].extend(ag_list)
                                break

                for r in repos:
                    r['agent_count'] = len(r['agents'])
                    r['has_agents'] = r['agent_count'] > 0
                    r['has_working'] = any(a['status'] == 'working' for a in r['agents'])
                    if r['has_agents']:
                        working_cnt = sum(1 for a in r['agents'] if a['status'] == 'working')
                        init_cnt = sum(1 for a in r['agents'] if a['status'] == 'initializing')
                        idle_cnt = sum(1 for a in r['agents'] if a['status'] == 'idle')
                        status_parts = []
                        if working_cnt > 0: status_parts.append(f"🏃 {working_cnt} Working")
                        if init_cnt > 0: status_parts.append(f"🚀 {init_cnt} Init")
                        if idle_cnt > 0: status_parts.append(f"😴 {idle_cnt} Idle")
                        if not status_parts: status_parts.append(f"🤖 {r['agent_count']} Active")
                        r['agent_summary'] = " • ".join(status_parts)
                    else:
                        r['agent_summary'] = ""

                # Sort: 1) Projects with active agents first (has_working, then count desc), 2) Favorites, 3) mtime desc
                repos.sort(key=lambda r: (
                    0 if r['has_agents'] else 1,
                    0 if r['has_working'] else 1,
                    -r['agent_count'],
                    0 if r['is_fav'] else 1,
                    -r['mtime']
                ))

                res_bytes = json.dumps({"status": "ok", "projects": repos}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Error fetching projects: {e}")
            return

        if req_path == "/api/sysinfo":
            data = handle_api_sysinfo()
            res_bytes = json.dumps(data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/idle":
            data = handle_api_idle_status()
            res_bytes = json.dumps(data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/tmux/is_fzf_active":
            is_active = False
            try:
                if os.path.exists("/tmp/tmux_popup_active"):
                    is_active = True
                else:
                    res = subprocess.run(["pgrep", "-x", "fzf"], capture_output=True)
                    if res.returncode == 0:
                        is_active = True
            except Exception:
                pass
            res_bytes = json.dumps({"active": is_active}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return
        if req_path == "/api/bus/status":
            res_data = handle_api_bus_status()
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/accounts":
            res_data = handle_api_bus_accounts()
            code = 200 if res_data.get("status") != "error" else 500
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/swarms":
            res_data = handle_api_bus_swarms()
            code = 200 if res_data.get("status") != "error" else 500
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/work-orders":
            res_data = handle_api_bus_work_orders()
            code = 200 if res_data.get("status") != "error" else 500
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/work-orders/status":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            wo_id = params.get("id", [None])[0] or params.get("work_order_id", [""])[0]
            node = params.get("node", [None])[0]
            res_data = handle_api_bus_work_orders_status(wo_id, node=node)
            res_bytes = json.dumps(res_data).encode('utf-8')
            code = 200 if res_data.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/work-orders/logs":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            wo_id = params.get("id", [None])[0] or params.get("work_order_id", [""])[0]
            node = params.get("node", [None])[0]
            tail = int(params.get("tail", [50])[0])
            res_data = handle_api_bus_work_orders_logs(wo_id, node=node, tail_lines=tail)
            res_bytes = json.dumps(res_data).encode('utf-8')
            code = 200 if res_data.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/portal":
            res_data = handle_api_bus_portal()
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/worktrees":
            res_data = handle_api_worktrees()
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/worktrees/agent/status":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            slug = params.get("slug", [""])[0]
            path = params.get("path", [None])[0]
            res_data = handle_api_worktree_agent_status(slug, path=path)
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/worktrees/agent/logs":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            slug = params.get("slug", [""])[0]
            lines = int(params.get("lines", [50])[0])
            res_data = handle_api_worktree_agent_logs(slug, lines=lines)
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/waypipe/sessions":
            res_data = handle_api_waypipe_sessions()
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/waypipe/apps":
            res_data = handle_api_waypipe_apps()
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/slots/tiers":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            try:
                limit = int(params.get("limit", [50])[0])
            except (TypeError, ValueError):
                limit = 50
            res_data = handle_api_slot_tiers(limit=limit)
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/tmux/health":
            res_data = handle_api_tmux_health()
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/tmux/tiers":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            try:
                limit = int(params.get("limit", [50])[0])
            except (TypeError, ValueError):
                limit = 50
            res_data = handle_api_tmux_tiers(limit=limit)
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/health":
            res_bytes = json.dumps({"status": "ok", "timestamp": time.time()}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/gesture/test":
            query = self.path.split('?')[1] if '?' in self.path else ""
            params = urllib.parse.parse_qs(query)
            sock_name = params.get("socket", ["default"])[0]
            res_data = {
                "status": "ok",
                "service": "python-touch-gesture-api",
                "timestamp": time.time(),
                "iso_time": datetime.now().isoformat(),
                "gesture_modes_supported": ["session", "window", "node", "tui_pass"],
                "active_tmux_socket": sock_name,
                "server_pid": os.getpid()
            }
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path in ("/manifest.json", "/sw.js"):
            file_path = os.path.join(PWA_DIR, req_path.lstrip("/"))
            if os.path.exists(file_path):
                ext = os.path.splitext(file_path)[1]
                content_type = MIME_TYPES.get(ext, "text/plain")
                with open(file_path, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

        if req_path == "/token" or req_path.endswith("/token"):
            try:
                req = urllib.request.urlopen(f"http://{TTYD_HOST}:{TTYD_PORT}/token")
                content = req.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except Exception:
                res_bytes = json.dumps({"token": ""}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            return

        if any(req_path.endswith(ext) for ext in ('.js', '.css', '.png', '.jpg', '.ico', '.map', '.wasm', '.woff', '.woff2', '.ttf')):
            try:
                req = urllib.request.urlopen(f"http://{TTYD_HOST}:{TTYD_PORT}{self.path}")
                content = req.read()
                ct = req.headers.get("Content-Type", "application/octet-stream")
                self.send_response(200)
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            except Exception:
                pass

        try:
            req = urllib.request.urlopen(f"http://{TTYD_HOST}:{TTYD_PORT}/", timeout=5)
            raw_html = req.read().decode('utf-8', errors='ignore')
            
            if "</head>" not in raw_html or "</body>" not in raw_html:
                raise ValueError("Incomplete HTML received from ttyd daemon")

            injected_html = raw_html.replace("</head>", f"{PWA_HEAD}\n</head>")
            injected_html = injected_html.replace("</body>", f"{PWA_BODY}\n</body>")
            
            content_bytes = injected_html.encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-store, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_header("Content-Length", str(len(content_bytes)))
            self.end_headers()
            self.wfile.write(content_bytes)
        except Exception as e:
            err_msg = f"<!DOCTYPE html><html><head><title>SysControl PWA Proxy</title><meta http-equiv='refresh' content='2'></head><body style='background:#000000;color:#f8fafc;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;'><div style='text-align:center;background:#1e293b;padding:24px;border-radius:12px;border:1px solid #38bdf8;'><h3>📡 SysControl PWA Connecting...</h3><p style='color:#94a3b8;'>ttyd terminal daemon is initializing. Auto-reconnecting in 2s...</p></div></body></html>"
            content_bytes = err_msg.encode('utf-8')
            self.send_response(503)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Retry-After", "2")
            self.send_header("Content-Length", str(len(content_bytes)))
            self.end_headers()
            self.wfile.write(content_bytes)


    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path.startswith("/api/lock-qr/"):
            try:
                clen = max(0, int(self.headers.get("Content-Length") or 0))
            except ValueError:
                clen = 0
            raw_body = self.rfile.read(clen) if clen > 0 else b""
            if raw_body:
                try:
                    body_dict = json.loads(raw_body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    err = json.dumps({"ok": False, "error": "invalid JSON body"}).encode("utf-8")
                    self._send_portal_response(400, "application/json; charset=utf-8", err)
                    return
                if not isinstance(body_dict, dict):
                    body_dict = {}
            else:
                body_dict = {}
            client_ip = _get_client_ip(self)
            portal = _load_lock_portal()
            try:
                res = portal.handle_post(parsed.path, body_dict, headers=dict(self.headers), client_ip=client_ip)
            except TypeError:
                res = portal.handle_post(parsed.path, body_dict, headers=dict(self.headers))
            if res is not None:
                extra_headers = []
                if res[0] == 200:
                    if parsed.path in ("/api/lock-qr/session/renew", "/api/lock-qr/confirm-unlock", "/api/lock-qr/passkey/verify"):
                        cookie_hdr = _owner_hub_cookie_header()
                        if cookie_hdr:
                            extra_headers.append(("Set-Cookie", cookie_hdr))
                    elif parsed.path == "/api/lock-qr/session/logout":
                        extra_headers.append(("Set-Cookie", "pixos_hub_token=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"))
                self._send_portal_response(*res, extra_headers=extra_headers)
                return

        if self.path == "/api/hub/sync":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant or req_tenant.get("id") != "owner":
                return _send_hub_json(self, {"status": "error", "error": "Owner session required"}, code=403 if req_tenant else 401)
            return _send_hub_json(self, handle_api_hub_overview(refresh=True))

        if self.path == "/api/hub/gossip":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant or req_tenant.get("id") != "owner":
                return _send_hub_json(self, {"status": "error", "error": "Owner token required"}, code=403 if req_tenant else 401)
            clen = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(clen).decode("utf-8") or "{}") if clen else {}
            merged = _load_hub_module().merge_gossip_state(payload)
            return _send_hub_json(self, {"status": "ok", **merged})

        if self.path == "/api/hub/runtime":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant or req_tenant.get("id") != "owner":
                return _send_hub_json(self, {"status": "error", "error": "Owner session required"}, code=403 if req_tenant else 401)
            clen = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(clen).decode("utf-8") or "{}") if clen else {}
            return _send_hub_json(self, handle_api_hub_runtime(
                node_name=payload.get("node"),
                action=payload.get("action", "enable"),
            ))

        if self.path == "/api/hub/tenants":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant or req_tenant.get("id") != "owner":
                return _send_hub_json(self, {"status": "error", "error": "Owner session required"}, code=403 if req_tenant else 401)
            clen = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(clen).decode("utf-8") or "{}") if clen else {}
            hub_mod = _load_hub_module()
            act = payload.get("action", "set")
            if act == "delete":
                ok = hub_mod.delete_tenant(payload.get("id", ""))
                out = {"status": "ok" if ok else "error", "deleted": ok}
            else:
                t = hub_mod.upsert_tenant(
                    payload.get("id", "owner"),
                    label=payload.get("label"),
                    allowed_nodes=payload.get("allowed_nodes"),
                    allowed_services=payload.get("allowed_services"),
                    primary_server=payload.get("primary_server"),
                )
                out = {"status": "ok", "tenant": {k: v for k, v in t.items() if k != "token"}}
            return _send_hub_json(self, out)

        if self.path.split("?")[0] == "/api/hub/waypipe/launch":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "error": "Unauthorized"}, code=401)
            clen = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(clen) if clen > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8") or "{}") if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = {}
            command = str(payload.get("command") or "").strip()
            if not command:
                return _send_hub_json(self, {"status": "error", "ok": False, "error": "command is required"}, code=400)
            host = str(payload.get("host") or "local").strip() or "local"
            target = str(payload.get("target") or "phone").strip().lower() or "phone"
            if target not in ("phone", "desktop"):
                target = "phone"
            try:
                width = int(payload.get("width") or 1024)
            except (TypeError, ValueError):
                width = 1024
            try:
                height = int(payload.get("height") or 768)
            except (TypeError, ValueError):
                height = 768
            audio = bool(payload.get("audio", False))
            res = _load_lock_portal().launch_waypipe_app(
                command,
                host=host,
                target=target,
                width=width,
                height=height,
                audio=audio,
                power_mod=_load_power_state(),
            )
            return _send_hub_json(self, res)

        if self.path.split("?")[0] == "/api/hub/waypipe/stop":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "error": "Unauthorized"}, code=401)
            clen = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(clen) if clen > 0 else b""
            try:
                payload = json.loads(raw.decode("utf-8") or "{}") if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = {}
            session_id = str(payload.get("session_id") or "").strip()
            if not session_id:
                return _send_hub_json(self, {"status": "error", "ok": False, "error": "session_id is required"}, code=400)
            target = str(payload.get("target") or "phone").strip().lower() or "phone"
            if target not in ("phone", "desktop"):
                target = "phone"
            res = _load_lock_portal().stop_waypipe_session(session_id, target=target)
            return _send_hub_json(self, res)

        if self.path.startswith("/tailnet/"):
            handle_tailnet_proxy(self, method="POST")
            return

        req_path = self.path.split('?')[0].rstrip('/')

        if req_path == "/api/upload":
            content_length = int(self.headers.get('Content-Length', 0))
            filename = self.headers.get('X-File-Name', 'upload.dat')
            filename = urllib.parse.unquote(filename)
            filename = os.path.basename(filename)
            upload_dir = os.path.expanduser("~/Downloads")
            os.makedirs(upload_dir, exist_ok=True)
            file_path = os.path.join(upload_dir, filename)
            
            try:
                with open(file_path, 'wb') as f:
                    bytes_remaining = content_length
                    while bytes_remaining > 0:
                        chunk_size = min(bytes_remaining, 65536)
                        chunk = self.rfile.read(chunk_size)
                        if not chunk: break
                        f.write(chunk)
                        bytes_remaining -= len(chunk)
                res_data = {"status": "ok", "message": f"Saved {filename} to Downloads", "path": file_path}
            except Exception as e:
                res_data = {"status": "error", "error": str(e)}
            
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/gesture/test":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                payload = json.loads(body.decode('utf-8'))
                logging.info(f"[GESTURE API] Touch gesture telemetry: {payload}")
                res_data = {
                    "status": "ok",
                    "message": f"Received telemetry for gesture '{payload.get('gesture', 'unknown')}'",
                    "received_payload": payload,
                    "server_timestamp": time.time(),
                    "haptic_ack": True
                }
            except Exception as e:
                res_data = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res_data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/action/multi":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode('utf-8'))
                targets = data.get("targets", [])
                action = data.get("action", "cmd")
                cmd_text = data.get("cmd", "")
                res_data = handle_api_action_multi(targets, action, cmd_text)
                res_bytes = json.dumps(res_data).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Multi-action error: {e}")
            return

        if req_path == "/api/theme":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            try:
                os.makedirs(os.path.dirname(THEME_CONFIG_FILE), exist_ok=True)
                with open(THEME_CONFIG_FILE, "wb") as f:
                    f.write(body)
                
                try:
                    req_data = json.loads(body.decode('utf-8'))
                    preset = req_data.get("theme", "")
                    sys_theme_map = {
                        "cyan-slate": "Flexoki Dark",
                        "neon-cyber": "Tokyo Night",
                        "oled-black": "Gruvbox Dark",
                        "dracula": "Kanagawa",
                        "solarized": "Nord",
                        "monokai": "Gruvbox Dark"
                    }
                    if preset in sys_theme_map:
                        sys_path = "/home/super/system-configuration/scripts"
                        if sys_path not in sys.path:
                            sys.path.append(sys_path)
                        import menu_theme
                        menu_theme.save_theme({"theme": sys_theme_map[preset]}, apply_styling=True)
                except Exception as e:
                    print(f"Error injecting system theme: {e}")
                
                res_bytes = json.dumps({"status": "ok"}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Error saving theme: {e}")
            return

        if req_path == "/api/bus/accounts/switch":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                acc = data.get("account", "").strip()
                res = handle_api_bus_accounts_switch(acc)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/accounts/vault":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                acc = data.get("account", "").strip()
                vault = data.get("vault_dir", "").strip()
                res = handle_api_bus_accounts_vault(acc, vault)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/accounts/category":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                acc = data.get("account", "").strip()
                cat = data.get("category", "").strip()
                res = handle_api_bus_accounts_category(acc, cat)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/work-orders/launch":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                wo_id = data.get("id", "").strip()
                node = data.get("node", "local").strip()
                account = data.get("account", "").strip()
                dry_run = bool(data.get("dry_run", False))
                res = handle_api_bus_work_orders_launch(wo_id, node, account, dry_run)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/work-orders/dispatch":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                wo_id = (data.get("id") or data.get("work_order_id", "")).strip()
                node = data.get("node", "local").strip()
                all_nodes = bool(data.get("all_nodes", False))
                cmd = data.get("cmd")
                account = data.get("account", "").strip()
                auto_fetch = bool(data.get("auto_fetch", False))
                res = handle_api_bus_work_orders_dispatch(wo_id, node=node, all_nodes=all_nodes, cmd=cmd, account=account, auto_fetch=auto_fetch)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/work-orders/cancel":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                wo_id = (data.get("id") or data.get("work_order_id", "")).strip()
                node = data.get("node")
                res = handle_api_bus_work_orders_cancel(wo_id, node=node)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/work-orders/fetch":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                wo_id = (data.get("id") or data.get("work_order_id", "")).strip()
                node = data.get("node")
                dest = data.get("dest")
                res = handle_api_bus_work_orders_fetch(wo_id, node=node, dest=dest)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/portal/restart":
            res = handle_api_bus_portal_restart()
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 500
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/bus/swarm/action":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                swarm_id = (data.get("swarm_id") or data.get("id", "")).strip()
                action = (data.get("action") or "").strip().lower()
                res = handle_api_bus_swarm_action(swarm_id, action, **data)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/worktrees/agent/dispatch":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                slug = data.get("slug", "").strip()
                path = data.get("path")
                role = data.get("role", "coder")
                prompt = data.get("prompt")
                task_id = data.get("task_id")
                res = handle_api_worktree_agent_dispatch(slug, path=path, role=role, prompt=prompt, task_id=task_id)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/worktrees/agent/action":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                slug = data.get("slug", "").strip()
                action = data.get("action", "").strip()
                res = handle_api_worktree_agent_action(slug, action, **data)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/waypipe/launch":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                host = data.get("host", "localhost")
                command = data.get("command") or data.get("cmd")
                video = bool(data.get("video", True))
                audio = bool(data.get("audio", False))
                compression = data.get("compression", "auto")
                res = handle_api_waypipe_launch(host, command, video, audio, compression)
            except Exception as e:
                res = {"status": "error", "error": f"Invalid payload: {e}"}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/waypipe/terminate":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                sess_id = data.get("session_id", "").strip()
                res = handle_api_waypipe_terminate(sess_id)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/waypipe/audio":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                sess_id = data.get("session_id", "").strip()
                enable_audio = bool(data.get("enable_audio", False))
                res = handle_api_waypipe_audio(sess_id, enable_audio)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            code = 200 if res.get("status") != "error" else 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/hardware/fan":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            level = json.loads(body.decode('utf-8')).get("level", "auto")
            res = handle_api_hardware_fan(level)
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/hardware/cpu":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            gov = json.loads(body.decode('utf-8')).get("governor", "schedutil")
            res = handle_api_hardware_cpu(gov)
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/brightness":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            pct = json.loads(body.decode('utf-8')).get("pct", 100)
            res = handle_api_brightness(pct)
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/idle/enable":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            action = "enable"
            profile = "audio-safe"
            try:
                parsed = json.loads(body.decode('utf-8'))
                action = parsed.get("action", "enable")
                profile = parsed.get("profile", "audio-safe")
            except Exception:
                pass
            res = handle_api_idle_action(action, profile)
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path in ("/api/idle/wake", "/api/idle/disable"):
            res = handle_api_idle_action("wake")
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/state/head-action":
            req_tenant, _ = _resolve_request_tenant(self)
            if not req_tenant:
                return _send_hub_json(self, {"status": "error", "ok": False, "error": "Unauthorized"}, code=401)
            clen = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(clen) if clen > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {}
            if not isinstance(body, dict):
                body = {}
            node = str(body.get("node") or "").strip()
            head_id = str(body.get("head_id") or "").strip()
            action = str(body.get("action") or "").strip().lower()
            if action not in ("park", "unpark", "keep-alive", "freeze-idle"):
                res = {"ok": False, "error": f"invalid action: {action}"}
            elif action != "freeze-idle" and not head_id:
                res = {"ok": False, "error": "head_id is required"}
            elif node and not _is_local_node_name(node):
                ip = _resolve_node_ip(node)
                if not ip:
                    res = {"ok": False, "node": node, "action": action, "error": f"unable to resolve IP for '{node}'"}
                else:
                    owner_tenant = _load_hub_module().load_tenants().get("owner") or {}
                    tok = owner_tenant.get("token") or ""
                    hdrs = {"Content-Type": "application/json"}
                    if tok:
                        hdrs["Authorization"] = f"Bearer {tok}"
                    target_url = f"http://{ip}:{PORT}/api/state/head-action"
                    req = urllib.request.Request(
                        target_url,
                        data=json.dumps({"node": node, "head_id": head_id, "action": action}).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            remote_data = json.loads(resp.read().decode("utf-8") or "{}")
                        res = {
                            "ok": bool(remote_data.get("ok", True)),
                            "node": node,
                            "head_id": head_id,
                            "action": action,
                            "remote": remote_data,
                        }
                    except Exception as exc:
                        res = {"ok": False, "node": node, "head_id": head_id, "action": action, "error": str(exc)}
            elif action == "freeze-idle":
                ps = _load_power_state()
                freeze_res = ps.soft_suspend(lock_screen=False, dpms_off=False, freeze_cgroups=True)
                res = {
                    "ok": bool(freeze_res.get("ok", True)),
                    "node": node or socket.gethostname(),
                    "action": action,
                    **freeze_res,
                }
            else:
                sm = _load_state_monitor()
                parked = action == "park"
                park_res = sm.set_head_parked(head_id, parked)
                res = {
                    "ok": bool(park_res.get("ok", True)),
                    "node": node or socket.gethostname(),
                    "head_id": head_id,
                    "action": action,
                    "parked": parked,
                    **park_res,
                }
            return _send_hub_json(self, res, code=200 if res.get("ok", True) else 400)

        if req_path.startswith("/api/power/"):
            clen = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(clen) if clen > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {}
            ps = _load_power_state()
            if req_path == "/api/power/soft-suspend":
                res = ps.soft_suspend(
                    lock_screen=bool(body.get("lock_screen", True)),
                    dpms_off=bool(body.get("dpms_off", True)),
                    freeze_cgroups=bool(body.get("freeze_cgroups", True)),
                )
            elif req_path == "/api/power/thaw":
                res = ps.thaw_system(
                    unlock=bool(body.get("unlock", False)),
                    dpms_on=bool(body.get("dpms_on", True)),
                    wake_server_idle=bool(body.get("wake_server_idle", True)),
                )
            elif req_path == "/api/power/discover":
                res = ps.discover_fleet_macs()
            elif req_path == "/api/power/wake-node":
                node = str(body.get("node") or "").strip()
                if not node:
                    res = {"ok": False, "error": "missing node"}
                else:
                    res = ps.wake_fleet_node(
                        node,
                        mac=body.get("mac"),
                        unlock=bool(body.get("unlock", False)),
                        relay_hop=bool(body.get("relay_hop", False)),
                        watch=bool(body.get("watch", True)),
                    )
            elif req_path == "/api/power/wake-all":
                res = ps.wake_all_fleet(
                    include_self=bool(body.get("include_self", False)),
                    unlock=bool(body.get("unlock", False)),
                )
            elif req_path == "/api/power/node-action":
                node = str(body.get("node") or "").strip()
                action = str(body.get("action") or "").strip().lower()
                if not node or action not in ("thaw", "soft-suspend", "wake"):
                    res = {"ok": False, "error": "invalid node or action"}
                elif action == "wake":
                    res = ps.wake_fleet_node(node, unlock=False, watch=True)
                elif _is_local_node_name(node):
                    if action == "thaw":
                        res = ps.thaw_system(
                            unlock=bool(body.get("unlock", False)),
                            dpms_on=bool(body.get("dpms_on", True)),
                            wake_server_idle=bool(body.get("wake_server_idle", True)),
                        )
                    else:
                        res = ps.soft_suspend(
                            lock_screen=bool(body.get("lock_screen", True)),
                            dpms_off=bool(body.get("dpms_off", True)),
                            freeze_cgroups=bool(body.get("freeze_cgroups", True)),
                        )
                else:
                    ip = _resolve_node_ip(node)
                    if not ip:
                        res = {"ok": False, "node": node, "action": action, "error": f"unable to resolve IP for '{node}'"}
                    else:
                        target_url = f"http://{ip}:{PORT}/api/power/{action}"
                        req_payload = (
                            {"unlock": bool(body.get("unlock", False)), "dpms_on": True, "wake_server_idle": True}
                            if action == "thaw"
                            else {"lock_screen": True, "dpms_off": True, "freeze_cgroups": True}
                        )
                        req = urllib.request.Request(
                            target_url,
                            data=json.dumps(req_payload).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        try:
                            with urllib.request.urlopen(req, timeout=6) as resp:
                                remote_data = json.loads(resp.read().decode("utf-8") or "{}")
                            res = {"ok": bool(remote_data.get("ok", True)), "node": node, "action": action, "remote": remote_data}
                        except Exception as exc:
                            res = {"ok": False, "node": node, "action": action, "error": str(exc)}
            else:
                res = {"ok": False, "error": "unknown power endpoint"}
            status = 200 if res.get("ok", True) else 400
            self._send_portal_response(status, "application/json; charset=utf-8", json.dumps(res).encode("utf-8"))
            return
        if self.path == "/api/register-device":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode('utf-8'))
                dev_name = data.get("device_name", "Smartphone Device")
                client_ip = self.client_address[0]
                ua = self.headers.get("User-Agent", "")

                devices = []
                if os.path.exists(REGISTERED_DEVICES_FILE):
                    try:
                        with open(REGISTERED_DEVICES_FILE, "r", encoding="utf-8") as f:
                            devices = json.load(f)
                    except Exception:
                        devices = []

                new_entry = {
                    "ip": client_ip,
                    "device_name": dev_name,
                    "user_agent": ua,
                    "registered_at": time.time()
                }

                devices = [d for d in devices if d.get("ip") != client_ip]
                devices.append(new_entry)

                with open(REGISTERED_DEVICES_FILE, "w", encoding="utf-8") as f:
                    json.dump(devices, f, indent=2, ensure_ascii=False)

                res_bytes = json.dumps({"status": "ok", "registered": True, "device": new_entry}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Error registering device: {e}")
            return

        if self.path == "/api/drafts":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            try:
                parsed = json.loads(body.decode('utf-8'))
                with open(DRAFTS_FILE, "w", encoding="utf-8") as f:
                    json.dump(parsed, f, indent=2, ensure_ascii=False)
                res_bytes = json.dumps({"status": "ok", "count": len(parsed)}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Invalid JSON payload: {e}")
        if self.path == "/api/upload-clipboard-image":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode('utf-8'))
                img_data_base64 = data.get("image_base64", "")
                sock_name = data.get("socket")
                if not sock_name or str(sock_name).lower() in ("undefined", "null", "none", ""):
                    sock_name = "default"

                if "," in img_data_base64:
                    img_data_base64 = img_data_base64.split(",", 1)[1]
                img_bytes = base64.b64decode(img_data_base64)
                target_pane = data.get("target") or data.get("session")
                remote_host = data.get("host") or data.get("node")
                if not remote_host:
                    try:
                        _, _, active_sess, _, _ = get_ttyd_client_info(socket_name=sock_name)
                        if active_sess and str(active_sess).startswith("remote_"):
                            remote_host = str(active_sess)[len("remote_"):]
                    except Exception:
                        pass

                if deliver_image_to_terminal:
                    result = deliver_image_to_terminal(
                        image_bytes=img_bytes,
                        target_pane=target_pane,
                        socket_name=sock_name,
                        origin_node="pwa",
                        app_id="syscontrol-pwa",
                        remote_host=remote_host,
                    )
                    res_bytes = json.dumps(result).encode('utf-8')
                else:
                    res_bytes = json.dumps({"status": "ok", "bytes": len(img_bytes)}).encode('utf-8')

                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Error saving clipboard image: {e}")
            return

        if self.path == "/api/upload-clipboard-text":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode('utf-8'))
                text_data = data.get("text", "")
                sock_name = data.get("socket") or "default"
                target_pane = data.get("target") or data.get("session")

                if deliver_text_to_terminal:
                    deliver_text_to_terminal(
                        text=text_data,
                        target_pane=target_pane,
                        socket_name=sock_name,
                        origin_node="pwa",
                        app_id="syscontrol-pwa",
                        paste_into_pane=True,
                    )

                res_bytes = json.dumps({"status": "ok", "length": len(text_data)}).encode('utf-8')
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
            except Exception as e:
                self.send_error(400, f"Error saving clipboard text: {e}")
            return

        if self.path.startswith("/api/action"):
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            
            try:
                data = json.loads(body.decode('utf-8'))
                action = data.get("action", "")
                target_node = data.get("node") or data.get("node_name") or ""
                sock_name = data.get("socket")
                if not sock_name or str(sock_name).lower() in ("undefined", "null", "none", ""):
                    sock_name = "default"
                
                if _is_local_node_name(target_node) and sock_name != "default":
                    sock_path = f"/tmp/tmux-{os.getuid()}/{sock_name}"
                    custom_sock_path = os.path.join(AGENT_SOCKET_DIR, sock_name)
                    if not os.path.exists(sock_path) and not os.path.exists(custom_sock_path):
                        sock_name = "default"

                success = False
                msg = ""

                target_pane = data.get("target") or get_active_tmux_target(socket_name=sock_name)
                target_sess = target_pane.split(":")[0] if (target_pane and ":" in target_pane) else "main"
                if not target_pane:
                    target_pane = f"{target_sess}:1.1"

                # --- POPUP FLOATING ACTIONS (ROUNDED CYAN BORDER OVERLAYS) ---
                if action == "tmux-select-window":
                    win_id = data.get("window_id", "")
                    if win_id:
                        sess_name = win_id.split(":")[0] if ":" in win_id else target_sess
                        if target_node and not _is_local_node_name(target_node):
                            success, msg = attach_ttyd_to_target(node_name=target_node, sock_name=sock_name, sess_name=sess_name, win_id=win_id)
                        else:
                            attach_ttyd_to_target(node_name=target_node or "local", sock_name=sock_name, sess_name=sess_name, win_id=win_id)
                            success, msg = send_tmux_cmd(["select-window", "-t", win_id], socket_name=sock_name)
                elif action == "tmux-select-pane":
                    pane_id = data.get("pane_id", "")
                    if pane_id:
                        sess_name = pane_id.split(":")[0] if ":" in pane_id else target_sess
                        if target_node and not _is_local_node_name(target_node):
                            success, msg = attach_ttyd_to_target(node_name=target_node, sock_name=sock_name, sess_name=sess_name, pane_id=pane_id)
                        else:
                            attach_ttyd_to_target(node_name=target_node or "local", sock_name=sock_name, sess_name=sess_name, pane_id=pane_id)
                            success, msg = send_tmux_cmd(["select-pane", "-t", pane_id], socket_name=sock_name)
                elif action == "rename-tmux-window":
                    new_name = (data.get("new_name") or data.get("name") or "").strip()
                    target = data.get("target") or target_pane
                    if new_name:
                        success, msg = send_tmux_cmd(["rename-window", "-t", target, new_name], socket_name=sock_name)
                    else:
                        success, msg = False, "Missing new_name"
                elif action == "launch-project":
                    proj_path = data.get("path", "")
                    mode = data.get("mode", "cd")
                    target_agent = data.get("target_agent", "")
                    custom_name = (data.get("custom_name") or data.get("window_name") or "").strip()
                    proj_name = custom_name if custom_name else (os.path.basename(proj_path) if proj_path else "proj")
                    
                    if mode == "focus-agent":
                        if target_agent:
                            send_tmux_cmd(["select-pane", "-t", target_agent], socket_name=sock_name)
                            send_tmux_cmd(["switch-client", "-t", target_agent], socket_name=sock_name)
                        else:
                            success, msg = send_tmux_cmd(["new-window", "-t", target_sess, "-n", proj_name, "-c", proj_path], socket_name=sock_name)
                    elif mode == "window":
                        success, msg = send_tmux_cmd(["new-window", "-t", target_sess, "-n", proj_name, "-c", proj_path], socket_name=sock_name)
                    elif mode == "split":
                        success, msg = send_tmux_cmd(["split-window", "-t", target_pane, "-c", proj_path], socket_name=sock_name)
                    elif mode == "agy":
                        win_title = custom_name if custom_name else "agy"
                        success, msg = send_tmux_cmd(["new-window", "-t", target_sess, "-n", win_title, "-c", proj_path, "agy"], socket_name=sock_name)
                    else:
                        success, msg = send_tmux_cmd(["send-keys", "-t", target_pane, f"cd '{proj_path}'", "C-m"], socket_name=sock_name)
                elif action == "fzf-projects":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "92%", "-h", "85%", "fzf-projects"], socket_name=sock_name)
                elif action == "git-tree-tui":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "95%", "-h", "90%", "git-tree-tui"], socket_name=sock_name)
                elif action == "tailnet-fleet":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "92%", "-h", "85%", "tailnet-fleet"], socket_name=sock_name)
                elif action == "syscontrol":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "90%", "-h", "85%", "syscontrol"], socket_name=sock_name)
                elif action == "fzf-menu":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "85%", "-h", "75%", "fzf-menu"], socket_name=sock_name)
                elif action == "fzf-tailscale":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "85%", "-h", "75%", "fzf-tailscale"], socket_name=sock_name)
                elif action == "fzf-services":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "85%", "-h", "75%", "fzf-services"], socket_name=sock_name)
                elif action == "fzf-sockets":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "85%", "-h", "75%", "fzf-sockets"], socket_name=sock_name)
                elif action == "fzf-history":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "85%", "-h", "75%", "fzf-history"], socket_name=sock_name)
                elif action == "fzf-git":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "85%", "-h", "75%", "fzf-git"], socket_name=sock_name)
                elif action == "fzf-ports":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "85%", "-h", "75%", "fzf-ports"], socket_name=sock_name)
                elif action == "close-popup":
                    send_tmux_cmd(["display-popup", "-C"], socket_name=sock_name)
                    send_tmux_cmd(["send-keys", "-t", target_pane, "C-c", "q"], socket_name=sock_name)
                    if os.path.exists("/tmp/tmux_popup_active"):
                        try: os.remove("/tmp/tmux_popup_active")
                        except Exception: pass
                    success = True
                    msg = "Popup closed"
                elif action == "htop":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "90%", "-h", "80%", "htop"], socket_name=sock_name)
                elif action == "docker-ps":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "90%", "-h", "80%", "bash -c 'docker ps 2>&1; read -p \"Press Enter to close...\"'"], socket_name=sock_name)
                elif action == "net-status":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "85%", "-h", "65%", "bash -c 'ip -brief addr 2>&1; read -p \"Press Enter to close...\"'"], socket_name=sock_name)
                elif action == "system-logs":
                    success, msg = send_tmux_cmd(["display-popup", "-t", target_sess, "-E", "-b", "rounded", "-w", "90%", "-h", "85%", "journalctl -xe -n 50"], socket_name=sock_name)
                elif action == "switch-node-tty":
                    node_name = data.get("node_name", "")
                    node_ip = data.get("node_ip", "")
                    if node_ip == "undefined":
                        node_ip = ""
                    use_tmux = data.get("use_tmux", True)
                    
                    res_tuple = get_ttyd_client_info(socket_name=sock_name)
                    c_name, ttyd_sess = res_tuple[0], res_tuple[2]
                    if not c_name:
                        import time
                        for _ in range(5):
                            time.sleep(0.2)
                            res_tuple = get_ttyd_client_info(socket_name=sock_name)
                            c_name = res_tuple[0]
                            if c_name:
                                break
                        
                    if node_name:
                        if node_name in ("tp", "local"):
                            if c_name:
                                send_tmux_cmd(["switch-client", "-c", c_name, "-t", "main"], socket_name=sock_name)
                            else:
                                send_tmux_cmd(["switch-client", "-t", "main"], socket_name=sock_name)
                            success, msg = True, "Switched"
                        else:
                            if not node_ip:
                                try:
                                    ts_out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3).stdout
                                    if ts_out:
                                        ts_data = json.loads(ts_out)
                                        for peer in ts_data.get("Peer", {}).values():
                                            if peer.get("HostName", "").lower() == node_name.lower():
                                                node_ip = (peer.get("TailscaleIPs") or [""])[0]
                                                break
                                except Exception: pass
                            
                            if node_ip:
                                sess_name = f"remote_{node_name}"
                                if use_tmux:
                                    ssh_cmd = f"ssh -o StrictHostKeyChecking=no -t super@{node_ip} 'tmux new-session -A -s main || bash'"
                                else:
                                    ssh_cmd = f"ssh -o StrictHostKeyChecking=no -t super@{node_ip}"
                                
                                send_tmux_cmd(["new-session", "-d", "-s", sess_name, ssh_cmd], socket_name=sock_name)
                                send_tmux_cmd(["set-option", "-t", sess_name, "status", "off"], socket_name=sock_name)
                                if c_name:
                                    send_tmux_cmd(["switch-client", "-c", c_name, "-t", sess_name], socket_name=sock_name)
                                else:
                                    send_tmux_cmd(["switch-client", "-t", sess_name], socket_name=sock_name)
                                success, msg = True, "Switched"
                            else:
                                success, msg = False, f"Could not resolve IP for remote node '{node_name}'"
                    else:
                        success, msg = False, "Missing node_name"
                        
                    auto_disconnect = getattr(self.server, "auto_disconnect_nodes", False)
                    if auto_disconnect and success:
                        target_sess_name = f"remote_{node_name}" if node_name not in ("tp", "local") else None
                        try:
                            # List all sessions
                            env = clean_tmux_env()
                            res = subprocess.run(["tmux", "-L", sock_name, "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, timeout=2, env=env)
                            if res.returncode == 0:
                                for s_name in res.stdout.strip().splitlines():
                                    if s_name.startswith("remote_") and s_name != target_sess_name:
                                        subprocess.run(["tmux", "-L", sock_name, "kill-session", "-t", s_name], capture_output=True, env=env)
                        except Exception:
                            pass
                        
                elif action == "disconnect-node":
                    node_name = data.get("node_name", "")
                    if node_name:
                        sess_name = f"remote_{node_name}"
                        success, msg = send_tmux_cmd(["kill-session", "-t", sess_name], socket_name=sock_name)
                        if success:
                            msg = f"Killed remote session {sess_name}"
                    else:
                        success, msg = False, "Missing node_name"
                        
                elif action == "disconnect-all-nodes":
                    try:
                        env = clean_tmux_env()
                        res = subprocess.run(["tmux", "-L", sock_name, "list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, timeout=2, env=env)
                        if res.returncode == 0:
                            for s_name in res.stdout.strip().splitlines():
                                if s_name.startswith("remote_"):
                                    subprocess.run(["tmux", "-L", sock_name, "kill-session", "-t", s_name], capture_output=True, env=env)
                        success, msg = True, "Killed all remote sessions"
                    except Exception as e:
                        success, msg = False, f"Failed: {e}"
                
                # --- WORKSPACE WINDOW & PANE SCROLL CONTROLS ---
                elif action in ("tmux-scroll-up", "scroll-up", "scroll_up", "scrollup", "scrollUp", "scroll-line-up", "scroll-page-up"):
                    success, msg = smart_tmux_scroll(action, socket_name=sock_name, target_override=target_pane)
                elif action in ("tmux-scroll-down", "scroll-down", "scroll_down", "scrolldown", "scrollDown", "scroll-line-down", "scroll-page-down"):
                    success, msg = smart_tmux_scroll(action, socket_name=sock_name, target_override=target_pane)
                elif action in ("tmux-scroll-cancel", "scroll-cancel", "scroll_cancel", "scrollCancel", "exit-copy-mode"):
                    sock = None if (not sock_name or sock_name == "default") else sock_name
                    prefix = tmux_prefix_for(sock_name)
                    env = clean_tmux_env()
                    t_args = ["-t", target_pane] if target_pane else []
                    try:
                        res = subprocess.run(prefix + ["display-message"] + t_args + ["-p", "#{pane_in_mode}"], capture_output=True, text=True, timeout=1, env=env)
                        if res.returncode == 0 and res.stdout.strip() == "1":
                            send_tmux_cmd(["send-keys"] + t_args + ["-X", "cancel"], socket_name=sock_name)
                    except Exception:
                        pass
                    send_tmux_cmd(["refresh-client"], socket_name=sock_name)
                    success, msg = True, "Exit copy mode / scroll cancelled"
                elif action in ("tmux-scroll-bottom", "scroll-bottom", "scroll_bottom", "scrollBottom"):
                    t_args = ["-t", target_pane] if target_pane else []
                    send_tmux_cmd(["send-keys"] + t_args + ["-X", "history-bottom"], socket_name=sock_name)
                    send_tmux_cmd(["send-keys"] + t_args + ["-X", "cancel"], socket_name=sock_name)
                    send_tmux_cmd(["refresh-client"], socket_name=sock_name)
                    success, msg = True, "Scrolled to bottom"
                elif action == "tmux-new-window":
                    success, msg = send_tmux_cmd(["new-window", "-t", target_sess], socket_name=sock_name)
                elif action == "tmux-split-h":
                    split_target = target_pane if (target_pane and ":" in target_pane) else None
                    if split_target:
                        success, msg = send_tmux_cmd(["split-window", "-t", split_target, "-h"], socket_name=sock_name)
                    else:
                        success, msg = send_tmux_cmd(["split-window", "-h"], socket_name=sock_name)
                    if not success:
                        success, msg = send_tmux_cmd(["split-window", "-f", "-h"], socket_name=sock_name)
                    if not success:
                        success, msg = send_tmux_cmd(["new-window"], socket_name=sock_name)
                elif action == "tmux-split-v":
                    split_target = target_pane if (target_pane and ":" in target_pane) else None
                    if split_target:
                        success, msg = send_tmux_cmd(["split-window", "-t", split_target, "-v"], socket_name=sock_name)
                    else:
                        success, msg = send_tmux_cmd(["split-window", "-v"], socket_name=sock_name)
                    if not success:
                        success, msg = send_tmux_cmd(["split-window", "-f", "-v"], socket_name=sock_name)
                    if not success:
                        success, msg = send_tmux_cmd(["new-window"], socket_name=sock_name)
                elif action in ("tmux-next-session", "tmux-prev-session"):
                    env = clean_tmux_env()
                    prefix = tmux_prefix_for(sock_name)
                    res_sess = subprocess.run(prefix + ["list-sessions", "-F", "#{session_name}"], capture_output=True, text=True, env=env)
                    sessions = [s.strip() for s in res_sess.stdout.strip().splitlines() if s.strip()] if (res_sess.returncode == 0 and res_sess.stdout) else []
                    
                    if not sessions:
                        sessions = ["main"]
                    
                    res_tuple = get_ttyd_client_info(socket_name=sock_name)
                    c_name, cur_sess, ttyd_sock = res_tuple[0], res_tuple[2], res_tuple[4]
                    if not cur_sess:
                        cur_sess = sessions[0]

                    cur_idx = sessions.index(cur_sess) if cur_sess in sessions else 0
                    new_idx = (cur_idx + 1) % len(sessions) if action == "tmux-next-session" else (cur_idx - 1) % len(sessions)
                    target_session = sessions[new_idx]

                    attach_ttyd_to_target(node_name=target_node or "local", sock_name=sock_name, sess_name=target_session)
                    success, msg = True, target_session
                elif action in ("tmux-switch-socket", "tmux-next-socket", "tmux-prev-socket"):
                    nodes_resp = handle_api_node_sockets(target_node=target_node or None)
                    nodes_list = nodes_resp.get("nodes", [])
                    node_obj = None
                    if target_node and not _is_local_node_name(target_node):
                        node_obj = next((n for n in nodes_list if (n.get("hostname") or "").lower() == target_node.lower()), None)
                    else:
                        node_obj = next((n for n in nodes_list if n.get("is_self")), None)
                    sock_objs = (node_obj or {}).get("sockets", [])
                    sock_names = [s.get("socket_name") for s in sock_objs if s.get("socket_name")] or ["default"]
                    if action == "tmux-switch-socket":
                        next_sock = sock_name if sock_name in sock_names else sock_names[0]
                    else:
                        cur_idx = sock_names.index(sock_name) if sock_name in sock_names else 0
                        next_idx = (cur_idx + 1) % len(sock_names) if action == "tmux-next-socket" else (cur_idx - 1) % len(sock_names)
                        next_sock = sock_names[next_idx]
                    matched_sock = next((s for s in sock_objs if s.get("socket_name") == next_sock), {})
                    sess_list = matched_sock.get("sessions") or []
                    chosen_sess = data.get("session") or (sess_list[0].get("name") if sess_list else "main")
                    success, msg = attach_ttyd_to_target(node_name=target_node or "local", sock_name=next_sock, sess_name=chosen_sess)
                elif action == "tmux-switch-session":
                    target_sess = data.get("session") or data.get("session_name") or "main"
                    win_id = data.get("window_id")
                    pane_id = data.get("pane_id")
                    success, msg = attach_ttyd_to_target(
                        node_name=target_node or "local",
                        sock_name=sock_name,
                        sess_name=target_sess,
                        win_id=win_id,
                        pane_id=pane_id,
                    )
                elif action == "tmux-new-session":
                    new_sess_name = data.get("session") or data.get("session_name") or "new_session"
                    prefix = ["tmux", "-L", sock_name] if sock_name else ["tmux"]
                    res = subprocess.run(prefix + ["new-session", "-d", "-s", new_sess_name], capture_output=True, text=True)
                    success = res.returncode == 0
                    msg = f"Session '{new_sess_name}' created" if success else (res.stderr.strip() or "Failed to create session")
                elif action == "tmux-kill-session":
                    kill_sess = data.get("session") or data.get("session_name")
                    if kill_sess:
                        prefix = ["tmux", "-L", sock_name] if sock_name else ["tmux"]
                        res = subprocess.run(prefix + ["kill-session", "-t", kill_sess], capture_output=True, text=True)
                        success = res.returncode == 0
                        msg = f"Killed session '{kill_sess}'"
                elif action == "tmux-flash-sysinfo":
                    def flash_sys_status():
                        try:
                            send_tmux_cmd(["set", "-g", "status", "2"], socket_name=sock_name)
                            time.sleep(3.5)
                            send_tmux_cmd(["set", "-g", "status", "on"], socket_name=sock_name)
                        except Exception: pass
                    threading.Thread(target=flash_sys_status, daemon=True).start()
                    success, msg = True, "Flashed system info status bar for 3.5s"
                elif action == "tmux-rename-session":
                    old_sess = data.get("old_session") or data.get("session")
                    new_sess = data.get("new_session")
                    if old_sess and new_sess:
                        prefix = ["tmux", "-L", sock_name] if sock_name else ["tmux"]
                        res = subprocess.run(prefix + ["rename-session", "-t", old_sess, new_sess], capture_output=True, text=True)
                        success = res.returncode == 0
                        msg = f"Renamed session '{old_sess}' to '{new_sess}'"
                elif action in ("tmux-next-window", "tmux-prev-window", "tmux-next-global", "tmux-prev-global"):
                    prefix = ["tmux", "-L", sock_name] if sock_name else ["tmux"]
                    current_active = get_active_tmux_target(socket_name=sock_name)
                    current_sess = current_active.split(":")[0] if (current_active and ":" in current_active) else "main"
                    current_win = current_active.split(".")[0] if (current_active and "." in current_active) else current_active
                    
                    res = subprocess.run(prefix + ["list-windows", "-t", current_sess, "-F", "#{session_name}:#{window_index}"], capture_output=True, text=True)
                    if res.returncode == 0 and res.stdout.strip():
                        lines = [l.strip() for l in res.stdout.strip().splitlines() if l.strip()]
                        active_idx = 0
                        for idx, win_id in enumerate(lines):
                            if win_id == current_win:
                                active_idx = idx
                                break
                        
                        if len(lines) > 0:
                            target_idx = (active_idx + 1) % len(lines) if "next" in action else (active_idx - 1) % len(lines)
                            target_win = lines[target_idx]
                            success, msg = send_tmux_cmd(["select-window", "-t", target_win], socket_name=sock_name)
                        else:
                            success, msg = send_tmux_cmd(["next-window" if "next" in action else "previous-window", "-t", current_sess], socket_name=sock_name)
                    else:
                        success, msg = send_tmux_cmd(["next-window" if "next" in action else "previous-window", "-t", current_sess], socket_name=sock_name)
                elif action == "tmux-kill-pane":
                    sock = None if (not sock_name or sock_name == "default") else sock_name
                    prefix = tmux_prefix_for(sock_name)
                    env = clean_tmux_env()
                    res = subprocess.run(prefix + ["kill-pane"], capture_output=True, text=True, env=env)
                    success = res.returncode == 0
                    msg = res.stderr.strip() or res.stdout.strip() or "Killed active pane"
                elif action == "tmux-next-pane":
                    success, msg = send_tmux_cmd(["select-pane", "-t", ":.+"], socket_name=sock_name)
                elif action == "tmux-prev-pane":
                    success, msg = send_tmux_cmd(["select-pane", "-t", ":.-"], socket_name=sock_name)
                elif action == "tmux-last-window":
                    success, msg = send_tmux_cmd(["last-window"], socket_name=sock_name)
                
                # --- TMUX QUICK COMMAND & PANE PRESET ACTIONS ---
                elif action == "tmux-ls":
                    success, msg = send_tmux_cmd(["display-popup", "-E", "-b", "rounded", "-w", "85%", "-h", "75%", "bash -c 'tmux ls 2>&1; read -p \"Press Enter to close...\"'"], socket_name=sock_name)
                elif action == "tmux-attach":
                    success, msg = send_tmux_cmd(["send-keys", "tmux attach", "C-m"], socket_name=sock_name)
                elif action == "tmux-zoom":
                    success, msg = send_tmux_cmd(["resize-pane", "-Z"], socket_name=sock_name)
                elif action == "tmux-resize-u":
                    success, msg = send_tmux_cmd(["resize-pane", "-U", "3"], socket_name=sock_name)
                elif action == "tmux-resize-d":
                    success, msg = send_tmux_cmd(["resize-pane", "-D", "3"], socket_name=sock_name)
                elif action == "tmux-resize-l":
                    success, msg = send_tmux_cmd(["resize-pane", "-L", "5"], socket_name=sock_name)
                elif action == "tmux-resize-r":
                    success, msg = send_tmux_cmd(["resize-pane", "-R", "5"], socket_name=sock_name)
                elif action == "tmux-sync-panes":
                    success, msg = send_tmux_cmd(["set-window-option", "synchronize-panes"], socket_name=sock_name)
                elif action == "tmux-next-layout":
                    success, msg = send_tmux_cmd(["next-layout"], socket_name=sock_name)
                elif action == "tmux-swap-u":
                    success, msg = send_tmux_cmd(["swap-pane", "-U"], socket_name=sock_name)
                elif action == "tmux-swap-d":
                    success, msg = send_tmux_cmd(["swap-pane", "-D"], socket_name=sock_name)
                elif action == "tmux-break-pane":
                    success, msg = send_tmux_cmd(["break-pane"], socket_name=sock_name)
                elif action == "tmux-display-panes":
                    success, msg = send_tmux_cmd(["display-panes"], socket_name=sock_name)
                elif action == "tmux-reload-config":
                    success, msg = send_tmux_cmd(["send-keys", "tmux source-file ~/.tmux.conf", "C-m"], socket_name=sock_name)
                elif action == "tmux-choose-session":
                    success, msg = send_tmux_cmd(["choose-session"], socket_name=sock_name)
                elif action == "tmux-choose-window":
                    success, msg = send_tmux_cmd(["choose-window"], socket_name=sock_name)
                elif action == "tmux-rename-window":
                    success, msg = send_tmux_cmd(["command-prompt", "-I", "#W", "rename-window '%%'"], socket_name=sock_name)
                elif action == "tmux-rename-session":
                    success, msg = send_tmux_cmd(["command-prompt", "-I", "#S", "rename-session '%%'"], socket_name=sock_name)
                elif action == "tmux-detach":
                    success, msg = send_tmux_cmd(["detach-client"], socket_name=sock_name)

                # --- QUICK TERMINAL KEYS ACTIONS ---
                elif action == "key-ctrl-c":
                    success, msg = send_tmux_cmd(["send-keys", "C-c"], socket_name=sock_name)
                elif action == "key-ctrl-u":
                    success, msg = send_tmux_cmd(["send-keys", "C-u"], socket_name=sock_name)
                elif action == "key-ctrl-d":
                    success, msg = send_tmux_cmd(["send-keys", "C-d"], socket_name=sock_name)
                elif action == "key-ctrl-l":
                    success, msg = send_tmux_cmd(["send-keys", "C-l"], socket_name=sock_name)
                elif action == "key-esc":
                    success, msg = send_tmux_cmd(["send-keys", "Escape"], socket_name=sock_name)
                elif action == "key-up":
                    success, msg = send_tmux_cmd(["send-keys", "Up"], socket_name=sock_name)
                elif action == "key-down":
                    success, msg = send_tmux_cmd(["send-keys", "Down"], socket_name=sock_name)
                elif action == "key-left":
                    success, msg = send_tmux_cmd(["send-keys", "Left"], socket_name=sock_name)
                elif action == "key-right":
                    success, msg = send_tmux_cmd(["send-keys", "Right"], socket_name=sock_name)
                elif action == "key-enter":
                    success, msg = send_tmux_cmd(["send-keys", "Enter"], socket_name=sock_name)
                elif action == "key-tab":
                    success, msg = send_tmux_cmd(["send-keys", "Tab"], socket_name=sock_name)
                
                # --- DICTATION FIELD & DIRECT COMMAND EXECUTION ---
                elif action in ("send-text", "insert-text", "paste-text"):
                    text_to_send = data.get("text") or data.get("cmd") or ""
                    if text_to_send:
                        success, msg = send_tmux_cmd(["send-keys", "-l", text_to_send], socket_name=sock_name)
                    else:
                        success, msg = False, "No text provided"
                elif action.startswith("cmd:"):
                    raw_cmd = action[4:]
                    if raw_cmd.startswith("tmux "):
                        parts = raw_cmd.split()[1:]
                        if parts and parts[0] == "select-window" and "-t" in parts:
                            t_idx = parts.index("-t")
                            if t_idx + 1 < len(parts):
                                target_win = parts[t_idx + 1]
                                if ":" in target_win:
                                    sess_part = target_win.split(":")[0]
                                    res_tuple = get_ttyd_client_info(socket_name=sock_name)
                                    c_name, ttyd_sock = res_tuple[0], res_tuple[4]
                                    if c_name:
                                        ttyd_sock_norm = normalize_sock_name(ttyd_sock)
                                        ttyd_prefix = ["tmux", "-L", ttyd_sock_norm] if ttyd_sock_norm else ["tmux"]
                                        subprocess.run(ttyd_prefix + ["switch-client", "-c", c_name, "-t", sess_part], capture_output=True, text=True, env=clean_tmux_env())
                        success, msg = send_tmux_cmd(parts, socket_name=sock_name)
                    else:
                        has_tab = raw_cmd.endswith("\t")
                        clean_cmd = sanitize_dictation_text(raw_cmd)

                        if clean_cmd and has_tab:
                            send_tmux_cmd(["send-keys", "-l", clean_cmd], socket_name=sock_name)
                            success, msg = send_tmux_cmd(["send-keys", "Tab"], socket_name=sock_name)
                        elif clean_cmd:
                            send_tmux_cmd(["send-keys", "-l", clean_cmd], socket_name=sock_name)
                            success, msg = send_tmux_cmd(["send-keys", "C-m"], socket_name=sock_name)
                        elif has_tab:
                            success, msg = send_tmux_cmd(["send-keys", "Tab"], socket_name=sock_name)

                resp = {
                    "success": success, 
                    "message": msg,
                    "status": "ok" if success else "error",
                    "msg": msg
                }
            except Exception as e:
                resp = {
                    "success": False, 
                    "message": str(e),
                    "status": "error",
                    "msg": str(e)
                }

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(resp).encode('utf-8'))
        else:
            self.send_error(404, "Not Found")

    def log_message(self, format, *args):
        return

def init_tmux_custom_keybindings():
    try:

        subprocess.run(["tmux", "unbind-key", "-n", "DoubleClick1Pane"], capture_output=True)
        subprocess.run(["tmux", "bind-key", "-n", "DoubleClick1Pane", "select-pane", "-t", "=", "\\;", "send-keys", "-M"], capture_output=True)
        subprocess.run(["tmux", "bind-key", "-n", "S-DoubleClick1Pane", "resize-pane", "-Z"], capture_output=True)
        subprocess.run(["tmux", "unbind-key", "-T", "copy-mode", "g"], capture_output=True)
        subprocess.run(["tmux", "unbind-key", "-T", "copy-mode", "C-g"], capture_output=True)
        subprocess.run(["tmux", "unbind-key", "-T", "copy-mode-vi", "g"], capture_output=True)
        subprocess.run(["tmux", "unbind-key", "-T", "copy-mode-vi", "C-g"], capture_output=True)
        subprocess.run(["tmux", "unbind-key", "-T", "copy-mode-vi", "G"], capture_output=True)
        subprocess.run(["tmux", "set-option", "-g", "window-size", "latest"], capture_output=True)
        subprocess.run(["tmux", "set-option", "-g", "aggressive-resize", "on"], capture_output=True)
    except Exception:
        pass

def main():
    parser = argparse.ArgumentParser(description="SysControl PWA Server")
    parser.add_argument("--host", default=None, help="Host to bind to (e.g. 127.0.0.1)")
    parser.add_argument("--password", default=None, help="Enable Basic Authentication with this password")
    parser.add_argument("--allowed-ips", default=None, help="Comma-separated list of allowed IPs or wildcards")
    parser.add_argument("--auto-disconnect-nodes", action="store_true", help="Auto kill previous remote sessions when switching nodes")
    args = parser.parse_args()
    
    host = args.host or os.environ.get("PWA_HOST", "0.0.0.0")
    password = args.password or os.environ.get("PWA_PASSWORD")
    allowed_ips_str = args.allowed_ips or os.environ.get("PWA_ALLOWED_IPS")
    auto_disconnect = args.auto_disconnect_nodes or os.environ.get("PWA_AUTO_DISCONNECT") == "1"

    init_tmux_custom_keybindings()
    start_mesh_node_scanner()
    ThreadedHTTPServer.allow_reuse_address = True
    httpd = ThreadedHTTPServer((host, PORT), PWARequestHandler)
    httpd.auth_password = password
    httpd.auto_disconnect_nodes = auto_disconnect
    httpd.allowed_ips = [x.strip() for x in allowed_ips_str.split(",")] if allowed_ips_str else None
    print(f"Single-Layer PWA Server listening on {host}:{PORT}...")
    if password:
        print("Basic Authentication is ENABLED.")
    if httpd.allowed_ips:
        print(f"IP Whitelisting is ENABLED. Allowed patterns: {httpd.allowed_ips}")
    httpd.serve_forever()

if __name__ == "__main__":
    main()
