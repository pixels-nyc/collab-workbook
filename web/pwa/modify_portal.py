import re

with open("/home/super/Work/unix-hub/ui-web-portal/webrtc_portal.py", "r") as f:
    content = f.read()

# Replace handle_list_sessions to use coordinator_state first
pattern_sessions = re.compile(r'(async def handle_list_sessions\(request: web\.Request\) -> web\.Response:.*?)\n\s+python_script =', re.DOTALL)

new_sessions = r"""\1
    import aiohttp
    coordinator_state = None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                if resp.status == 200:
                    coordinator_state = await resp.json()
    except Exception:
        pass

    if coordinator_state:
        nodes = coordinator_state.get("nodes", {})
        if target_node in nodes:
            node_info = nodes[target_node]
            terminals = node_info.get("terminals", [])
            
            sessions_out = []
            workspaces = {}
            for term in terminals:
                if sock_filter and term.get("socket") != sock_filter:
                    continue
                s_name = term.get("session_name")
                sessions_out.append({
                    "name": s_name,
                    "socket": term.get("socket")
                })
                workspaces[s_name] = "default"  # Simplified workspaces parsing for now
            return web.json_response({
                "sessions": sessions_out,
                "workspaces": workspaces,
                "profiles": ["default"]
            })

    python_script ="""

content = pattern_sessions.sub(new_sessions, content)

# Replace handle_tmux_tree to use coordinator_state first
pattern_tree = re.compile(r'(async def handle_tmux_tree\(request: web\.Request\) -> web\.Response:.*?)try:\n\s+# Fetch windows', re.DOTALL)

new_tree = r"""\1
    import aiohttp
    coordinator_state = None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{COORDINATOR_URL}/api/state", timeout=1.0) as resp:
                if resp.status == 200:
                    coordinator_state = await resp.json()
    except Exception:
        pass

    if coordinator_state:
        nodes = coordinator_state.get("nodes", {})
        target_node = node_id if node_id else "local"
        if target_node in nodes:
            node_info = nodes[target_node]
            terminals = node_info.get("terminals", [])
            
            for term in terminals:
                if term.get("socket") == socket_name and term.get("tree"):
                    return web.json_response({"tree": term.get("tree")})

    try:
        # Fetch windows"""

content = pattern_tree.sub(new_tree, content)

with open("/home/super/Work/unix-hub/ui-web-portal/webrtc_portal.py", "w") as f:
    f.write(content)
