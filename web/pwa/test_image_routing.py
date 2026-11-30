import urllib.request
import json
import base64
import ssl
import sys

# Small 1x1 transparent PNG base64
dummy_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="

ctx = ssl.create_default_context()
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE

def test_upload(node, socket_name):
    print(f"\n--- Testing Node: {node} | Socket: {socket_name} ---")
    payload = json.dumps({
        "image_base64": f"data:image/png;base64,{dummy_png_b64}",
        "session": "main",
        "socket": socket_name,
        "node": node
    }).encode("utf-8")
    
    req = urllib.request.Request("https://127.0.0.1:8090/api/upload-clipboard-image", data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, context=ctx) as res:
            data = json.loads(res.read().decode())
            print(f"API Response: {data}")
    except Exception as e:
        print(f"API Error: {e}")

test_upload("tp", "lte")
test_upload("tp", "default")
test_upload("bl", "lte")
test_upload("bl", "default")
