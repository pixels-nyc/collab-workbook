import re

with open("/home/super/Work/unix-hub/backend-coordinator/patchbay_server.py", "r") as f:
    content = f.read()

handler = """async def handle_clipboard_broadcast(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        await broadcast_state_change("clipboard_sync", data)
        return web.json_response({"status": "ok"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=400)

async def handle_index(request: web.Request) -> web.Response:"""

content = content.replace("async def handle_index(request: web.Request) -> web.Response:", handler)

route = """    app.router.add_post("/api/clipboard/broadcast", handle_clipboard_broadcast)
    app.router.add_get("/", handle_index)"""

content = content.replace('    app.router.add_get("/", handle_index)', route)

with open("/home/super/Work/unix-hub/backend-coordinator/patchbay_server.py", "w") as f:
    f.write(content)
