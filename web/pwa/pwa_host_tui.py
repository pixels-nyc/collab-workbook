"""
PWA Host Manager TUI (@tp)
Interactive TUI for PWA server status, dynamic QR code generation, 
registered smartphone management, and Tailscale multi-node orchestration.
"""

import json
import os
import socket
import subprocess
import sys
import time

from textual.app import App, ComposeResult
from textual.containers import Container, Horizontal, Vertical, ScrollableContainer, Grid
from textual.widgets import (
    Header, Footer, Static, TabbedContent, TabPane,
    DataTable, Button, Label, Log
)
from textual.screen import ModalScreen
from rich.text import Text

PWA_DIR = "/home/super/pwa"
REGISTERED_DEVICES_FILE = os.path.join(PWA_DIR, "registered_devices.json")

def get_primary_host_ip():
    """Dynamically determine the primary host IP (Tailscale IP, active LAN IP, or localhost fallback)."""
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
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            return s.getsockname()[0]
    except Exception:
        pass

    try:
        host_ip = socket.gethostbyname(socket.gethostname())
        if host_ip and not host_ip.startswith("127."):
            return host_ip
    except Exception:
        pass

    return "127.0.0.1"

def get_qr_utf8(url):
    try:
        res = subprocess.run(["qrencode", "-t", "ANSIUTF8", url], capture_output=True, text=True, timeout=3)
        return res.stdout.strip()
    except Exception as e:
        return f"Error generating QR code: {e}"

def get_tailscale_nodes():
    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=4)
        if res.returncode != 0:
            return []
        data = json.loads(res.stdout)
        nodes = []
        
        # Self node
        self_node = data.get("Self", {})
        nodes.append({
            "hostname": self_node.get("HostName", "tp"),
            "ip": (self_node.get("TailscaleIPs") or [get_primary_host_ip()])[0],
            "os": self_node.get("OS", "linux"),
            "online": True,
            "is_self": True
        })

        for peer in data.get("Peer", {}).values():
            nodes.append({
                "hostname": peer.get("HostName", "unknown"),
                "ip": (peer.get("TailscaleIPs") or ["N/A"])[0],
                "os": peer.get("OS", "unknown"),
                "online": peer.get("Online", False),
                "is_self": False
            })
        return sorted(nodes, key=lambda x: (not x["online"], x["hostname"].lower()))
    except Exception:
        return []

def get_registered_devices():
    if os.path.exists(REGISTERED_DEVICES_FILE):
        try:
            with open(REGISTERED_DEVICES_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []

CERTS_DIR = os.path.expanduser("~/.config/syscontrol/certs")

def is_self_signed_cert(cert_path):
    if not cert_path or not os.path.exists(cert_path):
        return True
    if "server.crt" in cert_path:
        return True
    try:
        res = subprocess.run(["openssl", "x509", "-in", cert_path, "-noout", "-issuer", "-subject"], capture_output=True, text=True, timeout=2)
        if res.returncode == 0:
            lines = res.stdout.strip().splitlines()
            if len(lines) >= 2 and lines[0] == lines[1]:
                return True
    except Exception:
        pass
    return False

def get_onboarding_url():
    fqdn = None
    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=3)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout)
            fqdn = data.get("Self", {}).get("DNSName", "").rstrip(".")
    except Exception: pass
    
    cert_path = os.path.join(CERTS_DIR, f"{fqdn}.crt") if fqdn else None
    if cert_path and os.path.exists(cert_path) and not is_self_signed_cert(cert_path):
        return f"https://{fqdn}:8443/register"
    return f"http://{get_primary_host_ip()}:7681/register"

class QRModalScreen(ModalScreen):
    def __init__(self, hostname, url):
        super().__init__()
        self.hostname = hostname
        self.url = url

    def compose(self) -> ComposeResult:
        qr_str = get_qr_utf8(self.url)
        qr_text = Text.from_ansi(qr_str, no_wrap=True)
        lines = qr_text.plain.splitlines()
        qr_w = len(lines[0]) if lines else 33
        
        with Container(id="qr-modal-box"):
            yield Label(f"Scan QR Code for {self.hostname}", id="qr-modal-title")
            qr_widget = Static(qr_text, id="qr-modal-code")
            qr_widget.styles.width = qr_w + 4
            yield qr_widget
            yield Label(f"URL: {self.url}", id="qr-modal-url")
            yield Button("Close (Esc)", id="btn-close-qr", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn-close-qr":
            self.app.pop_screen()

class PWAHostApp(App):
    CSS = """
    Screen {
        background: #0f172a;
        color: #f8fafc;
    }
    Header {
        background: #1e293b;
        color: #38bdf8;
    }
    Footer {
        background: #1e293b;
        color: #94a3b8;
    }
    TabbedContent, ContentSwitcher, TabPane {
        background: #0f172a;
        height: 100%;
    }
    TabPane {
        padding: 1 2;
    }
    .card {
        background: #1e293b;
        border: solid #38bdf8;
        padding: 1 2;
        margin: 1;
    }
    .card-title {
        color: #38bdf8;
        text-style: bold;
        margin-bottom: 1;
    }
    #qr-display {
        background: #090d16;
        color: #38bdf8;
        padding: 1;
        border: solid #0284c7;
        width: auto;
        height: auto;
        content-align: center middle;
    }
    #qr-box {
        width: auto;
        min-width: 45;
    }
    DataTable {
        background: #1e293b;
        border: solid #334155;
    }
    Button {
        margin-right: 1;
    }
    #qr-tab-grid {
        layout: grid;
        grid-size: 2;
        grid-columns: auto 1fr;
        grid-rows: 1fr;
        height: 100%;
    }
    #right-col {
        height: 100%;
        layout: vertical;
    }
    #qr-box {
        height: 100%;
    }
    #devices-box {
        height: 1fr;
    }
    #actions-box {
        height: auto;
    }
    #qr-modal-box {
        background: #1e293b;
        border: double #38bdf8;
        padding: 2 4;
        width: 60;
        height: 30;
        align: center middle;
    }
    #qr-modal-title {
        color: #38bdf8;
        text-style: bold;
        margin-bottom: 1;
    }
    #qr-modal-code {
        color: #38bdf8;
        margin: 1 0;
    }
    #qr-modal-url {
        color: #4ade80;
        margin-bottom: 1;
    }
    """

    TITLE = "PWA Host Manager (@tp)"
    SUB_TITLE = "QR Code Generation, Smartphone Registration & Tailnet Fleet"

    BINDINGS = [
        ("q", "quit", "Quit"),
        ("r", "refresh_all", "Refresh"),
        ("d", "switch_tab('tab-qr')", "QR & Devices"),
        ("n", "switch_tab('tab-nodes')", "Tailnet Nodes"),
        ("s", "switch_tab('tab-status')", "Services & Logs"),
        ("w", "switch_tab('tab-webrtc')", "WebRTC & Clipboard")
    ]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(initial="tab-qr", id="tabs"):
            with TabPane("QR Scan & Smartphone Registration", id="tab-qr"):
                yield from self.compose_qr_tab()
            with TabPane("Tailscale Multi-Node Selector", id="tab-nodes"):
                yield from self.compose_nodes_tab()
            with TabPane("PWA Host Services & Logs", id="tab-status"):
                yield from self.compose_status_tab()
            with TabPane("WebRTC & Clipboard Sync", id="tab-webrtc"):
                yield from self.compose_webrtc_tab()
        yield Footer()

    def compose_qr_tab(self) -> ComposeResult:
        url = get_onboarding_url()
        with Grid(id="qr-tab-grid"):
            with Container(classes="card", id="qr-box"):
                yield Label("Scan for First-Time Registration", classes="card-title")
                yield Static(id="qr-display", content="Loading QR Code...")
                yield Label(f"URL: {url}", id="qr-url-label")

            with Vertical(id="right-col"):
                with Container(classes="card col", id="devices-box"):
                    yield Label("Registered Smartphone Devices", classes="card-title")
                    yield DataTable(id="devices-table")

                with Container(classes="card", id="actions-box"):
                    yield Label("Quick PWA Host Actions", classes="card-title")
                    with Horizontal():
                        yield Button("Refresh QR Code", id="btn-refresh-qr", variant="primary")
                        yield Button("Clear Registered Devices", id="btn-clear-devices", variant="error")
                        yield Button("Restart PWA Service", id="btn-restart-pwa", variant="warning")

    def compose_nodes_tab(self) -> ComposeResult:
        with Vertical():
            with Container(classes="card"):
                yield Label("Tailscale Network Fleet Nodes", classes="card-title")
                yield Static("Select a node below to generate its QR Code or launch a new SSH window.")
                with Horizontal():
                    yield Button("Generate Node QR Code", id="btn-node-qr", variant="primary")
                    yield Button("Open SSH Window (tmux)", id="btn-node-ssh", variant="success")
                    yield Button("Refresh Nodes", id="btn-refresh-nodes", variant="default")

            with Container(classes="card"):
                yield DataTable(id="nodes-table")

    def compose_status_tab(self) -> ComposeResult:
        with Vertical():
            with Container(classes="card"):
                yield Label("Host Daemon Status", classes="card-title")
                yield Static(id="pwa-status-block", content="Checking services...")
            with Container(classes="card"):
                yield Label("PWA Web Server Journal Logs", classes="card-title")
                yield Log(id="pwa-log-widget")

    def compose_webrtc_tab(self) -> ComposeResult:
        with Vertical():
            with Container(classes="card"):
                yield Label("WebRTC Signaling Service", classes="card-title")
                yield Static(id="webrtc-status-block", content="Checking WebRTC port 8090...")
                with Horizontal():
                    yield Button("Refresh Status", id="btn-refresh-webrtc", variant="primary")
                    yield Button("Clear Uploads", id="btn-clear-clipboard", variant="error")
            with Container(classes="card"):
                yield Label("Recent Clipboard Image Uploads", classes="card-title")
                yield DataTable(id="clipboard-table")

    def on_mount(self) -> None:
        self.setup_tables()
        self.refresh_all_data()
        self.set_interval(5.0, self.refresh_all_data)

    def setup_tables(self) -> None:
        # Devices Table
        dev_table = self.query_one("#devices-table", DataTable)
        dev_table.add_columns("Device Name", "IP Address", "User Agent", "Registered At")
        dev_table.cursor_type = "row"

        # Nodes Table
        nodes_table = self.query_one("#nodes-table", DataTable)
        nodes_table.add_columns("Status", "Hostname", "Tailscale IP", "OS", "Type")
        nodes_table.cursor_type = "row"

        # Clipboard Table
        clip_table = self.query_one("#clipboard-table", DataTable)
        clip_table.add_columns("Filename", "Size", "Modified Time")
        clip_table.cursor_type = "row"

    def refresh_all_data(self) -> None:
        self.refresh_qr()
        self.refresh_devices()
        self.refresh_nodes()
        self.refresh_status()
        self.refresh_webrtc()

    def refresh_webrtc(self) -> None:
        res = subprocess.run(["ss", "-tln"], capture_output=True, text=True)
        webrtc_active = ":8090" in res.stdout
        status_str = "[green]● Active (Port 8090)[/green]" if webrtc_active else "[red]○ Inactive[/red]"
        
        self.query_one("#webrtc-status-block", Static).update(f"[b]WebRTC Portal:[/b] {status_str}")

        table = self.query_one("#clipboard-table", DataTable)
        table.clear()
        
        tmp_dir = "/tmp/clipboard_images"
        if os.path.exists(tmp_dir):
            files = []
            for f in os.listdir(tmp_dir):
                if f.endswith(".png"):
                    path = os.path.join(tmp_dir, f)
                    try:
                        st = os.stat(path)
                        files.append((f, st.st_size, st.st_mtime))
                    except Exception: pass
            
            files.sort(key=lambda x: x[2], reverse=True)
            for idx, (fname, size, mtime) in enumerate(files[:20]):
                size_str = f"{size / 1024:.1f} KB"
                time_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
                table.add_row(fname, size_str, time_str, key=f"clip-{idx}")

    def refresh_qr(self) -> None:
        url = get_onboarding_url()
        qr_str = get_qr_utf8(url)
        qr_text = Text.from_ansi(qr_str, no_wrap=True)
        
        qr_display = self.query_one("#qr-display", Static)
        qr_display.update(qr_text)
        
        lines = qr_text.plain.splitlines()
        if lines:
            qr_w = len(lines[0])
            qr_display.styles.width = qr_w + 4
            self.query_one("#qr-box").styles.min_width = qr_w + 10
        try:
            self.query_one("#qr-url-label", Label).update(f"URL: {url}")
        except Exception: pass

    def refresh_devices(self) -> None:
        table = self.query_one("#devices-table", DataTable)
        table.clear()
        devices = get_registered_devices()
        
        for idx, dev in enumerate(devices):
            reg_time = time.strftime("%Y-%m-%d %H:%M", time.localtime(dev.get("registered_at", 0)))
            table.add_row(
                dev.get("device_name", "Unknown"),
                dev.get("ip", "N/A"),
                dev.get("user_agent", "N/A")[:30] + "...",
                reg_time,
                key=f"dev-{idx}"
            )

    def refresh_nodes(self) -> None:
        table = self.query_one("#nodes-table", DataTable)
        table.clear()
        nodes = get_tailscale_nodes()

        for idx, n in enumerate(nodes):
            status_badge = "[green]● Online[/green]" if n["online"] else "[red]○ Offline[/red]"
            node_type = "[cyan]This Host (@tp)[/cyan]" if n["is_self"] else "Remote Peer"
            table.add_row(
                status_badge,
                n["hostname"],
                n["ip"],
                n["os"],
                node_type,
                key=f"node-{idx}"
            )

    def refresh_status(self) -> None:
        res_pwa = subprocess.run(["systemctl", "--user", "is-active", "syscontrol-pwa.service"], capture_output=True, text=True)
        res_ttyd = subprocess.run(["systemctl", "--user", "is-active", "ttyd.service"], capture_output=True, text=True)
        
        pwa_active = (res_pwa.stdout.strip() == "active")
        ttyd_active = (res_ttyd.stdout.strip() == "active")

        pwa_str = "[green]● Active (Port 7681)[/green]" if pwa_active else "[red]○ Inactive[/red]"
        ttyd_str = "[green]● Active (Port 7682 tmux main)[/green]" if ttyd_active else "[red]○ Inactive[/red]"

        status_text = (
            f"[b]SysControl PWA Web Server:[/b] {pwa_str}\n"
            f"[b]ttyd + tmux Backend:[/b] {ttyd_str}"
        )
        self.query_one("#pwa-status-block", Static).update(status_text)

        # Logs
        log_widget = self.query_one("#pwa-log-widget", Log)
        log_res = subprocess.run(["journalctl", "--user-unit", "syscontrol-pwa.service", "-n", "30", "--no-pager"], capture_output=True, text=True)
        log_widget.clear()
        log_widget.write(log_res.stdout or "No log entries.")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        btn_id = event.button.id

        if btn_id == "btn-refresh-qr":
            self.refresh_qr()
            self.notify("QR Code refreshed", title="PWA Host")

        elif btn_id == "btn-clear-devices":
            if os.path.exists(REGISTERED_DEVICES_FILE):
                os.remove(REGISTERED_DEVICES_FILE)
            self.refresh_devices()
            self.notify("Cleared registered smartphone list", title="PWA Host", severity="warning")

        elif btn_id == "btn-restart-pwa":
            subprocess.run(["systemctl", "--user", "restart", "syscontrol-pwa.service"])
            self.refresh_status()
            self.notify("Restarted syscontrol-pwa.service", title="PWA Host")

        elif btn_id == "btn-refresh-nodes":
            self.refresh_nodes()
            self.notify("Refreshed Tailscale nodes", title="Fleet Nodes")

        elif btn_id == "btn-refresh-webrtc":
            self.refresh_webrtc()
            self.notify("Refreshed WebRTC status", title="WebRTC")

        elif btn_id == "btn-clear-clipboard":
            tmp_dir = "/tmp/clipboard_images"
            if os.path.exists(tmp_dir):
                import shutil
                shutil.rmtree(tmp_dir, ignore_errors=True)
                os.makedirs(tmp_dir, exist_ok=True)
            self.refresh_webrtc()
            self.notify("Cleared clipboard uploads", title="Clipboard", severity="warning")

        elif btn_id == "btn-node-qr":
            table = self.query_one("#nodes-table", DataTable)
            if table.cursor_row is not None:
                cell_hostname = str(table.get_cell_at((table.cursor_row, 1)))
                cell_ip = str(table.get_cell_at((table.cursor_row, 2)))
                node_url = f"http://{cell_ip}:7681/register"
                self.push_screen(QRModalScreen(cell_hostname, node_url))

        elif btn_id == "btn-node-ssh":
            table = self.query_one("#nodes-table", DataTable)
            if table.cursor_row is not None:
                cell_hostname = str(table.get_cell_at((table.cursor_row, 1)))
                cell_ip = str(table.get_cell_at((table.cursor_row, 2)))
                sess_name = f"remote_{cell_hostname}"
                # Create isolated session if it doesn't exist
                subprocess.run(["tmux", "new-session", "-d", "-s", sess_name, f"ssh -o StrictHostKeyChecking=no -t super@{cell_ip} 'tmux new-session -A -s main || bash'"])
                subprocess.run(["tmux", "set-option", "-t", sess_name, "status", "off"])
                # Switch current client to it
                subprocess.run(["tmux", "switch-client", "-t", sess_name])
                self.notify(f"Switched to remote session for {cell_hostname}", title="Node Switcher")

    def action_switch_tab(self, tab_id: str) -> None:
        self.query_one("#tabs", TabbedContent).active = tab_id

    def action_refresh_all(self) -> None:
        self.refresh_all_data()
        self.notify("Refreshed PWA host data", title="PWA Host")

def main():
    app = PWAHostApp()
    app.run()

if __name__ == "__main__":
    main()
