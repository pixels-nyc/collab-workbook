import re

with open("/home/super/Work/unix-hub/workspace-terminal-display-agent/workspace_agent.py", "r") as f:
    content = f.read()

new_func = """def scan_tmux_sessions(node_id: str) -> list[dict]:
    sessions = []
    try:
        import os
        from pathlib import Path
        uid = os.getuid()
        socket_dir = Path(os.environ.get("TMUX_TMPDIR", "/tmp")) / f"tmux-{uid}"
        sockets = ["default"]
        if socket_dir.is_dir():
            for item in socket_dir.iterdir():
                if item.is_socket():
                    name = item.name
                    if name not in sockets:
                        sockets.append(name)
    except Exception:
        sockets = ["default"]

    for socket_name in sockets:
        try:
            cmd_base = ["tmux"]
            if socket_name != "default":
                cmd_base.extend(["-L", socket_name])
                
            try:
                out = subprocess.check_output(cmd_base + ["list-sessions", "-F", "#S___#{session_path}"], text=True)
            except subprocess.CalledProcessError:
                out = subprocess.check_output(cmd_base + ["list-sessions", "-F", "#S"], text=True)

            try:
                win_out = subprocess.check_output(cmd_base + ["list-windows", "-a", "-F", "#{session_name}___#{window_index}___#{window_name}___#{window_active}___#{window_zoomed_flag}___#{@current_layout}"], text=True)
                pane_out = subprocess.check_output(cmd_base + ["list-panes", "-a", "-F", "#{session_name}___#{window_index}___#{pane_index}___#{pane_active}___#{pane_title}"], text=True)
            except subprocess.CalledProcessError:
                win_out = ""
                pane_out = ""

            windows = {}
            for line in win_out.splitlines():
                line = line.strip()
                if not line: continue
                parts = line.split("___", 5)
                if len(parts) >= 4:
                    sess, idx, wname, active = parts[:4]
                    zoomed = (parts[4] == "1") if len(parts) >= 5 else False
                    layout = parts[5].strip() if len(parts) >= 6 else ""
                    key = f"{sess}:{idx}"
                    windows[key] = {
                        "name": wname,
                        "index": idx,
                        "active": active == "1",
                        "zoomed": zoomed,
                        "layout": layout,
                        "panes": []
                    }

            for line in pane_out.splitlines():
                line = line.strip()
                if not line: continue
                parts = line.split("___", 4)
                if len(parts) == 5:
                    sess, win_idx, pane_idx, pane_active, pane_title = parts
                    key = f"{sess}:{win_idx}"
                    if key in windows:
                        windows[key]["panes"].append({
                            "index": pane_idx,
                            "active": pane_active == "1",
                            "title": pane_title
                        })

            tree = {}
            for key, win_info in windows.items():
                sess = key.split(":", 1)[0]
                if sess not in tree: tree[sess] = []
                tree[sess].append(win_info)

            for line in out.strip().split("\\n"):
                line = line.strip()
                if not line: continue
                parts = line.split("___", 1)
                name = parts[0]
                path = parts[1] if len(parts) > 1 else ""
                
                sessions.append({
                    "session_id": f"{node_id}_term_{socket_name}_{name}" if socket_name != "default" else f"{node_id}_term_{name}",
                    "name": f"{socket_name}:{name}" if socket_name != "default" else name,
                    "socket": socket_name,
                    "session_name": name,
                    "session_path": path,
                    "tree": tree.get(name, [])
                })
        except Exception:
            pass
    return sessions"""

pattern = re.compile(r'def scan_tmux_sessions.*?return sessions', re.DOTALL)
new_content = pattern.sub(new_func, content)

with open("/home/super/Work/unix-hub/workspace-terminal-display-agent/workspace_agent.py", "w") as f:
    f.write(new_content)
