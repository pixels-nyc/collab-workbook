"""Ephemeral secret injection for HF_TOKEN / CIVITAI_API_KEY (WO-COLAB-19 item 19).

Resolution order per secret: environment -> OS keyring -> Bitwarden CLI (bw)
-> pix keys.json provider store. Never logs secret values; fails open ("")
when every source is unavailable so the runtime keeps booting.
"""
import json
import os
import subprocess

SERVICE = "pixos-colab"

# Canonical names per WO-COLAB-19; legacy aliases kept for existing callers.
SECRET_NAMES = {
    "HF_TOKEN": ("HF_TOKEN",),
    "CIVITAI_API_KEY": ("CIVITAI_API_KEY", "CIVITAI_TOKEN"),
}


def _from_env(names):
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return ""


def _from_keyring(names):
    try:
        import keyring
    except Exception:
        return ""
    for n in names:
        try:
            v = keyring.get_password(SERVICE, n)
        except Exception:
            continue
        if v:
            return v
    return ""


def _from_bw(names):
    for n in names:
        try:
            p = subprocess.run(
                ["bw", "get", "password", n],
                capture_output=True, text=True, timeout=10,
            )
        except Exception:
            return ""
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip()
    return ""


def _from_keys_json(names):
    providers = ("huggingface", "civitai")
    try:
        with open(os.path.join(
                os.environ.get("REAL_HOME") or os.path.expanduser("~"),
                ".config", "pix", "keys.json")) as f:
            store = json.load(f)
    except Exception:
        return {}
    out = {}
    active = store.get("active", {})
    accounts = store.get("accounts", {})
    for name in names:
        for prov in providers:
            acct = active.get(prov)
            if acct:
                v = accounts.get(acct, {}).get(prov, {}).get("key", "")
                if v:
                    out[name] = out.get(name) or v
    return out


def resolve_secret(canonical):
    """Resolve one canonical secret name; "" when unavailable (fail open)."""
    names = SECRET_NAMES.get(canonical, (canonical,))
    return (_from_env(names) or _from_keyring(names)
            or _from_bw(names) or _from_keys_json(names).get(names[0], ""))


def inject_ephemeral(env=None):
    """Return env mapping with HF_TOKEN/CIVITAI_API_KEY filled when found.

    Never overwrites values already present; never logs values.
    """
    env = dict(env) if env is not None else dict(os.environ)
    for canonical in SECRET_NAMES:
        names = SECRET_NAMES[canonical]
        if any(env.get(n) for n in names):
            continue
        v = resolve_secret(canonical)
        if v:
            env[names[0]] = v
    # Legacy alias: keep CIVITAI_TOKEN in sync for existing launch/red code.
    if env.get("CIVITAI_API_KEY") and not env.get("CIVITAI_TOKEN"):
        env["CIVITAI_TOKEN"] = env["CIVITAI_API_KEY"]
    if env.get("CIVITAI_TOKEN") and not env.get("CIVITAI_API_KEY"):
        env["CIVITAI_API_KEY"] = env["CIVITAI_TOKEN"]
    return env
