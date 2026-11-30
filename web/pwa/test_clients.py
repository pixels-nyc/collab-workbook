import subprocess
env = {}
res = subprocess.run(["tmux", "-L", "default", "list-clients", "-F", "#{client_name}|#{client_pid}|#{session_name}|#{window_index}.#{pane_index}|#{client_tty}"], capture_output=True, text=True)
print("Clients:", res.stdout)
