import re

with open("/home/super/Work/unix-hub/workspace-terminal-display-agent/workspace_agent.py", "r") as f:
    content = f.read()

# Insert get_shells_for_display
shells_func = """
def get_shells_for_display(display_num: int) -> list[int]:
    import psutil
    import os
    target_display = f":{display_num}"
    shells = []
    my_uid = os.getuid()
    for p in psutil.process_iter(["pid", "name", "uids"]):
        try:
            if p.info["uids"].real != my_uid:
                continue
            if p.info["name"] in ["bash", "zsh", "fish"]:
                env = p.environ()
                disp = env.get("DISPLAY")
                w_disp = env.get("WAYLAND_DISPLAY")
                if disp == target_display or disp == f"localhost{target_display}" or w_disp == f"wayland-{display_num}":
                    shells.append(p.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return shells

def scan_vnc_displays"""

content = content.replace("def scan_vnc_displays", shells_func)

# Insert the auto-rescue logic before killing processes
rescue_logic = """
    log.info(f"Stopping VNC GUI session :{display}")
    
    # AUTO-RESCUE: Find active shells on this display and adopt them into tmux
    try:
        shells = get_shells_for_display(display)
        if shells:
            log.info(f"Auto-rescuing {len(shells)} shells from dying display :{display}")
            rescue_session = f"recovered_disp{display}"
            for spid in shells:
                try:
                    subprocess.run(["/home/super/.config/tmux/scripts/tmux_adopt.sh", rescue_session, str(spid)], timeout=5)
                except Exception as e:
                    log.warning(f"Failed to auto-rescue shell {spid}: {e}")
    except Exception as e:
        log.warning(f"Error during shell auto-rescue: {e}")
"""

content = content.replace('    log.info(f"Stopping VNC GUI session :{display}")', rescue_logic)

with open("/home/super/Work/unix-hub/workspace-terminal-display-agent/workspace_agent.py", "w") as f:
    f.write(content)
