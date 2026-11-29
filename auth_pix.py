#!/usr/bin/env python3
"""Centralized credential lookup wrapping PixOS `pix` keys.json + env.

Canonical location per WO-STUDIO-BUS-001: `pix` owns auth/credentials.
box/catalog/auth_pix.py re-exports from here.
"""
import json
import os

REAL_HOME = os.environ.get("REAL_HOME") or (
    "/home/super" if os.path.exists("/home/super") else os.path.expanduser("~")
)
PIX_KEYS_PATH = os.path.join(REAL_HOME, ".config", "pix", "keys.json")

ENV_FALLBACKS = {
    "huggingface": ("HF_TOKEN", "HUGGINGFACE_HUB_TOKEN"),
    "civitai": ("CIVITAI_API_KEY", "CIVITAI_TOKEN"),
    "runpod": ("RUNPOD_API_KEY",),
}


def get_provider_token(provider, account=None):
    """Resolve API token: env -> pix keys.json (active or named account). Never prints."""
    for env_name in ENV_FALLBACKS.get(provider, ()):
        val = os.environ.get(env_name, "").strip()
        if val:
            return val
    try:
        with open(PIX_KEYS_PATH) as f:
            store = json.load(f)
    except Exception:
        return ""
    # keys.json shape: {"active": {...}, "accounts": {name: {provider: {key|token}}}}
    acct = account or (store.get("active") or {}).get(provider)
    accounts = store.get("accounts") or {}
    if acct and acct in accounts:
        entry = (accounts[acct] or {}).get(provider) or {}
        tok = entry.get("key") or entry.get("token") or ""
        if tok:
            return tok
    for provs in accounts.values():
        entry = (provs or {}).get(provider) or {}
        tok = entry.get("key") or entry.get("token") or ""
        if tok:
            return tok
    return ""


def auth_headers(provider, account=None, user_agent="pixos-box/1.0"):
    headers = {"User-Agent": user_agent}
    tok = get_provider_token(provider, account=account)
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    return headers
