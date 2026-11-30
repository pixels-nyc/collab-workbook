#!/usr/bin/env python3
"""
Decentralized Mobile-First OS Dashboard Server
Integrates source code & API logic from ~/super/pwa/app.py and audio-patchbay/webrtc_portal.py
Listens on port 7690, serves mobile PWA assets, manages PipeWire audio patchbay,
discovers Tailscale/NetBird mesh computer nodes, triggers Waypipe app streams,
manages device pairing & QR onboarding (/setup), and tunnels WebSocket (/ws) to ttyd (7682).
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
import subprocess
import threading
import time
import urllib.request
import urllib.parse
import ssl

PORT = 7690
TTYD_HOST = "127.0.0.1"
TTYD_PORT = 7682
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DRAFTS_FILE = os.path.join(BASE_DIR, "drafts_history.json")
REGISTERED_DEVICES_FILE = os.path.join(BASE_DIR, "registered_devices.json")

NODE_CACHE = []
NODE_CACHE_LOCK = threading.Lock()

class DummyFile:
    def write(self, *args, **kwargs): pass
    def flush(self, *args, **kwargs): pass
    def close(self, *args, **kwargs): pass

def proxy_websocket(client_socket, request_handler, target_host="127.0.0.1", target_port=8090):
    with open("/tmp/proxy_debug.log", "a") as f_log:
        f_log.write(f"[WS PROXY] Start proxy for path: {request_handler.path}\n")
        f_log.flush()
        try:
            request_handler.close_connection = True
            try:
                request_handler.wfile.flush()
            except Exception:
                pass

            client_socket.settimeout(None)
            raw_sock = socket.create_connection((target_host, target_port), timeout=5)
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            target_sock = ctx.wrap_socket(raw_sock, server_hostname=target_host)
            target_sock.settimeout(None)

            req_lines = [f"{request_handler.command} {request_handler.path} HTTP/1.1"]
            for k, v in request_handler.headers.items():
                if k.lower() != "host":
                    req_lines.append(f"{k}: {v}")
            req_lines.append(f"Host: {target_host}:{target_port}")
            req_lines.append("")
            req_lines.append("")
            target_sock.sendall("\r\n".join(req_lines).encode("utf-8"))
            f_log.write("[WS PROXY] Sent handshake to target_sock\n")
            f_log.flush()

            def pipe(src, dst, name):
                try:
                    while True:
                        data = src.recv(16384)
                        if not data:
                            with open("/tmp/proxy_debug.log", "a") as f:
                                f.write(f"[WS PROXY {name}] EOF received\n")
                            break
                        dst.sendall(data)
                except Exception as e:
                    with open("/tmp/proxy_debug.log", "a") as f:
                        f.write(f"[WS PROXY {name}] Error: {e}\n")

            t1 = threading.Thread(target=pipe, args=(client_socket, target_sock, "c2t"), daemon=True)
            t2 = threading.Thread(target=pipe, args=(target_sock, client_socket, "t2c"), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        except Exception as e:
            f_log.write(f"[WS PROXY] EXCEPTION: {e}\n")
            f_log.flush()
        finally:
            request_handler.wfile = DummyFile()
            request_handler.rfile = DummyFile()

class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True

def get_primary_host_ip():
    """Dynamically determine primary host IP (Tailscale IP, NetBird IP, or localhost fallback)."""
    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            self_ips = data.get("Self", {}).get("TailscaleIPs")
            if self_ips and len(self_ips) > 0:
                return self_ips[0]
    except Exception:
        pass

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

def scan_mesh_nodes():
    """Scan Tailscale and NetBird mesh network nodes."""
    nodes = []
    seen_ips = set()
    self_ip = get_primary_host_ip()

    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            peers = data.get("Peer", {})
            self_node = data.get("Self", {})

            if self_node:
                s_ips = self_node.get("TailscaleIPs", [self_ip])
                s_ip = s_ips[0] if s_ips else self_ip
                seen_ips.add(s_ip)
                nodes.append({
                    "hostname": self_node.get("HostName", socket.gethostname()),
                    "ip": s_ip,
                    "os": self_node.get("OS", "linux"),
                    "online": True,
                    "is_self": True,
                    "mesh": "tailscale"
                })

            for p_key, p_info in peers.items():
                p_ips = p_info.get("TailscaleIPs", [])
                p_ip = p_ips[0] if p_ips else None
                if p_ip and p_ip not in seen_ips:
                    seen_ips.add(p_ip)
                    nodes.append({
                        "hostname": p_info.get("HostName", "Unknown"),
                        "ip": p_ip,
                        "os": p_info.get("OS", "linux"),
                        "online": p_info.get("Online", False),
                        "is_self": False,
                        "mesh": "tailscale"
                    })
    except Exception:
        pass

    if not nodes:
        nodes.append({
            "hostname": socket.gethostname(),
            "ip": self_ip,
            "os": "linux",
            "online": True,
            "is_self": True,
            "mesh": "local"
        })

    with NODE_CACHE_LOCK:
        global NODE_CACHE
        NODE_CACHE = nodes
    return nodes

def start_mesh_node_scanner():
    def _loop():
        while True:
            try:
                scan_mesh_nodes()
            except Exception:
                pass
            time.sleep(15)
    t = threading.Thread(target=_loop, daemon=True)
    t.start()

def load_json_file(filepath, default_data):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return default_data

def save_json_file(filepath, data):
    try:
        with open(filepath, "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass

def handle_api_sysinfo():
    """Gather hardware telemetry metrics."""
    cpu_pct, mem_pct, mem_total_gb, temp_c, brightness_pct = 0.0, 0.0, 16.0, 45.0, 100
    try:
        res = subprocess.run(["top", "-bn1"], capture_output=True, text=True, timeout=2)
        for line in res.stdout.splitlines():
            if "%Cpu" in line or "Cpu(s):" in line:
                m = re.search(r'(\d+\.\d+)\s*us', line)
                if m: cpu_pct = float(m.group(1))
    except Exception:
        pass

    try:
        res = subprocess.run(["free", "-m"], capture_output=True, text=True, timeout=2)
        lines = res.stdout.splitlines()
        if len(lines) >= 2:
            parts = lines[1].split()
            if len(parts) >= 3:
                total_mb = float(parts[1])
                used_mb = float(parts[2])
                mem_pct = round((used_mb / total_mb) * 100.0, 1)
                mem_total_gb = round(total_mb / 1024.0, 1)
    except Exception:
        pass

    try:
        if os.path.exists("/sys/class/thermal/thermal_zone0/temp"):
            with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
                temp_c = round(float(f.read().strip()) / 1000.0, 1)
    except Exception:
        pass

    return {
        "cpu_pct": cpu_pct,
        "mem_pct": mem_pct,
        "mem_total_gb": mem_total_gb,
        "temp_c": temp_c,
        "brightness_pct": brightness_pct
    }

WAYPIPE_SESSIONS = {}

def handle_api_waypipe_launch(host, command, width=1024, height=768):
    """Launch remote/local GUI application via isolated virtual display portal."""
    if not command:
        return {"status": "error", "error": "Command is required"}
    try:
        req = urllib.request.Request(
            "https://127.0.0.1:8090/api/gui/start",
            data=json.dumps({"command": command, "width": width, "height": height, "node_id": host or "local"}).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, context=ctx, timeout=15) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            if res_data.get("status") == "success":
                display_id = res_data.get("display", 100)
                sid = f"gui_{display_id}"
                WAYPIPE_SESSIONS[sid] = {
                    "id": sid,
                    "host": host or "localhost",
                    "command": command,
                    "pid": display_id,
                    "token": res_data.get("token", ""),
                    "started_at": datetime.now().isoformat()
                }
                return {"status": "ok", "session_id": sid, "host": host, "command": command, "pid": display_id, "token": res_data.get("token", "")}
    except Exception as e:
        print(f"[ERROR] GUI start failed: {e}", flush=True)
        return {"status": "error", "error": f"GUI start failed: {e}"}

def handle_api_waypipe_sessions():
    try:
        req = urllib.request.Request("https://127.0.0.1:8090/api/gui/sessions")
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, context=ctx, timeout=3) as response:
            res_data = json.loads(response.read().decode("utf-8"))
            active_displays = [s.get("display") for s in res_data.get("sessions", [])]
    except Exception:
        active_displays = []

    active = []
    for sid, info in list(WAYPIPE_SESSIONS.items()):
        if info["pid"] in active_displays:
            active.append(info)
        else:
            WAYPIPE_SESSIONS.pop(sid, None)
    return {"status": "ok", "sessions": active}

def handle_api_waypipe_stop(session_id):
    info = WAYPIPE_SESSIONS.pop(session_id, None)
    display_id = None
    if info:
        display_id = info.get("pid")
    elif session_id:
        try:
            display_id = int(str(session_id).replace("gui_", "").replace("wp_", ""))
        except Exception:
            pass

    if display_id is not None:
        try:
            req = urllib.request.Request(
                "https://127.0.0.1:8090/api/gui/stop",
                data=json.dumps({"display": display_id}).encode("utf-8"),
                headers={"Content-Type": "application/json"}
            )
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with urllib.request.urlopen(req, context=ctx, timeout=3) as response:
                pass
        except Exception:
            pass
        return {"status": "ok", "session_id": session_id}

    for sid in list(WAYPIPE_SESSIONS.keys()):
        handle_api_waypipe_stop(sid)
    return {"status": "ok", "session_id": session_id}

def handle_api_waypipe_resize(display_id, width, height):
    try:
        req = urllib.request.Request(
            "https://127.0.0.1:8090/api/gui/resize",
            data=json.dumps({"display": display_id, "width": width, "height": height}).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with urllib.request.urlopen(req, context=ctx, timeout=3) as response:
            pass
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "error": str(e)}

def handle_api_audio_matrix():
    """Gather PipeWire audio sinks, sources, and active pw-link connections."""
    res = subprocess.run("wpctl status", shell=True, capture_output=True, text=True)
    out = res.stdout
    sinks, sources = [], []
    current_section = None

    for raw_line in out.splitlines():
        line = raw_line.translate(str.maketrans("", "", "│├└─")).strip()
        if "Sinks:" in line:
            current_section = "sinks"
            continue
        elif "Sources:" in line:
            current_section = "sources"
            continue
        elif any(k in line for k in ["Filters:", "Streams:", "Settings:", "Devices:"]):
            current_section = None
            continue

        if current_section in ("sinks", "sources") and line and "." in line:
            is_default = "*" in line
            cleaned = line.replace("*", "").strip()
            parts = cleaned.split(".", 1)
            if len(parts) == 2 and parts[0].strip().isdigit():
                node_id = int(parts[0].strip())
                name_and_vol = parts[1].strip()
                vol = 1.0
                if "[vol:" in name_and_vol:
                    vol_str = name_and_vol.split("[vol:")[1].replace("]", "").strip()
                    try: vol = float(vol_str)
                    except ValueError: vol = 1.0
                    node_name = name_and_vol.split("[vol:")[0].strip()
                else:
                    node_name = name_and_vol

                item = {"id": node_id, "name": node_name, "is_default": is_default, "volume": vol}
                if current_section == "sinks": sinks.append(item)
                else: sources.append(item)

    links = []
    try:
        pw_res = subprocess.run("pw-link -l", shell=True, capture_output=True, text=True)
        current_port = None
        for line in pw_res.stdout.splitlines():
            if not line: continue
            if line.startswith("  |-> "):
                target = line.replace("  |-> ", "").strip()
                if current_port: links.append({"out": current_port, "in": target})
            elif line.startswith("  |<- "):
                source = line.replace("  |<- ", "").strip()
                if current_port: links.append({"out": source, "in": current_port})
            else:
                current_port = line.strip()
    except Exception:
        pass

    return {"sinks": sinks, "sources": sources, "links": links}

def proxy_raw_tcp(client_sock, raw_head=b"", target_port=TTYD_PORT, use_ssl=False):
    """Tunnel WebSocket (/ws) directly to ttyd (7682) or webrtc_portal (8090)."""
    try:
        raw_s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        raw_s.connect((TTYD_HOST, target_port))
        if use_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            s = ctx.wrap_socket(raw_s, server_hostname=TTYD_HOST)
        else:
            s = raw_s
        s.settimeout(None)
        client_sock.settimeout(None)
        if raw_head:
            s.sendall(raw_head)
        
        def pipe(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except Exception:
                pass

        t1 = threading.Thread(target=pipe, args=(client_sock, s), daemon=True)
        t2 = threading.Thread(target=pipe, args=(s, client_sock), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except Exception as e:
        print(f"[ERROR] proxy_raw_tcp failed: {e}", flush=True)

class DashboardHTTPRequestHandler(http.server.BaseHTTPRequestHandler):
    def handle_one_request(self):
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if not self.raw_requestline:
                self.close_connection = True
                return
            if not self.parse_request():
                return

            upgrade_hdr = self.headers.get('Upgrade', '').lower()
            if upgrade_hdr == 'websocket' or self.path.startswith(('/ws', '/token', '/ttyd', '/auth_token')):
                header_data = self.raw_requestline
                for k, v in self.headers.items():
                    header_data += f"{k}: {v}\r\n".encode('latin-1')
                header_data += b"\r\n"

                if self.path.startswith(('/ws/guac', '/ws/tmux', '/ws/portal', '/ws/obsidian_ipc')):
                    proxy_raw_tcp(self.connection, raw_head=header_data, target_port=8090, use_ssl=True)
                else:
                    proxy_raw_tcp(self.connection, raw_head=header_data, target_port=TTYD_PORT, use_ssl=False)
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
            self.close_connection = True

    def do_GET(self):
        req_path = self.path.split('?')[0].rstrip('/')
        if not req_path:
            req_path = "/"

        # Device Pairing Setup Onboarding Page
        if req_path in ("/setup", "/register"):
            host_ip = get_primary_host_ip()
            qr_data_url = f"http://{host_ip}:{PORT}/"
            html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Decentralized Mesh Pairing Onboarding</title>
    <style>
        body {{ background:#090d16; color:#f8fafc; font-family:-apple-system, sans-serif; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:20px; }}
        .card {{ background:rgba(15,23,42,0.95); border:1px solid #38bdf8; border-radius:16px; padding:24px; max-width:420px; text-align:center; box-shadow:0 0 32px rgba(56,189,248,0.2); }}
        h2 {{ color:#38bdf8; margin-top:0; }}
        .qr-box {{ background:#fff; padding:16px; border-radius:12px; display:inline-block; margin:16px 0; }}
        .btn {{ background:linear-gradient(135deg, #38bdf8, #818cf8); border:none; color:#090d16; font-weight:700; padding:12px 24px; border-radius:8px; cursor:pointer; width:100%; font-size:1rem; margin-top:12px; }}
        input {{ width:100%; background:#090d16; border:1px solid #38bdf8; color:#fff; padding:10px; border-radius:8px; box-sizing:border-box; margin-top:8px; }}
    </style>
</head>
<body>
    <div class="card">
        <h2>📱 Decentralized Device Pairing</h2>
        <p style="font-size:0.85rem; color:#94a3b8;">Scan this QR code from your mobile camera or secondary laptop to instantly pair with this mesh node:</p>
        <div class="qr-box">
            <img src="https://api.qrserver.com/v1/create-qr-code/?size=180x180&data={urllib.parse.quote(qr_data_url)}" alt="Pairing QR Code">
        </div>
        <p style="font-family:monospace; font-size:0.8rem; color:#38bdf8;">Node URL: {qr_data_url}</p>
        <form onsubmit="registerDevice(event)">
            <label style="font-size:0.75rem; color:#94a3b8; display:block; text-align:left; margin-top:12px;">Device Name</label>
            <input type="text" id="dev-name" placeholder="e.g. My iPhone 15, Work MacBook" required>
            <button type="submit" class="btn">🔒 Register & Access Dashboard</button>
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
            if (data.status === 'ok') window.location.href = '/';
        }}
    </script>
</body>
</html>"""
            res_bytes = html.encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        # API Routes
        if req_path == "/api/sysinfo":
            data = handle_api_sysinfo()
            res_bytes = json.dumps(data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/nodes":
            with NODE_CACHE_LOCK:
                cached_nodes = list(NODE_CACHE)
            if not cached_nodes:
                cached_nodes = scan_mesh_nodes()
            res_bytes = json.dumps({"status": "ok", "nodes": cached_nodes}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/drafts":
            drafts = load_json_file(DRAFTS_FILE, [])
            res_bytes = json.dumps({"status": "ok", "drafts": drafts}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/audio-patchbay/matrix":
            data = handle_api_audio_matrix()
            res_bytes = json.dumps(data).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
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
            except Exception as e:
                res_bytes = json.dumps({"status": "error", "error": str(e)}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/waypipe/sessions":
            res = handle_api_waypipe_sessions()
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        # Static Files & Reverse Proxy to 8090
        if req_path.startswith("/ws/guac") or req_path.startswith("/ws/tmux"):
            proxy_websocket(self.connection, self, "127.0.0.1", 8090)
            return

        if req_path in ("/vnc", "/terminal", "/desktop", "/mobile") or req_path.startswith(("/static/", "/api/tmux", "/api/workspace", "/api/qrcode", "/api/gui")):
            try:
                target_url = f"https://127.0.0.1:8090{self.path}"
                req = urllib.request.Request(
                    target_url,
                    headers={k: v for k, v in self.headers.items() if k.lower() not in ['host', 'connection']}
                )
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                with urllib.request.urlopen(req, context=ctx, timeout=10) as response:
                    content = response.read()
                    self.send_response(response.status)
                    for k, v in response.headers.items():
                        if k.lower() not in ['transfer-encoding', 'content-length']:
                            self.send_header(k, v)
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return
            except urllib.error.HTTPError as e:
                content = e.read()
                self.send_response(e.code)
                for k, v in e.headers.items():
                    if k.lower() not in ['transfer-encoding', 'content-length']:
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            except Exception as e:
                print(f"[PROXY ERROR do_GET] {req_path}: {type(e).__name__} - {e}", flush=True)
                error_msg = f"Proxy error: {str(e)}"
                res_bytes = json.dumps({"error": "Bad Gateway", "message": error_msg}).encode('utf-8')
                self.send_response(502)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
                return

        if req_path in ("/", "/index.html"):
            file_path = os.path.join(BASE_DIR, "index.html")
        else:
            file_path = os.path.join(BASE_DIR, req_path.lstrip("/"))

        if os.path.exists(file_path) and not os.path.isdir(file_path):
            ext = os.path.splitext(file_path)[1]
            content_types = {
                ".html": "text/html; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8"
            }
            c_type = content_types.get(ext, "text/plain")
            with open(file_path, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", c_type)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        res_bytes = json.dumps({"error": "Not Found", "path": req_path}).encode('utf-8')
        self.send_response(404)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(res_bytes)))
        self.end_headers()
        self.wfile.write(res_bytes)

    def do_POST(self):
        req_path = self.path.split('?')[0].rstrip('/')

        if req_path == "/api/drafts":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            try:
                data = json.loads(body.decode('utf-8'))
                drafts = load_json_file(DRAFTS_FILE, [])
                drafts.insert(0, {"command": data.get("command"), "time": datetime.now().isoformat()})
                save_json_file(DRAFTS_FILE, drafts[:50])
                res_bytes = json.dumps({"status": "ok"}).encode('utf-8')
            except Exception as e:
                res_bytes = json.dumps({"status": "error", "error": str(e)}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/register-device":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            data = json.loads(body.decode('utf-8'))
            dev_name = data.get("device_name", "Unknown Device")
            devices = load_json_file(REGISTERED_DEVICES_FILE, [])
            devices.append({"name": dev_name, "registered_at": datetime.now().isoformat()})
            save_json_file(REGISTERED_DEVICES_FILE, devices)
            res_bytes = json.dumps({"status": "ok", "device_name": dev_name}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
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
                command = data.get("command")
                width = int(data.get("width", 1024))
                height = int(data.get("height", 768))
                res = handle_api_waypipe_launch(host, command, width, height)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/waypipe/stop":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                sid = data.get("session_id")
                res = handle_api_waypipe_stop(sid)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/waypipe/resize":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length) if content_length > 0 else b"{}"
            try:
                data = json.loads(body.decode('utf-8')) if body else {}
                display = data.get("display", 100)
                width = data.get("width", 1024)
                height = data.get("height", 768)
                res = handle_api_waypipe_resize(display, width, height)
            except Exception as e:
                res = {"status": "error", "error": str(e)}
            res_bytes = json.dumps(res).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/audio-patchbay/volume":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            data = json.loads(body.decode('utf-8'))
            node_id = data.get("node_id")
            vol = data.get("volume", 1.0)
            subprocess.run(f"wpctl set-volume {node_id} {vol}", shell=True)
            res_bytes = json.dumps({"status": "ok"}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/audio-patchbay/mute":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            data = json.loads(body.decode('utf-8'))
            node_id = data.get("node_id")
            mute = data.get("mute", True)
            subprocess.run(f"wpctl set-mute {node_id} {'1' if mute else '0'}", shell=True)
            res_bytes = json.dumps({"status": "ok", "muted": mute}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path == "/api/action":
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length)
            data = json.loads(body.decode('utf-8'))
            cmd = data.get("command", "")
            if cmd:
                subprocess.run(f"tmux {cmd}", shell=True)
            res_bytes = json.dumps({"status": "ok"}).encode('utf-8')
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(res_bytes)))
            self.end_headers()
            self.wfile.write(res_bytes)
            return

        if req_path.startswith(("/api/gui/", "/api/tmux/", "/api/workspace/")):
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                body = self.rfile.read(content_length) if content_length > 0 else None
                target_url = f"https://127.0.0.1:8090{self.path}"
                req = urllib.request.Request(
                    target_url,
                    data=body,
                    headers={k: v for k, v in self.headers.items() if k.lower() not in ['host', 'connection']},
                    method="POST"
                )
                ctx = ssl.create_default_context()
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                with urllib.request.urlopen(req, context=ctx, timeout=5) as response:
                    content = response.read()
                    self.send_response(response.status)
                    for k, v in response.headers.items():
                        if k.lower() not in ['transfer-encoding', 'content-length']:
                            self.send_header(k, v)
                    self.send_header("Content-Length", str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return
            except urllib.error.HTTPError as e:
                content = e.read()
                self.send_response(e.code)
                for k, v in e.headers.items():
                    if k.lower() not in ['transfer-encoding', 'content-length']:
                        self.send_header(k, v)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return
            except Exception as e:
                error_msg = f"Proxy error: {str(e)}"
                res_bytes = json.dumps({"error": "Bad Gateway", "message": error_msg}).encode('utf-8')
                self.send_response(502)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(res_bytes)))
                self.end_headers()
                self.wfile.write(res_bytes)
                return

        res_bytes = json.dumps({"error": "Route Not Found", "path": req_path}).encode('utf-8')
        self.send_response(404)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(res_bytes)))
        self.end_headers()
        self.wfile.write(res_bytes)

    def log_message(self, format, *args):
        return

def main():
    start_mesh_node_scanner()
    ThreadedHTTPServer.allow_reuse_address = True
    httpd = ThreadedHTTPServer(("0.0.0.0", PORT), DashboardHTTPRequestHandler)
    print(f"Decentralized OS Web Dashboard running on port {PORT}...")
    httpd.serve_forever()

if __name__ == "__main__":
    main()
