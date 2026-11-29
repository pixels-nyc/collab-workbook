#!/usr/bin/env python3
"""pixos colab — Google Colab GPU runtimes as first-class ephemeral PixOS nodes.

Uses Google's official `google-colab-cli` (`colab ssh --proxy-mode`) with
OpenSSH local port forwarding exclusively. No third-party tunnels.

Compute units are precious (Google AI Pro: 200/month): every command that
creates a session reminds the user to run `pixos colab down <name>`.
"""

import argparse
import json
import os
import re
import shlex as _shlex
import shutil
import signal
import subprocess
import sys
import time
import urllib.request

REAL_HOME = os.environ.get("REAL_HOME") or (
    "/home/super" if os.path.exists("/home/super") else os.path.expanduser("~")
)
CONF_DIR = os.path.join(REAL_HOME, ".ssh", "config.d")
CONF_FILE = os.path.join(CONF_DIR, "pix-colab.conf")
SSH_CONFIG = os.path.join(REAL_HOME, ".ssh", "config")
PIX_COLAB_DIR = os.path.join(REAL_HOME, ".config", "pix", "colab")
COLAB_ACTIVE_FILE = os.path.join(PIX_COLAB_DIR, "active_profile")
KEYRING_SERVICE = "google-colab-cli"
KEYRING_USER = "oauth_token"
LEGACY_TOKEN_FILE = os.path.join(REAL_HOME, ".config", "colab-cli", "token.json")


def _with_timeout(fn, secs=8):
    """Run fn with a hard timeout (D-Bus keyring calls can stall ~30s).

    Daemon thread: never joins a stuck D-Bus call, so the caller is
    released at `secs` even though the worker lingers.
    """
    import threading as _th
    box = {}
    t = _th.Thread(target=lambda: box.setdefault(
        "v", _guarded(fn)), daemon=True)
    t.start()
    t.join(timeout=secs)
    return box.get("v")


def _guarded(fn):
    try:
        return fn()
    except Exception:
        return None


def clear_colab_auth():
    """Clear google-colab-cli OAuth token across all CLI versions (legacy file + keyring)."""
    try:
        os.remove(LEGACY_TOKEN_FILE)
    except FileNotFoundError:
        pass
    except OSError:
        pass
    def _del():
        import keyring
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
    _with_timeout(_del)


def _legacy_file(account=None):
    if account:
        return os.path.join(PIX_COLAB_DIR, account, "token.json")
    return LEGACY_TOKEN_FILE


def _started_file(account=None):
    d = os.path.join(PIX_COLAB_DIR, account or "default")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, "started.json")


def mark_session_started(name, account=None):
    path = _started_file(account)
    try:
        data = json.load(open(path)) if os.path.isfile(path) else {}
    except Exception:
        data = {}
    data[name] = time.time()
    with open(path, "w") as f:
        json.dump(data, f)


def clear_session_started(name, account=None):
    path = _started_file(account)
    if not os.path.isfile(path):
        return
    try:
        data = json.load(open(path))
        data.pop(name, None)
        with open(path, "w") as f:
            json.dump(data, f)
    except Exception:
        pass


def session_uptime(name, account=None):
    try:
        data = json.load(open(_started_file(account)))
        ts = data.get(name)
        return max(0, int(time.time() - float(ts))) if ts else None
    except Exception:
        return None


def start_watchdog(name, idle_min=None, ttl_min=None, account=None):
    """Spawn a detached local Python watcher that stops the GPU when idle or expired."""
    if not idle_min and not ttl_min:
        return
    host = _ssh_host(name, account)
    acct_flag = f"-a {account}" if account else ""
    script = f"""
import subprocess, time, shutil
idle_limit = {int(idle_min or 0)} * 60
ttl_limit = {int(ttl_min or 0)} * 60
t0, idle_s = time.time(), 0
while True:
    time.sleep(60)
    if ttl_limit and (time.time() - t0) >= ttl_limit:
        reason = "TTL reached"
        break
    if idle_limit:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=5", "{host}",
                            "nvidia-smi --query-gpu=utilization.gpu --format=csv,noheader,nounits"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            break  # session already gone
        vals = [int(x.strip()) for x in r.stdout.splitlines() if x.strip().isdigit()]
        idle_s = (idle_s + 60) if (vals and max(vals) <= 2) else 0
        if idle_s >= idle_limit:
            reason = f"idle >= {int(idle_min or 0)}m"
            break
subprocess.run("pixos colab {acct_flag} down {name}", shell=True)
if shutil.which("notify-send"):
    subprocess.run(["notify-send", "pixos colab", "Auto-stopped '{name}' (" + reason + ")"])
"""
    subprocess.Popen([sys.executable, "-c", script],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)


def read_colab_token(account=None):
    """pix-visible Colab token: per-account legacy file, then keyring. Never printed."""
    try:
        with open(_legacy_file(account)) as f:
            tok = f.read().strip()
            if tok:
                return tok
    except (FileNotFoundError, OSError):
        pass
    def _get():
        import keyring
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
    return _with_timeout(_get)


def write_colab_token(token, account=None):
    """Write to whichever store the CLI uses (keyring preferred, legacy 0600 fallback)."""
    try:
        import keyring
        keyring.set_password(KEYRING_SERVICE, KEYRING_USER, token)
        if keyring.get_password(KEYRING_SERVICE, KEYRING_USER):
            return
    except Exception:
        pass
    try:
        path = _legacy_file(account)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(token)
        os.chmod(path, 0o600)
    except OSError as e:
        sys.exit(f"error: failed writing colab token: {e}")
DEFAULT_SESSIONS_FILE = os.path.join(REAL_HOME, ".config", "colab-cli", "sessions.json")
TMUX_SOCKET = os.path.join(
    os.environ.get("PIX_SOCKET_DIR") or os.path.join(REAL_HOME, ".config", "tmux", "sockets"),
    "colab",
)
DRIVE_DIR = "/content/drive/MyDrive/collab creative"
CREATIVE_DIR = DRIVE_DIR
WORKFLOWS_FILE = os.path.join(PIX_COLAB_DIR, "workflows.json")
DEFAULT_WORKFLOWS = {
    "qwen-fast":  {"repo": "unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF", "runtime": "llama-server", "gpu": "L4",   "port": 8000, "min_vram_gb": 20, "license": "Apache-2.0"},
    "qwen-coder": {"repo": "Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8",     "runtime": "vllm",         "gpu": "A100", "port": 8000, "min_vram_gb": 36, "license": "Apache-2.0"},
    "comfyui":    {"repo": None,                                        "runtime": "comfyui",      "gpu": "L4",   "port": 8188, "min_vram_gb": 12, "license": "GPL-3.0"},
    "2d-concept": {"repo": "Tongyi-MAI/Z-Image-Turbo",                  "runtime": "comfyui",      "gpu": "L4",   "port": 8188, "min_vram_gb": 16, "license": "Apache-2.0"},
    "flux-asset": {"repo": "black-forest-labs/FLUX.2-klein-4B",         "runtime": "comfyui",      "gpu": "L4",   "port": 8188, "min_vram_gb": 12, "license": "Apache-2.0"},
    "chroma":     {"repo": "lodestones/Chroma",                         "runtime": "comfyui",      "gpu": "L4",   "port": 8188, "min_vram_gb": 18, "license": "Apache-2.0"},
    "sdxl-tex":   {"repo": "stabilityai/stable-diffusion-xl-base-1.0",  "runtime": "comfyui",      "gpu": "L4",   "port": 8188, "min_vram_gb": 12, "license": "Open"},
    "cutscene":   {"repo": "Wan-AI/Wan2.2-TI2V-5B",                     "runtime": "comfyui",      "gpu": "L4",   "port": 8188, "min_vram_gb": 18, "license": "Apache-2.0"},
    "prop-3d":    {"repo": "microsoft/TRELLIS.2-4B",                    "runtime": "comfyui",      "gpu": "L4",   "port": 8188, "min_vram_gb": 18, "license": "MIT"},
}

GPUS = ("T4", "L4", "A100", "G4", "H100")
HIGHMEM_OK = ("T4", "A100")  # single-shape accelerators ignore --high-mem
GPU_VRAM_GB = {"T4": 16, "L4": 24, "G4": 24, "A100": 40, "H100": 80}
# rough model-size hints: (min VRAM GB, label)
MODEL_VRAM_NEEDS = (
    (70, ("70B",)),
    (40, ("30B", "32B", "FP8")),
    (24, ("14B", "13B")),
    (16, ("8B", "7B")),
    (0, ("3B", "1B", "Q4", "Q8", "GGUF")),
)
CU_PER_HR = {"T4": 1.0, "L4": 2.0, "G4": 2.0, "A100": 5.5, "H100": 8.0}
CU_FLOOR_WARN = 25


def model_vram_need(model):
    up = (model or "").upper()
    for gb, keys in MODEL_VRAM_NEEDS:
        if any(k in up for k in keys):
            return gb
    return 0


def confirm(prompt, assume_yes=False):
    if assume_yes:
        return True
    try:
        ans = input(f"{prompt} [Y/n] ").strip().lower()
    except EOFError:
        return False
    return ans in ("", "y", "yes")


def preflight_vram(gpu, model, assume_yes=False):
    need = model_vram_need(model)
    have = GPU_VRAM_GB.get(gpu.upper(), 0)
    if need and have and need > have:
        print(f"warning: {model} likely needs ~{need}GB+ VRAM; "
              f"{gpu.upper()} has {have}GB.")
        print(f"Rerun with --gpu A100 or a smaller/Q4 model.")
        if not confirm("Continue anyway?", assume_yes):
            sys.exit("aborted: VRAM guard declined.")
    return need <= have or need == 0


def _colab():
    path = shutil.which("colab")
    if not path:
        sys.exit("error: `colab` binary not found.\n"
                 "Install it with: uv tool install google-colab-cli\n"
                 "Then authenticate: colab ssh (follows OAuth browser flow)")
    return path


def _account_slug(account=None):
    """Canonical filesystem/OpenSSH-safe slug for an account (or '' when None).

    Single normalization point: raw emails, pre-sanitized slugs, and None all
    map deterministically, so every caller (sessions file, host blocks,
    tunnels, keyring dirs) addresses the same paths byte-for-byte.
    """
    if not account:
        return ""
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", str(account).strip().lower()).strip("_")


def _sessions_file(account=None):
    if not _account_slug(account):
        return DEFAULT_SESSIONS_FILE
    d = os.path.join(PIX_COLAB_DIR, _account_slug(account))
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "sessions.json")


def _sessions_path(account=None):
    """Canonical alias for _sessions_file (single helper for config paths)."""
    return _sessions_file(account)


def _colab_cmd(args_list, account=None):
    base = ["colab"]
    if account:
        base += ["--config", _sessions_file(account)]
    return base + args_list


def _ensure_private_dir(path, mode=0o700):
    try:
        os.makedirs(path, mode=mode, exist_ok=True)
        os.chmod(path, mode)
    except OSError:
        pass
    return path


def _account_env(account=None):
    """Scoped per-account env: isolated file keyring + optional ADC binding.

    No global keyringrc: PYTHON_KEYRING_BACKEND + XDG_DATA_HOME are set
    here only, so unrelated Python tools are untouched. Each account gets
    its own token file under ~/.config/pix/colab/<account>/data and can
    run concurrently (0700 dirs on LUKS disk).
    """
    name = account or "default"
    data_dir = _ensure_private_dir(os.path.join(PIX_COLAB_DIR, name, "data"))
    _ensure_private_dir(PIX_COLAB_DIR)
    # Hydrate keyring_pass.cfg from pix keys.json when missing, so stored
    # OAuth tokens work headlessly without a browser round-trip.
    try:
        kr_path = os.path.join(data_dir, "python_keyring", "keyring_pass.cfg")
        if not os.path.isfile(kr_path) and account:
            tok = None
            try:
                with open(os.path.join(REAL_HOME, ".config", "pix", "keys.json")) as f:
                    store = json.load(f)
                tok = ((store.get("accounts") or {}).get(account) or {}).get("colab", {}).get("key")
            except Exception:
                tok = None
            if tok:
                write_keyring_token(tok, account)
    except Exception:
        pass
    env = os.environ.copy()
    env["PYTHON_KEYRING_BACKEND"] = "keyrings.alt.file.PlaintextKeyring"
    env["XDG_DATA_HOME"] = data_dir
    gcp_dir = os.path.join(
        os.environ.get("GCP_PROFILES_DIR") or os.path.join(REAL_HOME, ".config", "gcloud-profiles"),
        name,
    ) if account else None
    if gcp_dir and os.path.isdir(gcp_dir):
        env["CLOUDSDK_CONFIG"] = gcp_dir
    return env


def _run(cmd, check=True, capture=False, timeout=120, env=None):
    try:
        return subprocess.run(cmd, check=check, capture_output=capture,
                              text=True, timeout=timeout, env=env)
    except FileNotFoundError:
        sys.exit(f"error: command not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        sys.exit(f"error: command timed out after {timeout}s: {' '.join(cmd)}")
    except subprocess.CalledProcessError as e:
        err = (e.stderr or e.stdout or "").strip()
        if "auth" in err.lower() or "login" in err.lower() or "oauth" in err.lower():
            sys.exit("error: colab authentication failed.\n"
                     "Re-authenticate with: colab ssh\n"
                     f"Details: {err}")
        sys.exit(f"error: {' '.join(cmd)} failed: {err or e}")


def _ssh_host(name, account=None):
    # OpenSSH splits Host on "@" before ~/.ssh/config matching, so route
    # through the canonical slug (same normalization as _sessions_file).
    slug = _account_slug(account)
    if slug:
        return f"colab-{slug}-{name}"
    return f"colab-{name}"


def _host_block(host, proxy_cmd):
    return (f"Host {host}\n"
            f"    HostName colab\n"
            f"    User root\n"
            f"    ProxyCommand {proxy_cmd}\n"
            f"    ControlMaster auto\n"
            f"    ControlPath ~/.ssh/cm-%C\n"
            f"    ControlPersist 10m\n"
            f"    StrictHostKeyChecking no\n"
            f"    UserKnownHostsFile /dev/null\n"
            f"    ServerAliveInterval 15\n"
            f"    ServerAliveCountMax 3\n")


def _ssh_exec_cmd(host, remote_cmd):
    """Run a remote command over the multiplexed ControlMaster ssh host."""
    return [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30",
        host, remote_cmd,
    ]


def _read_conf():
    try:
        with open(CONF_FILE) as f:
            return f.read()
    except FileNotFoundError:
        return ""


def _host_block_proxy(name, account=None):
    """Canonical ProxyCommand shared by writer and tunnel-alias resolution."""
    colab = _colab()
    cfg_flag = f" --config {_sessions_path(account)}" if _account_slug(account) else ""
    # MUST match _account_env()'s XDG_DATA_HOME byte-for-byte (raw account
    # name, not slug): that is where keyring_pass.cfg is actually hydrated.
    acct_dir = (account or "default")
    keyring_env = ("env PYTHON_KEYRING_BACKEND=keyrings.alt.file.PlaintextKeyring "
                   f"XDG_DATA_HOME={PIX_COLAB_DIR}/{acct_dir}/data ")
    return f"{keyring_env}{colab}{cfg_flag} ssh -s {name} --proxy-mode"


def _atomic_write_conf(content):
    os.makedirs(CONF_DIR, exist_ok=True)
    tmp = CONF_FILE + f".tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(content)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, CONF_FILE)


def write_host_block(name, account=None):
    """Idempotent: replace existing block for name, keep other hosts (atomic)."""
    host = _ssh_host(name, account)
    proxy = _host_block_proxy(name, account)
    text = _read_conf()
    blocks = [b for b in re.split(r"(?=^Host )", text, flags=re.M)
              if b.strip()]
    blocks = [b for b in blocks
              if not re.match(rf"^Host {re.escape(host)}\s*$", b, re.M)]
    blocks.append(_host_block(host, proxy))
    _atomic_write_conf("\n".join(b.rstrip() for b in blocks) + "\n")
    ensure_include()


def remove_host_block(name, account=None):
    host = _ssh_host(name, account)
    # Close any ControlMaster socket first so no stale multiplex rides on.
    try:
        subprocess.run(["ssh", "-O", "exit", host], capture_output=True,
                       timeout=5, check=False)
    except Exception:
        pass
    text = _read_conf()
    blocks = [b for b in re.split(r"(?=^Host )", text, flags=re.M)
              if b.strip()]
    blocks = [b for b in blocks
              if not re.match(rf"^Host {re.escape(host)}\s*$", b, re.M)]
    _atomic_write_conf(("\n".join(b.rstrip() for b in blocks) + "\n") if blocks else "")


def ensure_include():
    line = "Include ~/.ssh/config.d/*.conf"
    try:
        with open(SSH_CONFIG) as f:
            content = f.read()
    except FileNotFoundError:
        os.makedirs(os.path.dirname(SSH_CONFIG), exist_ok=True)
        with open(SSH_CONFIG, "w") as f:
            f.write(line + "\n")
        return
    if not re.search(r"(?m)^\s*Include\s+(~\/\.ssh\/)?config\.d\/\*\.conf", content):
        with open(SSH_CONFIG, "w") as f:
            f.write(line + "\n" + content)


def kill_tunnels(name, account=None):
    """Terminate local ssh -L tunnel PIDs forwarding via colab-<name>."""
    host = _ssh_host(name, account)
    try:
        out = subprocess.run(["pgrep", "-a", "ssh"],
                             capture_output=True, text=True).stdout
    except FileNotFoundError:
        return
    for line in out.splitlines():
        m = re.match(r"(\d+)\s+", line)
        if m and host in line and "-L" in line:
            try:
                os.kill(int(m.group(1)), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass


def _tmux():
    return ["tmux", "-S", TMUX_SOCKET]


def _load_sessions(account=None):
    """Return list of (name, gpu) from sessions.json, falling back to `colab sessions`."""
    try:
        with open(_sessions_file(account)) as f:
            raw = json.load(f)
        entries = raw.get("sessions", raw) if isinstance(raw, dict) else raw
        results = []
        if isinstance(entries, dict):
            for name, info in entries.items():
                info = info or {}
                gpu = str(info.get("gpu") or info.get("accelerator")
                          or info.get("accelerator_type") or "").upper()
                results.append((name, gpu))
        elif isinstance(entries, list):
            for item in entries:
                if isinstance(item, dict) and item.get("name"):
                    gpu = str(item.get("gpu") or item.get("accelerator")
                              or item.get("accelerator_type") or "").upper()
                    results.append((item["name"], gpu))
        if results:
            return results
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    if not shutil.which("colab"):
        return []
    out = _run(_colab_cmd(["sessions"], account), capture=True, check=False,
               timeout=20, env=_account_env(account))
    if out.returncode != 0:
        return []
    skip = {"name", "session", "sessions", "no", "active", "id"}
    results = []
    for line in out.stdout.splitlines():
        s = line.strip()
        if not s or set(s) <= {"-", "=", "+", "|", " "}:
            continue
        m = re.match(r"[\*\-]?\s*([A-Za-z0-9._-]+)\b", s)
        if m and m.group(1).lower() not in skip:
            gpu_m = re.search(r"\b(T4|L4|A100|G4|H100)\b", s, re.I)
            results.append((m.group(1), gpu_m.group(1).upper() if gpu_m else ""))
    return results


def _forwarded_ports_for(host, pgrep_out):
    ports = set()
    for line in pgrep_out.splitlines():
        if host in line and "-L" in line:
            for p in re.findall(r"-L\s+(?:[\w\.\*\[\]]+:)?(\d+):localhost:\d+", line):
                ports.add(p)
    return sorted(ports)


def read_active_profile():
    try:
        with open(COLAB_ACTIVE_FILE) as f:
            return f.read().strip() or None
    except FileNotFoundError:
        return None


def write_active_profile(account):
    os.makedirs(PIX_COLAB_DIR, exist_ok=True)
    with open(COLAB_ACTIVE_FILE, "w") as f:
        f.write(account + "\n")


def _escape_ini(s):
    """keyrings.alt.file escape: - -> _2D, _ -> _5f (others as-is)."""
    return s.replace("_", "_5f").replace("-", "_2D")


def _keyring_file(account=None):
    base = (os.path.join(PIX_COLAB_DIR, account or "default", "data")
            if account or os.environ.get("PIX_COLAB_SCOPED")
            else (os.environ.get("XDG_DATA_HOME")
                  or os.path.join(REAL_HOME, ".local", "share")))
    return os.path.join(base, "python_keyring", "keyring_pass.cfg")


def _read_ini_token(path):
    # keyrings.alt.file writes base64-wrapped multi-line values (tabs/newlines).
    # Read the raw section and join continuation lines instead of trusting
    # configparser's first-line value.
    sec, key = _escape_ini(KEYRING_SERVICE), _escape_ini(KEYRING_USER)
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        return None
    in_sec, chunks = False, []
    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            in_sec = (s[1:-1] == sec)
            continue
        if not in_sec:
            continue
        if "=" in ln and not ln[0] in " \t" and chunks:
            break  # next key
        if "=" in ln and not ln[0] in " \t":
            _, _, val = ln.partition("=")
            chunks.append(val.strip())
        else:
            chunks.append(ln.strip())
    tok = "".join(chunks).strip().strip('"').strip("'")
    return tok or None


def read_keyring_token(account=None):
    """Read keyrings.alt INI directly (stdlib; works from system Python
    even when keyring/keyrings.alt live only in the colab venv)."""
    path = _keyring_file(account)
    if os.path.isfile(path):
        try:
            tok = _read_ini_token(path)
            if tok:
                return tok
        except Exception:
            pass
    try:
        import keyring
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception:
        pass
    return read_colab_token()


def write_keyring_token(token, account=None):
    """Write keyrings.alt INI directly (stdlib) + per-account legacy fallback."""
    import configparser
    path = _keyring_file(account)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    sec, key = _escape_ini(KEYRING_SERVICE), _escape_ini(KEYRING_USER)
    try:
        cp = configparser.RawConfigParser()
        if os.path.isfile(path):
            cp.read(path)
        if not cp.has_section(sec):
            cp.add_section(sec)
        cp.set(sec, key, token)
        with open(path, "w") as f:
            cp.write(f)
        os.chmod(path, 0o600)
    except OSError as e:
        sys.exit(f"error: failed writing colab keyring file: {e}")
    return write_colab_token(token, account)


def _pix_store():
    """Load the pix store module from file (cli/src/pix/pix has no .py suffix)."""
    import importlib.machinery
    import importlib.util
    name = "pix_store_mod"
    if name in sys.modules:
        return sys.modules[name]
    here = os.path.dirname(os.path.realpath(__file__))
    for path in (os.path.join(here, "..", "pix", "pix"),
                 os.path.expanduser("~/.local/bin/pix")):
        if os.path.isfile(path):
            try:
                loader = importlib.machinery.SourceFileLoader(name, path)
                spec = importlib.util.spec_from_loader(name, loader)
                mod = importlib.util.module_from_spec(spec)
                sys.modules[name] = mod
                loader.exec_module(mod)
                return mod
            except Exception:
                sys.modules.pop(name, None)
                continue
    return None


def _resolve_account(args):
    return (
        getattr(args, "account", None)
        or os.environ.get("COLAB_ACCOUNT")
        or read_active_profile()
    )


def _run_colab_whoami_email(account=None, interactive=True):
    """Email from `colab whoami`. Interactive run inherits the TTY for OAuth;
    post-login capture reads the email non-interactively."""
    _colab()
    env = _account_env(account)
    if interactive and sys.stdin.isatty():
        # Step 1: OAuth MUST inherit the terminal — capture would swallow
        # the login URL + code prompt and hang forever on invisible input.
        try:
            subprocess.run(_colab_cmd(["whoami"], account), env=env,
                           check=False)
        except KeyboardInterrupt:
            return None
    out = _run(_colab_cmd(["whoami"], account), capture=True, check=False,
               env=env)
    text = ((out.stdout or "") + "\n" + (out.stderr or "")).strip()
    m = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text)
    return m.group(0) if m else None


def _chromebox(args_list):
    cb = (shutil.which("chrome-box")
          or os.path.join(REAL_HOME, "pixos", "desktop", "chrome-box", "chrome-box"))
    if cb and os.path.isfile(cb):
        try:
            subprocess.Popen([cb] + args_list,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            pass
    return False


def cmd_auth(args):
    """Onboard a Google account into pix's keys.json for provider 'colab'.

    Second-account safe: OAuth runs in an isolated staging XDG_DATA_HOME
    (never sees account 1's keyring), and the Google URL is opened in an
    isolated chrome-box profile so account 1's cookies can't leak in.
    """
    _colab()
    if args.auth_action == "add":
        staging = f"__staging_{os.getpid()}"
        staging_env = _account_env(staging)
        if sys.stdin.isatty():
            _chromebox(["open", f"colab_{args.name or 'new'}",
                        "https://accounts.google.com/"])
            print("Tip: approve the OAuth URL in the isolated "
                  f"'colab_{args.name or 'new'}' chrome-box window, "
                  "or use an incognito window to avoid authuser=0 cookie reuse.")
            try:
                subprocess.run(_colab_cmd(["whoami"], staging),
                               env=staging_env, check=False)
            except KeyboardInterrupt:
                return
        email = _run_colab_staged_email(staging)
        if email is None:
            sys.exit("error: colab login failed or email not detected.")
        name = args.name or email
        if not re.match(r"^[\w.@-]+$", name):
            sys.exit(f"error: could not auto-detect valid account name ('{email}').")
        token = read_keyring_token(staging)
        if not token:
            sys.exit("error: OAuth succeeded but no token found in keyring file.")
        pix = _pix_store()
        if pix is None:
            sys.exit("error: cannot locate pix store module (cli/src/pix/pix).")
        with pix.store_lock():
            store = pix.load_store()
            for acct, provs in store.get("accounts", {}).items():
                if acct == name:
                    continue
                tok = (provs or {}).get("colab", {}).get("key")
                if tok and tok == token:
                    sys.exit(f"error: this Google login is already onboarded "
                             f"as pix account '{acct}'.")
            pix.store_colab_token(name, token)
        _promote_staging(staging, name)
        write_active_profile(name)
        print(f"Onboarded colab account '{name}' and marked active.")


def _promote_staging(staging, name):
    """Move the whole staging dir into place for the final account name."""
    src, dst = os.path.join(PIX_COLAB_DIR, staging), os.path.join(PIX_COLAB_DIR, name)
    try:
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        os.rename(src, dst)
    except OSError as e:
        sys.exit(f"error: promoting staged credentials failed: {e}")


def _run_colab_staged_email(staging):
    env = _account_env(staging)
    out = _run(_colab_cmd(["whoami"], staging), capture=True, check=False,
               env=env)
    text = ((out.stdout or "") + "\n" + (out.stderr or "")).strip()
    m = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text)
    return m.group(0) if m else None


def cmd_up(args):
    _colab()
    acct = _resolve_account(args)
    env = _account_env(acct)
    gpu = (args.gpu or "L4").upper()
    cmd = _colab_cmd(["new", "-s", args.name, "--gpu", gpu], acct)
    if args.high_mem:
        if gpu not in HIGHMEM_OK:
            print(f"note: --high-mem ignored for {gpu} (single shape).")
        else:
            cmd.append("--high-mem")
    _run(cmd, env=env)
    if args.mount_drive and not getattr(args, "no_drive", False):
        try:
            _run(_colab_cmd(["drivemount", "-s", args.name], acct), env=env)
            out = _run(_colab_cmd(["ssh", "-s", args.name, "--",
                                   "bash", "-lc", f"test -d '{DRIVE_DIR}'"], acct),
                       capture=True, check=False, env=env)
            if out.returncode != 0:
                raise RuntimeError(f"{DRIVE_DIR} not found after drivemount")
            print(f"Drive mounted: {DRIVE_DIR}")
        except (RuntimeError, SystemExit) as e:
            print(f"warn: Drive mount failed ({e}); falling back to VM-local /tmp/pixos_out.")
            print("hint: outputs will pull back over SSH into ~/pixos/media/inbox/.")
            _run(_colab_cmd(["ssh", "-s", args.name, "--",
                             "bash", "-lc", "mkdir -p /tmp/pixos_out"], acct),
                 capture=True, check=False, env=env)
        else:
            if acct:
                print("hint: if Drive approval fails with a 400 error, approve the URL "
                      "in an incognito window (Google authuser=0 issue on secondary accounts).")
    write_host_block(args.name, acct)
    if getattr(args, "expose_tailscale", False):
        print("note: --expose-tailscale recorded; run "
              "`pixos colab serve ... --expose-tailscale` to expose a port.")
    mark_session_started(args.name, acct)
    start_watchdog(args.name, getattr(args, "idle_stop", None),
                   getattr(args, "ttl", None), acct)
    host = _ssh_host(args.name, acct)
    print(f"Session '{args.name}' ready (GPU {gpu}).")
    print(f"SSH alias: {host}  (ssh {host})")
    print(f"Reminder: run `pixos colab down {args.name}` when done "
          f"to save compute units.")


def cmd_tunnel(args):
    _colab()
    remote = args.remote_port
    local = args.local_port or remote
    host = _ssh_host(args.name, _resolve_account(args))
    cmd = ["ssh", "-N", "-o", "ServerAliveInterval=30",
           "-L", f"{local}:localhost:{remote}", host]
    print(f"Forwarding localhost:{local} -> {host}:{remote} (Ctrl+C to stop).")
    try:
        subprocess.run(cmd)
    except KeyboardInterrupt:
        pass
    print("Tunnel closed.")


def cmd_fetch(args):
    """Pull remote path(s) via colab download, sanitized scp fallback."""
    _colab()
    acct = _resolve_account(args)
    env = _account_env(acct)
    dest = os.path.expanduser(args.local_path)
    if args.remote_path and any(ch in args.remote_path for ch in ("*", "?", "[")):
        os.makedirs(dest if os.path.isdir(dest) or not os.path.splitext(dest)[1]
                    else os.path.dirname(dest) or ".", exist_ok=True)
    r = _run(_colab_cmd(["download", "-s", args.name, args.remote_path, dest], acct),
              env=env, capture=True, check=False)
    if r.returncode == 0:
        print(f"fetched {args.remote_path} -> {dest}")
        return 0
    # Fallback: sanitized direct scp through the session SSH host.
    host = _ssh_host(args.name, acct)
    safe_remote = args.remote_path.replace("'", "'\\''")
    safe_dest = dest.replace("'", "'\\''")
    r2 = _run(["scp", "-o", "StrictHostKeyChecking=no",
               f"{host}:'{safe_remote}'", safe_dest],
              env=env, capture=True, check=False)
    if r2.returncode != 0:
        err = (r2.stderr or r.stderr or "")[-400:]
        sys.exit(f"error: fetch failed: {err}")
    print(f"fetched (scp fallback) {args.remote_path} -> {dest}")
    return 0


def cmd_exec(args):
    """Run a command on a live Colab session over the ControlMaster ssh host.

    Multiplexes over the single `colab ssh --proxy-mode` WebSocket so exec,
    --detach, polls, fetch, and tunnel never trip Colab's HTTP 429 limit.
    """
    _colab()
    acct = _resolve_account(args)
    env = _account_env(acct)
    host = _ssh_host(args.name, acct)
    if host not in _read_conf():
        write_host_block(args.name, acct)
    remote_cmd = list(args.cmd or [])
    if remote_cmd[:1] == ["--"]:
        remote_cmd = remote_cmd[1:]
    if getattr(args, "detach", False):
        log_path = getattr(args, "log", "/tmp/detached.log") \
            or "/tmp/detached.log"
        pid_path = getattr(args, "pid_file", "/tmp/detached.pid") \
            or "/tmp/detached.pid"
        py = (
            "import os, subprocess, sys, time; "
            f"cmd={json.dumps(remote_cmd)}; log={json.dumps(log_path)}; "
            f"pf={json.dumps(pid_path)}; "
            "os.makedirs(os.path.dirname(log) or '/tmp', exist_ok=True); "
            "os.makedirs(os.path.dirname(pf) or '/tmp', exist_ok=True); "
            "f=open(log, 'wb'); "
            "p=subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=f, "
            "stderr=subprocess.STDOUT, "
            "start_new_session=True, close_fds=True); "
            "f.close(); open(pf, 'w').write(str(p.pid)); "
            "time.sleep(2); rc=p.poll(); "
            "print(f'ALIVE:{p.pid}') if rc is None "
            "else (print(f'DEAD:{rc}'), sys.exit(1))"
        )
        _run(_ssh_exec_cmd(host, f"python3 -c {_shlex.quote(py)}"),
             timeout=45, env=env)
        return
    quoted = " ".join(_shlex.quote(a) for a in remote_cmd)
    r = _run(_ssh_exec_cmd(host, quoted),
             env=env, capture=False, check=False)
    return getattr(r, "returncode", 0)


def _wait_http(port, timeout=600):
    url = f"http://localhost:{port}/v1/models"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(10)
    return False


def burn_gate(gpu, assume_yes=False):
    rate = CU_PER_HR.get(gpu.upper(), 0)
    if gpu.upper() == "A100" or rate >= 5.0:
        print(f"cost check: {gpu.upper()} burns ~{rate} CU/hr.")
        if not confirm("Continue?", assume_yes):
            sys.exit("aborted: burn gate declined.")


def cmd_coder(args):
    _colab()
    name = "coder"
    acct = _resolve_account(args)
    if getattr(args, "pool", False):
        from colab.pool import pick_account
        auto = pick_account(sys.modules[__name__],
                            min_cu=getattr(args, "min_cu", 0.0) or 0.0)
        if auto:
            acct = None if auto == "default" else auto
            print(f"pool: routing coder to '{auto}'.")
    env = _account_env(acct)
    gpu = (args.gpu or "A100").upper()
    preflight_vram(gpu, args.model, getattr(args, "yes", False))
    burn_gate(gpu, getattr(args, "yes", False))
    _run(_colab_cmd(["new", "-s", name, "--gpu", gpu], acct), env=env)
    write_host_block(name, acct)
    print("Ensuring vllm is installed (may take a few minutes on first run)...")
    _run(_colab_cmd(["install", "-s", name, "vllm"], acct), timeout=600, env=env)
    serve = (_ssh_env_prefix() + f"nohup vllm serve '{args.model}' --port {args.port} "
             f"--enable-auto-tool-choice --tool-call-parser qwen3_coder "
             f"> /tmp/vllm.log 2>&1 &")
    _run(_colab_cmd(["ssh", "-s", name, "--", "bash", "-lc", serve], acct), env=env)
    host = _ssh_host(name, acct)
    tun = subprocess.Popen(
        ["ssh", "-N", "-o", "ServerAliveInterval=30",
         "-L", f"{args.port}:localhost:{args.port}", host])
    try:
        print(f"Waiting for vLLM on http://localhost:{args.port}/v1 ...")
        if not _wait_http(args.port):
            sys.exit("error: vLLM did not respond in time. "
                     "Check logs: colab ssh -s coder -- tail /tmp/vllm.log")
        print(f"Ready: http://localhost:{args.port}/v1 (model {args.model})")
        print("Point OpenCode/Pi baseURL at that endpoint. Ctrl+C when done.")
        signal.pause()
    except KeyboardInterrupt:
        pass
    finally:
        tun.terminate()
    keep = input("Keep session 'coder' warm? [y/N] ").strip().lower()
    if keep not in ("y", "yes"):
        kill_tunnels(name, acct)
        _run(_colab_cmd(["stop", "-s", name], acct), check=False, env=env)
        remove_host_block(name, acct)
        print("Session 'coder' stopped. Compute units saved.")
    else:
        print("Session 'coder' left running. "
              "Stop it later: pixos colab down coder")


def cmd_creative(args):
    _colab()
    acct = _resolve_account(args)
    env = _account_env(acct)
    _nd = getattr(args, "no_drive", False)
    up = argparse.Namespace(name="creative", gpu=args.gpu, high_mem=False,
                            mount_drive=not _nd,
                            no_drive=_nd,
                            account=acct)
    if getattr(args, "pool", False) and not getattr(args, "account", None):
        from colab.pool import route_parallel
        route = route_parallel(sys.modules[__name__],
                               min_cu=getattr(args, "min_cu", 0.0) or 0.0)
        if route["creative"]:
            acct = None if route["creative"] == "default" else route["creative"]
            up = argparse.Namespace(name="creative", gpu=args.gpu,
                                    high_mem=False, mount_drive=not _nd,
                                    no_drive=_nd,
                                    account=acct)
            print(f"pool: routing creative to '{route['creative']}'.")
    cmd_up(up)
    if args.comfyui:
        comfy_setup = (
            "test -d /content/ComfyUI || "
            "git clone https://github.com/comfyanonymous/ComfyUI /content/ComfyUI; "
            + _ssh_env_prefix() +
            "pip install -q -r /content/ComfyUI/requirements.txt; "
            "nohup python3 /content/ComfyUI/main.py --listen 127.0.0.1 --port 8188 "
            "> /tmp/comfyui.log 2>&1 &")
        _run(_colab_cmd(["ssh", "-s", "creative", "--", "bash", "-lc",
                         comfy_setup], acct), timeout=600, env=env)
        cmd_tunnel(argparse.Namespace(name="creative", remote_port=8188,
                                      local_port=8188, account=acct))
    else:
        cmd = _colab_cmd(["ssh", "-s", "creative", "--", "bash", "-lc",
                          f"cd '{CREATIVE_DIR}' && exec bash"], acct)
        os.execvp("colab", cmd)


def cmd_mux(args, use_exec=True):
    """Dedicated local tmux cockpit on its own socket (separate from trix_mux)."""
    hub = resolve_hub(getattr(args, "hub", None))
    if hub and use_exec:
        # attach straight to the hub's cockpit; tunnels live there
        os.execvp("ssh", ["ssh", "-t", hub, "pixos", "colab", "mux"]
                  + ([args.name] if getattr(args, "name", None) else []))
    _colab()
    if not shutil.which("tmux"):
        sys.exit("error: local `tmux` not found.")
    os.makedirs(os.path.dirname(TMUX_SOCKET), exist_ok=True)
    acct = _resolve_account(args)
    tmux = _tmux()
    if args.name:
        host = _ssh_host(args.name, acct)
        sess = host
        if subprocess.run(tmux + ["has-session", "-t", sess],
                          stderr=subprocess.DEVNULL).returncode != 0:
            log_file = "/tmp/comfyui.log" if args.name == "creative" else "/tmp/vllm.log"
            subprocess.run(tmux + ["new-session", "-d", "-s", sess, f"ssh {host}"], check=True)
            subprocess.run(tmux + ["split-window", "-h", "-t", sess,
                                   f"ssh {host} 'watch -n 2 nvidia-smi'"], check=True)
            subprocess.run(tmux + ["split-window", "-v", "-t", f"{sess}:0.1",
                                   f"ssh {host} 'tail -F {log_file} 2>/dev/null || bash'"],
                           check=True)
            subprocess.run(tmux + ["select-pane", "-t", f"{sess}:0.0"], check=True)
        if use_exec:
            os.execvp("tmux", tmux + ["attach", "-t", sess])
        subprocess.run(tmux + ["attach", "-t", sess])
        return
    names = [n for n, _ in _load_sessions(acct)]
    if not names:
        sys.exit("No active Colab sessions. Start one with `pixos colab up <name>`.")
    sess = f"colab-mux-{acct}" if acct else "colab-mux"
    subprocess.run(tmux + ["kill-session", "-t", sess], stderr=subprocess.DEVNULL)
    subprocess.run(tmux + ["new-session", "-d", "-s", sess,
                           f"ssh {_ssh_host(names[0], acct)}"], check=True)
    for n in names[1:]:
        subprocess.run(tmux + ["split-window", "-t", sess,
                               f"ssh {_ssh_host(n, acct)}"], check=True)
    subprocess.run(tmux + ["select-layout", "-t", sess, "tiled"], check=True)
    if use_exec:
        os.execvp("tmux", tmux + ["attach", "-t", sess])
    subprocess.run(tmux + ["attach", "-t", sess])


def cmd_whoami(args):
    _colab()
    acct = _resolve_account(args)
    out = _run(_colab_cmd(["whoami"], acct), capture=True, check=False,
               env=_account_env(acct))
    print((out.stdout or out.stderr or "").strip() or "Not authenticated.")


def _mux_panes():
    try:
        out = subprocess.run(_tmux() + ["list-panes", "-a", "-F", "#{pane_current_command}"],
                             capture_output=True, text=True).stdout
        return out
    except Exception:
        return ""


def cmd_doctor(args):
    from colab.account_scope import doctor_accounts
    report = doctor_accounts(hydrate=not getattr(args, "no_hydrate", False))
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2))
    else:
        for a in report["accounts"]:
            flag = "OK" if a["eligible_now"] else ",".join(a["issues"])
            print(f"{a['role']:8s} {a['slug']:28s} leases={a['active_leases']} cu_rem={a['daily_cu_remaining']:.2f} [{flag}]")
    return 0 if report["ok"] else 1


def cmd_status(args):
    acct = _resolve_account(args)
    loaded = _load_sessions(acct)
    try:
        out = subprocess.run(["pgrep", "-a", "ssh"], capture_output=True,
                             text=True).stdout
    except FileNotFoundError:
        out = ""
    panes = _mux_panes()
    sessions = []
    for n, gpu in loaded:
        host = _ssh_host(n, acct)
        ports = _forwarded_ports_for(host, out)
        attached = bool(ports) or host in panes
        up_s = session_uptime(n, acct)
        burn = round((up_s / 3600.0) * CU_PER_HR.get(gpu, 0), 2) if up_s else 0.0
        sessions.append({"name": n, "gpu": gpu, "ssh_host": host,
                         "forwarded_ports": ports, "active": True,
                         "attached": attached, "orphaned": not attached,
                         "uptime_s": up_s, "est_cu_burned": burn})
    if args.json:
        print(json.dumps({"sessions": sessions}, indent=2))
        return
    if not sessions:
        print("No active Colab sessions.")
        return
    for s in sessions:
        ports = ", ".join(s["forwarded_ports"]) or "-"
        flag = "  [ORPHANED: no tunnel/mux attached — run `pixos colab down %(n)s`]" % {"n": s["name"]} if s["orphaned"] else ""
        print(f"{s['name']} ({s['gpu'] or 'GPU'}): ssh {s['ssh_host']}  forwarded_ports={ports}{flag}")


def cmd_down(args):
    _colab()
    acct = _resolve_account(args)
    env = _account_env(acct)
    targets = []
    if getattr(args, "all", False):
        targets = [n for n, _ in _load_sessions(acct)]
        if not targets:
            text = _read_conf()
            pat = rf"^Host colab-{re.escape(acct)}-(\S+)\s*$" if acct else r"^Host colab-(\S+)\s*$"
            targets = re.findall(pat, text, flags=re.M)
    elif getattr(args, "name", None):
        targets = [args.name]
    else:
        sys.exit("error: specify a session name or --all.")
    if getattr(args, "idle", None) is not None:
        try:
            pgrep_out = subprocess.run(["pgrep", "-a", "ssh"], capture_output=True,
                                       text=True).stdout
        except FileNotFoundError:
            pgrep_out = ""
        panes = _mux_panes()
        keep = []
        for n in targets:
            host = _ssh_host(n, acct)
            if _forwarded_ports_for(host, pgrep_out) or host in panes:
                print(f"Session '{n}' is attached; skipping (--idle).")
            else:
                keep.append(n)
        targets = keep
        if not targets:
            print("No orphaned sessions to reap.")
            return
    for n in targets:
        clear_session_started(n, acct)
        kill_tunnels(n, acct)
        subprocess.run(["tmux", "-S", TMUX_SOCKET, "kill-session",
                        "-t", _ssh_host(n, acct)], stderr=subprocess.DEVNULL)
        _run(_colab_cmd(["stop", "-s", n], acct), check=False, env=env)
        remove_host_block(n, acct)
        print(f"Session '{n}' stopped. Compute units saved.")


HF_CACHE_REMOTE = "/tmp/hf_cache"


def _normalize_hf_repo(raw):
    """Turn HF URL (incl. /tree/main, spaces/, datasets/) into org/repo."""
    s = (raw or "").strip().rstrip("/")
    m = re.match(r"https?://(?:www\.)?huggingface\.co/(?:spaces/|datasets/)?([^/]+/[^/?#]+)", s)
    return m.group(1) if m else s


def _hf_token():
    """HF_TOKEN via ephemeral injector: env -> keyring -> bw -> keys.json (never printed)."""
    if os.environ.get("HF_TOKEN"):
        return os.environ["HF_TOKEN"]
    try:
        from colab.secrets import resolve_secret
        v = resolve_secret("HF_TOKEN")
        if v:
            return v
    except Exception:
        pass
    try:
        with open(os.path.join(REAL_HOME, ".config", "pix", "keys.json")) as f:
            store = json.load(f)
        acct = store.get("active", {}).get("huggingface")
        if acct:
            return store.get("accounts", {}).get(acct, {}).get("huggingface", {}).get("key", "")
    except Exception:
        pass
    return ""


def _ssh_env_prefix():
    tok = _hf_token()
    if tok:
        return "HF_TOKEN=" + tok + " "
    return ""


def load_workflows():
    """Merge DEFAULT_WORKFLOWS with user overrides in ~/.config/pix/colab/workflows.json."""
    wfs = {k: dict(v) for k, v in DEFAULT_WORKFLOWS.items()}
    try:
        with open(WORKFLOWS_FILE) as f:
            custom = json.load(f)
        if isinstance(custom, dict):
            wfs.update(custom)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return wfs


def probe_http_health(port, timeout=1.2):
    """Fast localhost probe: 'READY' if the API/portal responds, else 'BOOTING'."""
    try:
        path = "/v1/models" if int(port) == 8000 else ("/system_stats" if int(port) == 8188 else "/")
    except (ValueError, TypeError):
        return "BOOTING"
    try:
        with urllib.request.urlopen(f"http://localhost:{port}{path}", timeout=timeout) as r:
            return "READY" if r.status < 500 else "BOOTING"
    except Exception:
        return "BOOTING"


def start_detached_tunnel(name, remote_port, local_port=None, account=None):
    """Spawn a detached SSH -L port forward and return immediately."""
    local = local_port or remote_port
    host = _ssh_host(name, account)
    subprocess.Popen(
        ["ssh", "-f", "-N", "-o", "ServerAliveInterval=30",
         "-o", "ExitOnForwardFailure=yes",
         "-L", f"{local}:localhost:{remote_port}", host],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _hf_model_meta_stdlib(repo):
    """Stdlib HF Hub metadata fetch (zero third-party packages)."""
    import urllib.error  # noqa: F401 (re-exported for callers catching HTTPError)
    url = f"https://huggingface.co/api/models/{repo}?blobs=true"
    req = urllib.request.Request(url, headers={"User-Agent": "pixos-colab/1.0"})
    tok = _hf_token()
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode())
    siblings = data.get("siblings") or []
    st = [s for s in siblings if (s.get("rfilename") or "").endswith(".safetensors")]
    total = sum(s.get("size", 0) or 0 for s in (st or siblings))
    gb = total / 1e9
    tags = data.get("tags") or []
    lic = next((t.split(":", 1)[1] for t in tags if t.startswith("license:")), "unknown")
    if lic == "unknown" and isinstance(data.get("cardData"), dict):
        lic = data["cardData"].get("license", "unknown")
    fit = next((g for g, v in sorted(GPU_VRAM_GB.items(), key=lambda kv: kv[1])
                if v >= gb * 1.25), "H100+")
    return {
        "repo": repo,
        "pipeline": data.get("pipeline_tag") or "unknown",
        "license": lic,
        "commercial_safe": (lic or "").lower() in ("apache-2.0", "mit", "bsd-3-clause",
                                                   "bsd-2-clause", "cc0-1.0", "cc-by-4.0"),
        "gated": bool(data.get("gated")),
        "size_gb": round(gb, 1),
        "gpu": fit,
    }


def cmd_model(args):
    """Local pre-flight (stdlib): license, gated access + chrome-box unlock, size -> GPU."""
    import urllib.error
    repo = _normalize_hf_repo(args.repo)
    try:
        meta = _hf_model_meta_stdlib(repo)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            url = f"https://huggingface.co/{repo}"
            print(f"Gated/private repo ({e.code}): {url}")
            if _chromebox(["open", "hf_main", url]):
                print("Opened model card in chrome-box (hf_main) — click Agree, then retry.")
            sys.exit(1)
        sys.exit(f"error: HF API returned {e.code} for '{repo}'")
    except Exception as e:
        sys.exit(f"error: cannot inspect '{repo}': {e}")
    rate = CU_PER_HR.get(meta["gpu"], 0)
    print(f"repo:     {meta['repo']}  [{meta['pipeline']}]")
    print(f"license:  {meta['license']}  {'(commercial-safe)' if meta['commercial_safe'] else '(CHECK TERMS!)'}")
    print(f"size:     ~{meta['size_gb']:.1f} GB safetensors  (gated={meta['gated']})")
    print(f"best GPU: {meta['gpu']}" + (f" (~{rate} CU/hr)" if rate else ""))
    if args.json:
        print(json.dumps(meta, indent=2))


def cmd_pull(args):
    """Fast hf download straight to Colab VM NVMe (never to Drive)."""
    _colab()
    acct = _resolve_account(args)
    repo = _normalize_hf_repo(args.repo)
    inc = f"--include '{args.include}'" if args.include else ""
    dest = f"{HF_CACHE_REMOTE}/{repo.replace('/', '__')}"
    cmd = (f"HF_HOME={HF_CACHE_REMOTE} {_ssh_env_prefix()}"
           f"hf download '{repo}' {inc} --local-dir {dest}".replace("  ", " "))
    _run(_colab_cmd(["ssh", "-s", args.session, "--", "bash", "-lc", cmd], acct),
         timeout=600, env=_account_env(acct))
    print(f"Hydrated {repo} on session '{args.session}' under {HF_CACHE_REMOTE}.")


def cmd_serve(args):
    """Launch a workflow recipe or HF repo -> live API/portal (reuses ComfyUI + logs boot time)."""
    try:
        from colab.telemetry import record_boot, format_duration
    except ImportError:
        from telemetry import record_boot, format_duration
    _colab()
    acct = _resolve_account(args)
    env = _account_env(acct)
    wfs = load_workflows()
    t0 = time.time()
    if args.target in wfs:
        wf = wfs[args.target]
        repo, runtime = wf.get("repo"), wf["runtime"]
        sess = args.session or ("comfyui" if runtime == "comfyui" else args.target)
        gpu = (args.gpu or wf["gpu"]).upper()
        port = args.port or wf["port"]
    else:
        repo = _normalize_hf_repo(args.target)
        meta = _hf_model_meta_stdlib(repo)
        runtime = "vllm" if meta["pipeline"] == "text-generation" else "comfyui"
        gpu = (args.gpu or (meta["gpu"] if meta["gpu"] in GPUS else "A100")).upper()
        port = args.port or (8000 if runtime == "vllm" else 8188)
        sess = args.session or ("comfyui" if runtime == "comfyui" else re.sub(r"[^a-zA-Z0-9_-]", "-", repo.split("/")[-1].lower())[:18])
    live_names = {n for n, _ in _load_sessions(acct)}
    reused = (runtime == "comfyui" and sess in live_names)
    if not reused:
        burn_gate(gpu, getattr(args, "yes", False))
        cmd_up(argparse.Namespace(name=sess, gpu=gpu, high_mem=False,
                                  mount_drive=bool(getattr(args, "mount_drive", False)
                                      and not getattr(args, "no_drive", False)),
                                  no_drive=getattr(args, "no_drive", False),
                                  account=acct))
    t_vm = time.time() - t0
    ok = True
    try:
        if runtime == "vllm":
            _run(_colab_cmd(["install", "-s", sess, "vllm"], acct), timeout=600, env=env)
            launch = (_ssh_env_prefix() + f"nohup vllm serve '{repo}' --port {port} --enforce-eager "
                      "--enable-auto-tool-choice --tool-call-parser qwen3_coder > /tmp/vllm.log 2>&1 &")
            _run(_colab_cmd(["ssh", "-s", sess, "--", "bash", "-lc", launch], acct), timeout=600, env=env)
        elif runtime == "llama-server":
            launch = ("command -v llama-server >/dev/null || "
                      "(curl -fsSL https://github.com/ggml-org/llama.cpp/releases/latest/download/llama-server -o /tmp/llama-server && chmod +x /tmp/llama-server); "
                      f"nohup /tmp/llama-server --hf-repo '{repo}' --port {port} > /tmp/llama.log 2>&1 &")
            _run(_colab_cmd(["ssh", "-s", sess, "--", "bash", "-lc", launch], acct), timeout=600, env=env)
        elif runtime == "comfyui":
            if not reused:
                from colab.comfy import comfy_bootstrap_cmd
                _comfy_dir = "/tmp/pixos_out/comfy" if getattr(args, "no_drive", False) \
                    else f"{CREATIVE_DIR}/comfy"
                _run(_colab_cmd(["ssh", "-s", sess, "--", "bash", "-lc",
                                 comfy_bootstrap_cmd(_comfy_dir, port)], acct),
                     timeout=600, env=env)
            if repo:
                cmd_pull(argparse.Namespace(session=sess, repo=repo, include="*.safetensors", account=acct))
    except SystemExit:
        ok = False
        raise
    finally:
        t_total = time.time() - t0
        record_boot(args.target, repo, runtime, gpu, acct,
                    {"vm_s": t_vm, "install_s": max(0.0, t_total - t_vm), "total_s": t_total},
                    ok=ok, reused=reused)
    start_detached_tunnel(sess, port, port, account=acct)
    if getattr(args, "expose_tailscale", False):
        try:
            from colab.tailscale_share import (
                expose_port, register_session_token, token_preview,
            )
        except ImportError:
            from tailscale_share import (
                expose_port, register_session_token, token_preview,
            )
        info = expose_port(port, sess)
        token = register_session_token(info["endpoint"])
        print(f"Fleet endpoint: {info['endpoint']} "
              f"(bearer {token_preview(token)})")
    start_watchdog(sess, getattr(args, "idle_stop", None),
                   getattr(args, "ttl", None), acct)
    tag = "Reused" if reused else "Booted"
    print(f"{tag} '{sess}' ({runtime}) in {format_duration(time.time() - t0)} -> http://localhost:{port}"
          + ("/v1" if port == 8000 else ""))


def cmd_open(args):
    """Open a session's portal (or Colab URL) in chrome-box."""
    hub = resolve_hub(getattr(args, "hub", None))
    if hub:
        # resolve the port on the hub, chain the tailnet hop, open locally
        out = subprocess.run(hub_ssh_cmd(hub, ["status", "--json"]),
                             capture_output=True, text=True)
        try:
            sessions = json.loads(out.stdout or "{}").get("sessions", [])
        except (json.JSONDecodeError, ValueError):
            sessions = []
        name = args.session or (sessions[0]["name"] if sessions else None)
        if not name:
            sys.exit("No active Colab sessions on hub.")
        row = next((s for s in sessions if s["name"] == name), None)
        ports = (row or {}).get("forwarded_ports", [])
        if not ports:
            sys.exit(f"No forwarded port for '{name}' on hub.")
        ensure_tailnet_tunnel(hub, int(ports[0]))
        url = f"http://localhost:{ports[0]}"
        if _chromebox(["open", f"colab_{_resolve_account(args) or 'default'}", url]):
            print(f"Opened {url} in chrome-box (via hub {hub}).")
        else:
            print(url)
        return
    _colab()
    acct = _resolve_account(args)
    name = args.session
    if not name:
        names = [n for n, _ in _load_sessions(acct)]
        if not names:
            sys.exit("No active Colab sessions.")
        name = names[0]
    host = _ssh_host(name, acct)
    try:
        pgrep_out = subprocess.run(["pgrep", "-a", "ssh"], capture_output=True,
                                   text=True).stdout
    except FileNotFoundError:
        pgrep_out = ""
    ports = _forwarded_ports_for(host, pgrep_out)
    if ports:
        url = f"http://localhost:{ports[0]}"
    else:
        out = _run(_colab_cmd(["url", "-s", name], acct), capture=True,
                   check=False, env=_account_env(acct))
        m = re.search(r"https?://\S+", (out.stdout or "") + " " + (out.stderr or ""))
        if not m:
            sys.exit("No forwarded port or Colab URL found.")
        url = m.group(0)
    if _chromebox(["open", f"colab_{acct or 'default'}", url]):
        print(f"Opened {url} in chrome-box.")
    else:
        print(url)


def get_account_cu_balance(account=None, max_age=60):
    """Return float CU balance for `account` from `colab usage` (cached 60s)."""
    cache_path = os.path.join(PIX_COLAB_DIR, account or "default", "usage_cache.json")
    try:
        if os.path.isfile(cache_path):
            cached = json.load(open(cache_path))
            if time.time() - float(cached.get("ts", 0)) < max_age:
                return cached.get("cu")
    except Exception:
        pass
    if not shutil.which("colab"):
        return None
    try:
        out = subprocess.run(
            _colab_cmd(["usage"], account),
            capture_output=True, text=True, timeout=8,
            env=_account_env(account),
        )
        text = (out.stdout or "") + " " + (out.stderr or "")
        m = re.search(r"(\d+(?:\.\d+)?)\s*(?:compute\s+units?|CU|units?)", text, re.I)
        val = float(m.group(1)) if m else None
    except Exception:
        val = None
    try:
        os.makedirs(os.path.dirname(cache_path), mode=0o700, exist_ok=True)
        with open(cache_path, "w") as f:
            json.dump({"ts": time.time(), "cu": val}, f)
    except OSError:
        pass
    return val


def _all_known_accounts():
    from colab.colab_tui import _discover_accounts
    return _discover_accounts(sys.modules[__name__])


def cmd_pool(args):
    """Show pooled account ranking + coder/creative parallel routing."""
    from colab.pool import rank_accounts, route_parallel
    mod = sys.modules[__name__]
    min_cu = getattr(args, "min_cu", 0.0) or 0.0
    rows = rank_accounts(mod, min_cu=min_cu)
    route = route_parallel(mod, min_cu=min_cu)
    if getattr(args, "json", False):
        print(json.dumps({"min_cu": min_cu, "accounts": rows,
                          "route": route}, indent=2))
        return
    print(f"{'ACCOUNT':<20} {'BALANCE':>9} {'SESS':>4} {'BURN/HR':>8}  ELIGIBLE")
    for r in rows:
        bal = f"{r['cu_balance']:.1f} CU" if r["cu_balance"] is not None else "n/a"
        ok = "yes" if r["eligible"] else "NO (< floor)"
        print(f"{r['account']:<20} {bal:>9} {r['active_sessions']:>4} "
              f"{r['burn_cu_hr']:>7.1f}  {ok}")
    shared = " (shared VM — single account)" if route.get("shared") else ""
    print(f"\nroute: coder -> {route['coder']}, "
          f"creative -> {route['creative']}{shared}")


def cmd_quota(args):
    """Multi-account CU balance, active GPU burn, and remaining runway."""
    if getattr(args, "account", None):
        accts = [args.account]
    else:
        accts = _all_known_accounts()
    import threading
    fresh = getattr(args, "fresh", False)

    def _fetch(a, out, idx):
        a_arg = None if a == "default" else a
        try:
            cu = get_account_cu_balance(a_arg, max_age=0 if fresh else 60)
        except Exception:
            cu = None
        try:
            sessions = _load_sessions(a_arg)
        except Exception:
            sessions = []
        burn = round(sum(CU_PER_HR.get(g, 0) for _, g in sessions), 2)
        out[idx] = {
            "account": a, "cu_balance": cu,
            "active_sessions": len(sessions),
            "gpus": [g or "GPU" for _, g in sessions],
            "burn_cu_hr": burn,
            "runway_hrs": round(cu / burn, 1) if (cu is not None and burn > 0) else None,
            "l4_hrs_left": round(cu / CU_PER_HR["L4"], 1) if cu is not None else None,
            "a100_hrs_left": round(cu / CU_PER_HR["A100"], 1) if cu is not None else None,
        }

    out = [None] * len(accts)
    threads = [threading.Thread(target=_fetch, args=(a, out, i), daemon=True)
               for i, a in enumerate(accts)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=25)
    rows = [r for r in out if r is not None]
    if getattr(args, "json", False):
        print(json.dumps({"accounts": rows}, indent=2))
        return
    print(f"{'ACCOUNT':<20} {'BALANCE':>9} {'ACTIVE':>6} {'BURN/HR':>8} {'L4 HRS':>7} {'A100 HRS':>8}")
    for r in rows:
        bal = f"{r['cu_balance']:.1f} CU" if r["cu_balance"] is not None else "n/a"
        l4 = f"{r['l4_hrs_left']:.0f}h" if r["l4_hrs_left"] is not None else "-"
        a1 = f"{r['a100_hrs_left']:.0f}h" if r["a100_hrs_left"] is not None else "-"
        print(f"{r['account']:<20} {bal:>9} {r['active_sessions']:>6} "
              f"{r['burn_cu_hr']:>7.1f} {l4:>7} {a1:>8}")


def cmd_matrix(args):
    """Print Model x Runtime x GPU matrix (✓ measured, ~ estimate, ✗ OOM)."""
    from colab.telemetry import build_matrix
    gpus = (args.gpu.upper(),) if getattr(args, "gpu", None) else ("T4", "L4", "A100")
    rows = build_matrix(load_workflows(), GPU_VRAM_GB, CU_PER_HR, gpus=gpus)
    if getattr(args, "json", False):
        print(json.dumps({"gpus": list(gpus), "cu_per_hr": CU_PER_HR, "rows": rows}, indent=2))
        return
    hdr = f"{'WORKFLOW':<13} {'RUNTIME':<12} " + " ".join(f"{g:<16}" for g in gpus) + " LICENSE"
    print(hdr)
    for r in rows:
        cols = " ".join(f"{r['cells'][g]['label']:<16}" for g in gpus)
        print(f"{r['workflow']:<13} {r['runtime']:<12} {cols} {r['license']}")
    print("\nLegend: ✓ measured (cold/warm avg from boot_history.jsonl) | ~ estimate | ✗ OOM")


def cmd_import(args):
    """Import an HF model into the registry with adaptation/safety markers."""
    _colab()
    try:
        from colab.registry import import_hf_model
    except ImportError:
        from registry import import_hf_model
    entry = import_hf_model(sys.modules[__name__], args.repo,
                            explicit_markers=args.mark, notes=args.notes or "")
    flag = "  [fictional_only=True]" if entry["fictional_only"] else ""
    print(f"Imported {entry['repo']}  [{entry['pipeline']}]  "
          f"{','.join(entry['markers'])}{flag}")
    print(f"  size ~{entry['size_gb']:.1f} GB  -> {entry['recommended_gpu']}  "
          f"license {entry['license']}"
          f"{' (commercial-safe)' if entry['commercial_safe'] else ''}")
    if args.json:
        print(json.dumps(entry, indent=2))


def cmd_catalog(args):
    """Query the model registry (table or --json for downstream tools)."""
    try:
        from colab.registry import query_registry
    except ImportError:
        from registry import query_registry
    models = query_registry(marker=args.marker, pipeline=args.pipeline,
                            commercial_only=args.commercial)
    if args.json:
        print(json.dumps({"models": models}, indent=2))
        return
    if not models:
        print("Registry is empty. Import with: pixos colab import <hf-url-or-repo>")
        return
    print(f"{'REPO':<38} {'PIPELINE':<14} {'MARKERS':<22} {'SIZE':>7} {'GPU':<5} LICENSE")
    for m in models:
        print(f"{m['repo']:<38} {m.get('pipeline', '?'):<14} "
              f"{','.join(m.get('markers', [])):<22} "
              f"{m.get('size_gb', 0):>6.1f}G {m.get('recommended_gpu', '?'):<5} "
              f"{m.get('license', '?')}")


def cmd_history(args):
    """Show historical boot times across workflows, runtimes, and GPUs."""
    try:
        from colab.telemetry import summarize_boots, format_duration
    except ImportError:
        from telemetry import summarize_boots, format_duration
    summary = summarize_boots(workflow=getattr(args, "workflow", None))
    if getattr(args, "json", False):
        print(json.dumps({f"{k[0]}|{k[1]}|{k[2]}": v for k, v in summary.items()}, indent=2))
        return
    if not summary:
        print("No boot history recorded yet.")
        return
    print(f"{'WORKFLOW':<14} {'RUNTIME':<12} {'GPU':<5} {'RUNS':>4} {'AVG':>7} {'LAST':>7} {'OK%':>5}")
    for (wf, rt, gpu), st in sorted(summary.items()):
        print(f"{wf:<14} {rt:<12} {gpu:<5} {st['runs']:>4} "
              f"{format_duration(st['avg_s']):>7} {format_duration(st['last_s']):>7} {st['ok_pct']:>4}%")


def _live_vllm_model(port, fallback):
    # 127.0.0.1 (never localhost: avoids IPv6 ::1 vs ssh -L 127.0.0.1
    # mismatch) + no-proxy opener (local proxy env vars must not stall env).
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/v1/models", timeout=2) as r:
            data = json.loads(r.read().decode()).get("data") or []
            if data and data[0].get("id"):
                return data[0]["id"]
    except Exception:
        pass
    return fallback


def cmd_env(args):
    port = getattr(args, "port", 8000)
    model = _live_vllm_model(port, getattr(args, "model", "Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8"))
    base_url = f"http://127.0.0.1:{port}/v1"

    oc_block = {
        "npm": "@ai-sdk/openai-compatible",
        "name": "Colab vLLM",
        "options": {"baseURL": base_url, "apiKey": "colab"},
        "models": {model: {"name": f"{model.split('/')[-1]} (Colab)"}},
    }
    pi_block = {
        "baseUrl": base_url,
        "api": "openai-completions",
        "apiKey": "colab",
        "models": [{"id": model, "name": f"{model.split('/')[-1]} (Colab)",
                    "contextWindow": 131072, "maxTokens": 16384}],
    }

    if not getattr(args, "apply", False):
        print("# ~/.config/opencode/opencode.json -> provider.colab:")
        print(json.dumps({"provider": {"colab": oc_block}}, indent=2))
        print("\n# ~/.pi/agent/models.json -> providers.colab:")
        print(json.dumps({"providers": {"colab": pi_block}}, indent=2))
        print("\nTip: run `pixos colab env --apply` to merge both configs automatically.")
        return

    targets = [
        (os.path.join(REAL_HOME, ".config", "opencode", "opencode.json"), "provider", oc_block),
        (os.path.join(REAL_HOME, ".pi", "agent", "models.json"), "providers", pi_block),
    ]
    for path, root_key, block in targets:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        cur = {}
        backed = False
        if os.path.isfile(path):
            shutil.copy2(path, path + ".bak")
            backed = True
            try:
                with open(path) as f:
                    cur = json.load(f)
            except json.JSONDecodeError as e:
                sys.exit(f"error: {path} is not valid JSON ({e}); left untouched (backup at {path}.bak).")
        cur.setdefault(root_key, {})["colab"] = block
        with open(path, "w") as f:
            json.dump(cur, f, indent=2)
            f.write("\n")
        if backed:
            print(f"Updated {path} (backup: {path}.bak)")
        else:
            print(f"Created {path} (no prior file, no backup needed)")
    print(f"\nLaunch OpenCode: opencode -m colab/{model}")
    print(f"Launch Pi:       pi --provider colab --model {model}")


def _add_account_arg(p):
    p.add_argument("-a", "--account", default=argparse.SUPPRESS,
                   help="colab account profile (default: global login)")


def build_parser():
    p = argparse.ArgumentParser(prog="pixos colab",
                                description="Google Colab GPU runtimes as "
                                            "ephemeral PixOS nodes.")
    p.add_argument("-a", "--account", default=None,
                   help="colab account profile (default: global login)")
    p.add_argument("--hub", default=None, metavar="HOST",
                   help="tailnet hub node owning live sessions (or PIX_COLAB_HUB)")
    sub = p.add_subparsers(dest="colab_cmd", required=False)

    tu = sub.add_parser("tui", help="Interactive multi-account GPU dashboard.")
    tu.add_argument("--pane", default="runtimes",
                    choices=["runtimes", "history", "flows"],
                    help="initial pane focus (default: runtimes)")
    tu.add_argument("--prefill", default=None,
                    help="prefill the input bar with this text/URL")
    tu.add_argument("--focus-job", default=None, metavar="ID",
                    help="pre-select this flow job in the flows pane")
    tu.add_argument("--watch-job", default=None, metavar="ID",
                    help="auto-exit once this job's stages all settle")
    tu.add_argument("--snapshot", action="store_true",
                    help="print headless 3-pane JSON snapshot and exit")
    _add_account_arg(tu)
    tu.set_defaults(func=lambda a: __import__(
        "colab.colab_tui", fromlist=["run_tui"]).run_tui(
        sys.modules[__name__], _resolve_account(a), hub=getattr(a, "hub", None),
        initial_pane=a.pane, prefill=a.prefill,
        focus_job=a.focus_job, watch_job=a.watch_job,
        snapshot=a.snapshot))

    tc = sub.add_parser("tui-ctl", help="Control a running colab TUI over IPC.")
    tc.add_argument("cmd", choices=["focus", "feedback", "inject",
                                    "switch-account", "refresh", "snapshot"],
                    help="control command")
    tc.add_argument("value", nargs="?", default=None,
                    help="pane name / message / text / account")
    tc.add_argument("--kind", default="dim", choices=["dim", "ok", "warn"],
                    help="feedback severity (feedback only)")
    tc.set_defaults(func=lambda a: print(__import__("json").dumps(__import__(
        "colab.colab_tui", fromlist=["tui_ctl_send"]).tui_ctl_send(
        {"cmd": ("switch_account" if a.cmd == "switch-account" else a.cmd),
         **({"pane": a.value} if a.cmd == "focus" else {}),
         **({"msg": a.value or "", "kind": a.kind} if a.cmd == "feedback" else {}),
         **({"text": a.value or ""} if a.cmd == "inject" else {}),
         **({"account": a.value} if a.cmd == "switch-account" else {})}),
        indent=2)))

    def _agentic_func(name):
        def _run(a):
            import argparse as _ap2
            mod = __import__("colab.agentic", fromlist=["main"])
            fn = getattr(mod, name)
            # Collect only the agentic flags; drop parser/bridge attrs.
            kw = {k: v for k, v in vars(a).items()
                  if k not in ("func", "colab_cmd", "account", "hub")}
            return fn(_ap2.Namespace(**kw))
        return _run

    cr = sub.add_parser("create", help="Create an asset from a URL via agentic pipeline.")
    cr.add_argument("url", help="source URL (model, image, video)")
    cr.add_argument("-i", "--instruction", default=None, help="build instruction")
    cr.add_argument("--instruction-file", default=None, help="instruction file path")
    cr.add_argument("--negative", default=None, help="negative prompt")
    cr.add_argument("--style", default=None, help="style preset")
    cr.add_argument("--engine", default="godot",
                    choices=["godot", "unity", "unreal", "go-narrative", "raw"],
                    help="target engine (default: godot)")
    cr.add_argument("--asset-type", default="prop-3d",
                    choices=["concept-2d", "texture", "prop-3d", "cutscene", "character"],
                    help="asset type (default: prop-3d)")
    cr.add_argument("--poly-budget", type=int, default=None, metavar="INT",
                    help="polygon budget")
    cr.add_argument("--seamless", action="store_true", help="seamless tiling")
    cr.add_argument("--backend", default="auto", help="backend (default: auto)")
    cr.add_argument("--gpu", default=None, help="GPU override")
    cr.add_argument("--port", type=int, default=8188, help="serve port (default: 8188)")
    cr.add_argument("--seed", type=int, default=42, help="seed (default: 42)")
    cr.add_argument("--name", default=None, help="asset name")
    cr.add_argument("--set", action="append", default=None, dest="set_",
                    help="repeatable NodeClass.field=value")
    cr.add_argument("--push-peer", action="store_true", help="push to peer")
    cr.add_argument("--on-gate", default="exit", choices=["exit", "auto"],
                    help="gate behavior (default: exit)")
    cr.add_argument("--max-cu", type=float, default=None, metavar="FLOAT",
                    help="max CU spend")
    cr.add_argument("--auto-down", action="store_true", help="auto stop runtime")
    cr.add_argument("--hydrate", action="store_true", help="hydrate outputs")
    cr.add_argument("--notebook", action="store_true", help="write notebook")
    cr.add_argument("--plan", action="store_true", help="plan only")
    cr.add_argument("--enqueue-only", action="store_true", help="enqueue only")
    cr.add_argument("--fictional-only", action="store_true", help="fictional-only")
    cr.add_argument("--no-drive", action="store_true",
                    help="skip Drive mount; VM writes to /tmp/pixos_out, pulls back over SSH")
    cr.add_argument("--mount-drive", action="store_true",
                    help="explicitly mount Drive (default off for headless/ndjson runs)")
    cr.add_argument("--json", action="store_true", help="JSON output")
    cr.add_argument("--ndjson", action="store_true", help="NDJSON output")
    _add_account_arg(cr)
    cr.set_defaults(func=_agentic_func("cmd_create"))

    iu = sub.add_parser("inspect-url", help="Deep-inspect a URL (agentic).")
    iu.add_argument("url", help="URL to inspect")
    iu.add_argument("--json", action="store_true", help="JSON output")
    iu.set_defaults(func=_agentic_func("inspect_url_deep"))

    sc = sub.add_parser("schema", help="Export the agentic tool schema.")
    sc.add_argument("--format", default="json", choices=["json", "openai"],
                    help="schema format (default: json)")
    sc.set_defaults(func=_agentic_func("export_tool_schema"))

    bd = sub.add_parser("bundle", help="Bundle a job's outputs to a directory.")
    bd.add_argument("job_id", help="job id")
    bd.add_argument("--out", required=True, help="output directory")
    bd.set_defaults(func=_agentic_func("bundle_job"))

    u = sub.add_parser("up", help="Allocate a named Colab session.")
    u.add_argument("name", help="session name")
    u.add_argument("--gpu", default="L4", choices=list(GPUS), help="GPU type (default: L4)")
    u.add_argument("--high-mem", action="store_true", help="high-RAM shape (T4/A100 only)")
    u.add_argument("--mount-drive", action="store_true",
                   help="mount Google Drive and verify collab creative dir")
    u.add_argument("--no-drive", action="store_true",
                   help="skip Drive mount; fall back to /tmp/pixos_out + SSH pull")
    u.add_argument("--idle-stop", type=int, default=None, metavar="MIN",
                   help="auto-stop GPU after MIN idle minutes (<=2%% util)")
    u.add_argument("--ttl", type=int, default=None, metavar="MIN",
                   help="auto-stop GPU after MIN minutes total")
    u.add_argument("--expose-tailscale", action="store_true",
                   help="expose session port on the tailnet with bearer token auth")
    _add_account_arg(u)
    u.set_defaults(func=cmd_up)

    ex = sub.add_parser("exec", help="Run a command on a live Colab session (nvidia-smi, logs, ls).")
    ex.add_argument("name", help="session name")
    ex.add_argument("cmd", nargs=argparse.REMAINDER,
                    help="command + args (prefix with -- to separate)")
    ex.add_argument("--detach", action="store_true",
                    help="launch remote command detached (close_fds=True, "
                    "returns immediately with ALIVE:<pid>)")
    ex.add_argument("--log", default="/tmp/detached.log",
                    help="remote log path when --detach is set")
    ex.add_argument("--pid-file", default="/tmp/detached.pid",
                    help="remote PID file path when --detach is set")
    _add_account_arg(ex)
    ex.set_defaults(func=cmd_exec)

    ft = sub.add_parser("fetch", help="Pull remote file(s) from a session to local disk.")
    ft.add_argument("session", help="session name")
    ft.add_argument("remote_path", help="remote path (file or glob)")
    ft.add_argument("local_path", help="local destination file or directory")
    _add_account_arg(ft)
    ft.set_defaults(func=cmd_fetch)

    t = sub.add_parser("tunnel", help="Private SSH local port forward.")
    t.add_argument("name", help="session name")
    t.add_argument("remote_port", type=int, help="remote port on the VM")
    t.add_argument("local_port", type=int, nargs="?", help="local port (default: same as remote)")
    _add_account_arg(t)
    t.set_defaults(func=cmd_tunnel)

    c = sub.add_parser("coder", help="vLLM coding endpoint on session coder.")
    c.add_argument("--gpu", default="A100", choices=["L4", "A100"],
                   help="GPU type (default: A100)")
    c.add_argument("--model", default="Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8",
                   help="HF model id")
    c.add_argument("--port", type=int, default=8000, help="local port")
    c.add_argument("-y", "--yes", action="store_true",
                   help="skip VRAM/burn confirmations (scripts)")
    c.add_argument("--pool", action="store_true",
                   help="auto-route to the richest-CU account")
    c.add_argument("--min-cu", type=float, default=20.0,
                   help="CU floor for pool eligibility (default: 20)")
    _add_account_arg(c)
    c.set_defaults(func=cmd_coder)

    cr = sub.add_parser("creative", help="Drive-backed creative session.")
    cr.add_argument("--gpu", default="L4", choices=["L4", "A100"], help="GPU type (default: L4)")
    cr.add_argument("--comfyui", action="store_true",
                    help="start ComfyUI and forward localhost:8188")
    cr.add_argument("--pool", action="store_true",
                    help="auto-route creative to the next-richest CU account")
    cr.add_argument("--min-cu", type=float, default=20.0,
                    help="CU floor for pool eligibility (default: 20)")
    cr.add_argument("--no-drive", action="store_true",
                    help="skip Drive mount; fall back to /tmp/pixos_out + SSH pull")
    _add_account_arg(cr)
    cr.set_defaults(func=cmd_creative)

    m = sub.add_parser("mux", help="Dedicated tmux cockpit for Colab GPU sessions.")
    m.add_argument("name", nargs="?", default=None,
                   help="session name for 3-pane GPU cockpit (omit to tile all active)")
    _add_account_arg(m)
    m.set_defaults(func=cmd_mux)

    w = sub.add_parser("whoami", help="Show active authenticated Google account.")
    _add_account_arg(w)
    w.set_defaults(func=cmd_whoami)

    au = sub.add_parser("auth", help="Manage pix-backed Colab OAuth accounts.")
    au.add_argument("auth_action", choices=["add"], help="auth action")
    au.add_argument("name", nargs="?", default=None,
                    help="pix account name (default: auto-detect from login)")
    au.set_defaults(func=cmd_auth)

    s = sub.add_parser("status", help="List active sessions and tunnels.")
    s.add_argument("--json", action="store_true", help="print JSON output")
    _add_account_arg(s)
    s.set_defaults(func=cmd_status)

    doc = sub.add_parser("doctor", help="0-CU preflight check across scoped Colab accounts.")
    doc.add_argument("--json", action="store_true", help="print JSON output")
    doc.add_argument("--no-hydrate", action="store_true", help="skip keyring_pass.cfg hydration")
    doc.set_defaults(func=cmd_doctor)

    d = sub.add_parser("down", help="Stop session(s) and save compute units.")
    d.add_argument("name", nargs="?", default=None, help="session name")
    d.add_argument("--all", action="store_true", help="stop all sessions")
    d.add_argument("--idle", type=int, default=None, metavar="MIN",
                   help="only stop sessions with no tunnel/mux attached (orphans)")
    _add_account_arg(d)
    d.set_defaults(func=cmd_down)

    mo = sub.add_parser("model", help="Pre-flight a Hub model (license/access/size -> GPU).")
    mo.add_argument("repo", help="Hub repo id or URL (e.g. Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8)")
    mo.add_argument("--json", action="store_true", help="print JSON output")
    mo.set_defaults(func=cmd_model)

    pl = sub.add_parser("pull", help="Fast hf download to Colab VM NVMe.")
    pl.add_argument("session", help="target Colab session")
    pl.add_argument("repo", help="Hub repo id or URL")
    pl.add_argument("--include", default=None,
                    help="include glob, e.g. '*fp8*.safetensors' (default: all)")
    _add_account_arg(pl)
    pl.set_defaults(func=cmd_pull)

    sv = sub.add_parser("serve", help="Launch a workflow recipe or HF repo as a live API/portal.")
    sv.add_argument("target", help="workflow name (qwen-coder, z-image, comfyui, ...) or HF repo/URL")
    sv.add_argument("--session", default=None, help="override session name")
    sv.add_argument("--gpu", default=None, choices=list(GPUS), help="override GPU")
    sv.add_argument("--port", type=int, default=None, help="override local/remote port")
    sv.add_argument("-y", "--yes", action="store_true", help="skip burn confirmations")
    sv.add_argument("--idle-stop", type=int, default=None, metavar="MIN",
                    help="auto-stop GPU after MIN idle minutes")
    sv.add_argument("--ttl", type=int, default=None, metavar="MIN",
                    help="auto-stop GPU after MIN minutes total")
    sv.add_argument("--expose-tailscale", action="store_true",
                    help="expose session port on the tailnet with bearer token auth")
    sv.add_argument("--no-drive", action="store_true",
                    help="skip Drive mount; fall back to /tmp/pixos_out + SSH pull")
    _add_account_arg(sv)
    sv.set_defaults(func=cmd_serve)

    op = sub.add_parser("open", help="Open a session portal (or Colab URL) in chrome-box.")
    op.add_argument("session", nargs="?", default=None, help="session name (default: first active)")
    _add_account_arg(op)
    op.set_defaults(func=cmd_open)

    hi = sub.add_parser("history", help="Show historical boot times by workflow/model/GPU.")
    hi.add_argument("--workflow", default=None, help="filter by workflow name")
    hi.add_argument("--json", action="store_true", help="print JSON output")
    hi.set_defaults(func=cmd_history)

    cf = sub.add_parser("comfy", help="ComfyUI game-asset control (status, bootstrap, run, open, lora).")
    cf.add_argument("comfy_args", nargs=argparse.REMAINDER)
    cf.set_defaults(func=lambda a: __import__("colab.comfy", fromlist=["main"]).main(
        [r for r in (a.comfy_args or []) if r != "--"] or ["--help"]))

    qt = sub.add_parser("quota", help="Show multi-account CU balance, active burn, and GPU runway.")
    qt.add_argument("--fresh", action="store_true", help="bypass 60s usage cache")
    qt.add_argument("--json", action="store_true", help="print JSON output")
    _add_account_arg(qt)
    qt.set_defaults(func=cmd_quota)

    pl = sub.add_parser("pool", help="Rank accounts by CU and show coder/creative routing.")
    pl.add_argument("--min-cu", type=float, default=20.0,
                    help="CU floor for eligibility (default: 20)")
    pl.add_argument("--json", action="store_true", help="print JSON output")
    pl.set_defaults(func=cmd_pool)

    mx = sub.add_parser("matrix", help="Show Model x Runtime x GPU boot/cost compatibility matrix.")
    mx.add_argument("--gpu", default=None, choices=list(GPUS), help="filter to one GPU")
    mx.add_argument("--json", action="store_true", help="print JSON output")
    mx.set_defaults(func=cmd_matrix)

    su = sub.add_parser("suite", help="Plan and run batched multi-modal safety/transparency eval suites.")
    su.add_argument("suite_args", nargs=argparse.REMAINDER)
    su.set_defaults(func=lambda a: __import__("colab.suite", fromlist=["main"]).main(
        [r for r in (a.suite_args or []) if r != "--"] or ["--help"]))

    rd = sub.add_parser("red", help="Fictional-only Civitai + HF safety/NSFW model tooling.")
    rd.add_argument("red_args", nargs=argparse.REMAINDER)
    rd.set_defaults(func=lambda a: __import__("colab.red", fromlist=["main"]).main(
        [r for r in (a.red_args or []) if r != "--"] or ["--help"]))

    ln = sub.add_parser("launch", help="Paste any HF/Space/Civitai URL -> live Colab runtime/notebook.")
    ln.add_argument("launch_args", nargs=argparse.REMAINDER)
    ln.set_defaults(func=lambda a: __import__("colab.launch", fromlist=["main"]).main(
        [r for r in (a.launch_args or []) if r != "--"] or ["--help"]))

    fl = sub.add_parser("flow", help="Runtime-agnostic multi-stage generative asset pipelines.")
    fl.add_argument("flow_args", nargs=argparse.REMAINDER)
    fl.set_defaults(func=lambda a: __import__("colab.flow", fromlist=["main"]).main(
        [r for r in (a.flow_args or []) if r != "--"] or ["--help"]))

    import os as _os
    if _os.path.isfile(_os.path.join(_os.path.dirname(__file__), "backends.py")):
        bk = sub.add_parser("backend", help="Provider-agnostic GPU backends (local, colab, fleet, runpod, ssh).",
                            add_help=False)
        bk.add_argument("backend_args", nargs=argparse.REMAINDER)
        bk.set_defaults(func=lambda a: __import__("colab.backends", fromlist=["main"]).main(
            [r for r in (a.backend_args or []) if r != "--"] or ["--help"]))
    if _os.path.isfile(_os.path.join(_os.path.dirname(__file__), "media.py")):
        md = sub.add_parser("media", help="Media asset intake, dedup, and sidecar tooling.",
                            add_help=False)
        md.add_argument("media_args", nargs=argparse.REMAINDER)
        md.set_defaults(func=lambda a: __import__("colab.media", fromlist=["main"]).main(
            [r for r in (a.media_args or []) if r != "--"] or ["--help"]))

    if _os.path.isfile(_os.path.join(_os.path.dirname(__file__), "hf_graph.py")):
        gr = sub.add_parser("graph", help="Live HF model-type graph (sync|route|gtk).",
                            add_help=False)
        gr.add_argument("graph_args", nargs=argparse.REMAINDER)
        gr.set_defaults(func=lambda a: __import__("colab.hf_graph", fromlist=["main"]).main(
            [r for r in (a.graph_args or []) if r != "--"] or ["--help"]))

    if _os.path.isfile(_os.path.join(_os.path.dirname(__file__), "scaffold.py")):
        sc = sub.add_parser("scaffold", help="Cross-app schema matrix & workflow scaffolding engine.",
                            add_help=False)
        sc.add_argument("scaffold_args", nargs=argparse.REMAINDER)
        sc.set_defaults(func=lambda a: __import__("colab.scaffold", fromlist=["main"]).main(
            [r for r in (a.scaffold_args or []) if r != "--"] or ["--help"]))

    try:
        from compute import queue_ctl as _qq
        qq = sub.add_parser("queue", help="Compute queue control.",
                            add_help=False)
        qq.add_argument("queue_args", nargs=argparse.REMAINDER)
        qq.set_defaults(func=lambda a: __import__("compute.queue_ctl", fromlist=["main"]).main(
            [r for r in (a.queue_args or []) if r != "--"] or ["--help"]))
    except ImportError:
        pass

    try:
        from compute import catalog_db as _cc
        cc = sub.add_parser("catalog-db", help="Compute catalog database.",
                            add_help=False)
        cc.add_argument("catalog_args", nargs=argparse.REMAINDER)
        cc.set_defaults(func=lambda a: __import__("compute.catalog_db", fromlist=["main"]).main(
            [r for r in (a.catalog_args or []) if r != "--"] or ["--help"]))
    except ImportError:
        pass

    im = sub.add_parser("import", help="Import an HF model into the registry with safety markers.")
    im.add_argument("repo", help="Hub repo id or URL")
    im.add_argument("--mark", action="append", default=None,
                    help="repeatable explicit marker (abliterated, red{nsfw}, custom)")
    im.add_argument("--notes", default="", help="freeform notes for this entry")
    im.add_argument("--json", action="store_true", help="print the stored entry as JSON")
    im.set_defaults(func=cmd_import)

    ct = sub.add_parser("catalog", help="Query the model registry (table or --json).")
    ct.add_argument("--marker", default=None,
                    help="filter by marker (standard, abliterated, red{nsfw}, quantized, ...)")
    ct.add_argument("--pipeline", default=None, help="filter by pipeline tag")
    ct.add_argument("--commercial", action="store_true", help="only commercial-safe entries")
    ct.add_argument("--json", action="store_true", help="print JSON output")
    ct.set_defaults(func=cmd_catalog)

    e = sub.add_parser("env", help="Print or apply OpenCode/Pi endpoint config.")
    e.add_argument("--port", type=int, default=8000, help="local port")
    e.add_argument("--model", default="Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8",
                   help="HF model id")
    e.add_argument("--apply", action="store_true",
                   help="merge into OpenCode and Pi configs (with .bak backup)")
    e.set_defaults(func=cmd_env)
    return p


import socket as _socket

LOCAL_ONLY_CMDS = frozenset({"tui", "tui-ctl", "env", "open", "matrix", "model",
                             "catalog", "import", "create", "inspect-url",
                             "schema", "bundle"})
TTY_CMDS = frozenset({"mux", "coder", "creative", "auth", "launch", "serve"})


def resolve_hub(explicit=None):
    """Return remote hub hostname, or None when running on the hub itself / local."""
    hub = (explicit or os.environ.get("PIX_COLAB_HUB") or "").strip()
    if not hub or hub.lower() in ("local", "localhost", "127.0.0.1"):
        return None
    me = _socket.gethostname().split(".")[0].lower()
    if hub.split(".")[0].lower() == me:
        return None
    return hub


# Back-compat aliases for the earlier hub API
_hub_target = resolve_hub


def ensure_hub_port_hop(hub, port):
    """Ensure localhost:<port> forwards to 127.0.0.1:<port> on the tailnet hub."""
    if not hub or not port:
        return
    with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        if s.connect_ex(("127.0.0.1", int(port))) == 0:
            return  # already listening locally
    subprocess.run(
        ["ssh", "-f", "-N", "-o", "ServerAliveInterval=30",
         "-o", "ExitOnForwardFailure=yes",
         "-L", f"{int(port)}:127.0.0.1:{int(port)}", hub],
        check=False,
    )


def ensure_tailnet_tunnel(hub, remote_port, local_port=None):
    """Chain a lightweight tailnet hop so localhost:<port> works on this machine."""
    local = local_port or remote_port
    ensure_hub_port_hop(hub, local)
    return local


def hub_ssh_cmd(hub, remote_args):
    return ["ssh", "-o", "ConnectTimeout=10", hub, "pixos", "colab"] + list(remote_args)


def _strip_hub_flag(raw):
    out, skip = [], False
    for tok in raw:
        if skip:
            skip = False
            continue
        if tok == "--hub":
            skip = True
            continue
        if tok.startswith("--hub="):
            continue
        out.append(tok)
    return out


def delegate_to_hub(hub, raw_args, force_tty=False):
    """Run `pixos colab <args>` on the tailnet hub over SSH."""
    forwarded = _strip_hub_flag(raw_args)
    cmd_str = "PIX_COLAB_HUB=local pixos colab " + " ".join(_shlex.quote(a) for a in forwarded)
    ssh_cmd = ["ssh"] + (["-t"] if (force_tty and sys.stdin.isatty()) else []) + [hub, cmd_str]
    rc = subprocess.run(ssh_cmd).returncode
    sys.exit(rc)


def main(argv=None):
    import sys as _sys
    raw = list(argv) if argv is not None else _sys.argv[1:]
    # `colab <wrapper> --help` should show the child's help, not the
    # wrapper's opaque *_args usage: argparse would otherwise intercept
    # -h on the parent first. Only exact trailing -h/--help is rerouted.
    if len(raw) >= 2 and raw[-2] in ("comfy", "red", "suite", "launch", "flow",
                                            "backend", "media", "graph", "scaffold") \
            and raw[-1] in ("-h", "--help"):
        _mods = {"comfy": ("colab.comfy", "comfy"),
                 "red": ("colab.red", "red"),
                 "suite": ("colab.suite", "suite"),
                 "flow": ("colab.flow", "flow"),
                 "backend": ("colab.backends", "backends"),
                 "media": ("colab.media", "media"),
                 "graph": ("colab.hf_graph", "hf_graph"),
                 "scaffold": ("colab.scaffold", "scaffold"),
                 "launch": ("colab.launch", "launch")}
        dotted, plain = _mods[raw[-2]]
        try:
            mod = __import__(dotted, fromlist=["main"])
        except ImportError:
            mod = __import__(plain, fromlist=["main"])
        return mod.main(["--help"])
    args = build_parser().parse_args(argv)
    if not hasattr(args, "account"):
        args.account = None
    hub = resolve_hub(getattr(args, "hub", None))
    if not getattr(args, "colab_cmd", None):
        from colab.colab_tui import run_tui
        # Pass only the EXPLICIT -a/--account flag: bare launch always opens
        # on [0] ALL; active_profile/COLAB_ACCOUNT stay as command fallbacks.
        run_tui(sys.modules[__name__], getattr(args, "account", None), hub=hub)
        return
    if hub and args.colab_cmd not in LOCAL_ONLY_CMDS:
        delegate_to_hub(hub, raw, force_tty=(args.colab_cmd in TTY_CMDS))
        return
    if hub and args.colab_cmd in ("open", "env"):
        ensure_hub_port_hop(hub, getattr(args, "port", 8000))
    args.func(args)


if __name__ == "__main__":
    main()
