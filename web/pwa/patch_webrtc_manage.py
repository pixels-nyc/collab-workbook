import re

with open("/home/super/Work/unix-hub/ui-web-portal/webrtc_portal.py", "r") as f:
    content = f.read()

handler = """async def handle_tmux_manage(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        action = data.get("action")
        node = data.get("node")
        socket = data.get("socket", "default")
        session = data.get("session", "")
        target_name = data.get("target_name", "")
        
        socket_arg = "" if socket == "default" else f"-L {socket}"
        
        # Build the command based on action
        cmd = ""
        if action == "create_socket":
            # Start a new tmux server with the specified socket name and create an initial session named after it
            cmd = f"tmux -L {target_name} new-session -d -s {target_name}"
        elif action == "kill_socket":
            cmd = f"tmux {socket_arg} kill-server"
        elif action == "create_session":
            cmd = f"tmux {socket_arg} new-session -d -s {target_name}"
        elif action == "rename_session":
            cmd = f"tmux {socket_arg} rename-session -t {session} {target_name}"
        elif action == "kill_session":
            cmd = f"tmux {socket_arg} kill-session -t {session}"
        else:
            return web.json_response({"error": f"Unknown action: {action}"}, status=400)
            
        if not cmd:
            return web.json_response({"error": "Missing parameters"}, status=400)
            
        # Execute the command on the target node
        if node == "localhost":
            proc = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                return web.json_response({"error": stderr.decode().strip() or "Command failed"}, status=400)
        else:
            ssh_cmd = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=5", f"super@{node}", cmd]
            proc = await asyncio.create_subprocess_exec(*ssh_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0:
                return web.json_response({"error": stderr.decode().strip() or f"SSH command failed with code {proc.returncode}"}, status=400)
                
        # Fire off a scan_tmux_sessions event on the agent to immediately refresh coordinator state
        if node != "localhost":
            # This relies on the heartbeat pushing state anyway, but we can try to force a sync if needed
            # For now, it will update within ~5s. 
            pass
            
        return web.json_response({"status": "ok"})
    except Exception as e:
        log.error(f"Error in handle_tmux_manage: {e}")
        return web.json_response({"error": str(e)}, status=500)

async def handle_set_target(request: web.Request) -> web.Response:"""

content = content.replace("async def handle_set_target(request: web.Request) -> web.Response:", handler)

route = """    app.router.add_post("/api/tmux/manage",  handle_tmux_manage)
    app.router.add_post("/api/tmux/target",  handle_set_target)"""

content = content.replace('    app.router.add_post("/api/tmux/target",  handle_set_target)', route)

with open("/home/super/Work/unix-hub/ui-web-portal/webrtc_portal.py", "w") as f:
    f.write(content)
