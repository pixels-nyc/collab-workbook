import re

with open("/home/super/Work/unix-hub/workspace-terminal-display-agent/workspace_agent.py", "r") as f:
    content = f.read()

handler = """
                elif event == "clipboard_sync":
                    source_node = data.get("node_id")
                    if source_node != node_id and source_node != f"{node_id}_workspace":
                        clip_type = data.get("type", "text")
                        content = data.get("data", "")
                        if content:
                            try:
                                import subprocess
                                import tempfile
                                if clip_type == "text":
                                    # Copy text natively without broadcasting back
                                    if "WAYLAND_DISPLAY" in os.environ and subprocess.run(["which", "wl-copy"], capture_output=True).returncode == 0:
                                        proc = subprocess.Popen(["wl-copy"], stdin=subprocess.PIPE)
                                        proc.communicate(input=content.encode())
                                    elif "DISPLAY" in os.environ and subprocess.run(["which", "xclip"], capture_output=True).returncode == 0:
                                        proc = subprocess.Popen(["xclip", "-selection", "clipboard", "-in"], stdin=subprocess.PIPE)
                                        proc.communicate(input=content.encode())
                                    
                                    # Also copy to tmux buffer
                                    proc2 = subprocess.Popen(["tmux", "load-buffer", "-"], stdin=subprocess.PIPE)
                                    proc2.communicate(input=content.encode())
                                    
                                    # Handle lte socket as well
                                    proc3 = subprocess.Popen(["tmux", "-L", "lte", "load-buffer", "-"], stdin=subprocess.PIPE)
                                    proc3.communicate(input=content.encode())

                                elif clip_type == "image":
                                    import base64
                                    try:
                                        img_data = base64.b64decode(content)
                                        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                                            tmp.write(img_data)
                                            tmp_path = tmp.name
                                            
                                        if "WAYLAND_DISPLAY" in os.environ and subprocess.run(["which", "wl-copy"], capture_output=True).returncode == 0:
                                            subprocess.run(["wl-copy", "-t", "image/png"], input=img_data)
                                        elif "DISPLAY" in os.environ and subprocess.run(["which", "xclip"], capture_output=True).returncode == 0:
                                            subprocess.run(["xclip", "-selection", "clipboard", "-t", "image/png", "-i", tmp_path])
                                    except Exception as e:
                                        log.error(f"Failed to decode synced clipboard image: {e}")
                            except Exception as e:
                                log.error(f"Error handling remote clipboard sync: {e}")
            except Exception as e:
"""

content = content.replace("            except Exception as e:\n                log.error(f\"Error handling websocket control event: {e}\")", handler + "                log.error(f\"Error handling websocket control event: {e}\")")

with open("/home/super/Work/unix-hub/workspace-terminal-display-agent/workspace_agent.py", "w") as f:
    f.write(content)
