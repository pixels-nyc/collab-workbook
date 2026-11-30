"""CLI-first generalized oversight & multi-surface binding hub for PixOS (stdlib only).

Discovers all web/app surfaces dynamically from `apps/*/manifest.json` and
`box/sites/*/manifest.json` (+ user overlays), unifies `box` ThreadStore bindings
and TabLeases with `:8400` compute state, and powers CLI, `:8400/ui`, and GTK4.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "cli" / "src")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from box.core.leases import _locks_dir
from box.core.thread_store import ThreadStore


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def discover_surfaces(
    *,
    repo_root: Path = _REPO_ROOT,
    user_apps_dir: Optional[Path] = None,
    user_sites_dir: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Normalize all `box/sites/*` and `apps/*` manifests into surface-binding.v1 records."""
    by_id: dict[str, dict[str, Any]] = {}

    def _ingest_box_sites(root: Path, source: str) -> None:
        if not root.is_dir():
            return
        for mf in sorted(root.glob("*/manifest.json")):
            d = _read_json(mf)
            sid = str(d.get("name") or mf.parent.name)
            patterns = list(d.get("patterns") or [])
            by_id[f"box:{sid}"] = {
                "id": f"box:{sid}",
                "site": sid,
                "name": str(d.get("description") or sid),
                "source": source,
                "kind": "chat_webapp" if "chat" in patterns else "key_portal",
                "transport": str(d.get("transport") or "hybrid"),
                "home_url": str(d.get("home_url") or ""),
                "thread_binding": {"supported": "chat" in patterns, "key_strategy": "repo:branch"},
                "capabilities": list(d.get("capabilities") or []),
            }

    def _ingest_apps(root: Path, source: str) -> None:
        if not root.is_dir():
            return
        for mf in sorted(root.glob("*/manifest.json")):
            d = _read_json(mf)
            aid = str(d.get("id") or mf.parent.name)
            by_id[f"app:{aid}"] = {
                "id": f"app:{aid}",
                "site": aid,
                "name": str(d.get("name") or aid),
                "source": source,
                "kind": "agent_ui" if d.get("gateway_endpoint") else "tool",
                "transport": str(d.get("surface") or "tool"),
                "home_url": str(d.get("repo") or d.get("docs") or ""),
                "gateway_endpoint": str(d.get("gateway_endpoint") or ""),
                "thread_binding": {"supported": False, "key_strategy": "session"},
                "capabilities": list(d.get("capabilities") or []),
            }

    _ingest_box_sites(repo_root / "box" / "sites", "box_site")
    _ingest_apps(repo_root / "apps", "app_manifest")
    if user_sites_dir:
        _ingest_box_sites(user_sites_dir, "user_overlay")
    if user_apps_dir:
        _ingest_apps(user_apps_dir, "user_overlay")
    return [by_id[k] for k in sorted(by_id)]


def build_oversight_snapshot(
    *,
    site: Optional[str] = None,
    repo_root: Path = _REPO_ROOT,
    thread_db: Optional[Path] = None,
    locks_dir: Optional[Path] = None,
    compute_health: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Canonical JSON snapshot consumed by CLI, `:8400/control/oversight`, `:8400/ui`, and GTK4."""
    store = ThreadStore(thread_db) if thread_db is not None else ThreadStore()
    ldir = locks_dir if locks_dir is not None else _locks_dir()
    leases: list[dict[str, Any]] = []
    if ldir.is_dir():
        for lf in sorted(ldir.glob("*.lock")):
            leases.append({"name": lf.stem, "mtime": round(lf.stat().st_mtime, 1)})

    return {
        "schema_version": 1,
        "updated_at": round(time.time(), 1),
        "surfaces": discover_surfaces(repo_root=repo_root),
        "box": {
            "leases": leases,
            "threads": store.list_threads(site=site, limit=50),
        },
        "compute": compute_health or {},
    }


def render_minimal_ui_html() -> str:
    """Lightweight zero-dependency web panel served at `:8400/ui` (works beside t3code/Nod)."""
    return """<!doctype html>
<html><head><meta charset="utf-8"><title>PixOS Oversight Hub</title>
<style>
body{font-family:system-ui,sans-serif;background:#11131a;color:#e6e9f2;margin:16px}
h1{font-size:18px;margin:0 0 12px} .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px}
.card{background:#1a1e29;border:1px solid #2b3142;border-radius:8px;padding:12px}
pre{white-space:pre-wrap;font-size:12px;color:#b8c0d4;margin:8px 0 0}
button{background:#3b82f6;color:#fff;border:0;border-radius:6px;padding:6px 10px;cursor:pointer;margin-right:6px}
</style></head><body>
<h1>PixOS Oversight Hub (Surfaces · Box Threads · 4-Account Compute)</h1>
<div>
  <button onclick="act('/control/boot')">Boot Colab</button>
  <button onclick="act('/control/down')">Down Colab</button>
  <button onclick="refresh()">Refresh</button>
</div>
<div>
  <button onclick="syncMcp()">Sync MCP</button>
  <span id="storekeys" style="font-size:12px;color:#b8c0d4"></span>
</div>
<div class="grid" style="margin-top:12px">
  <div class="card"><strong>Compute &amp; Fleet</strong><pre id="compute">loading...</pre></div>
  <div class="card"><strong>Box Threads &amp; Leases</strong><pre id="box">loading...</pre></div>
  <div class="card"><strong>Discovered Surfaces</strong><pre id="surfaces">loading...</pre></div>
  <div class="card"><strong>UX Store &amp; Key Readiness</strong><pre id="store">loading...</pre></div>
</div>
<script>
async function act(p){await fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});refresh();}
async function syncMcp(){await fetch('/control/store/sync-mcp',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});refresh();}
async function refresh(){
  const d = await (await fetch('/control/oversight')).json();
  document.getElementById('compute').textContent = JSON.stringify(d.compute, null, 2);
  document.getElementById('box').textContent = JSON.stringify(d.box, null, 2);
  document.getElementById('surfaces').textContent = d.surfaces.map(s=>`${s.id} [${s.transport}] ${s.home_url}`).join('\\n');
  try{
    const st = await (await fetch('/control/store')).json();
    document.getElementById('store').textContent = JSON.stringify({count: st.count, mcp_servers: st.mcp_servers, keys: st.keys}, null, 2);
    const k = st.keys || {};
    document.getElementById('storekeys').textContent = `colab:${k.colab_accounts_configured||0} openrouter:${k.openrouter_present?'capped $'+(k.openrouter_limit_usd??'?'):'—'} vaults:${(k.nod_vault_keys||[]).length}`;
  }catch(e){ document.getElementById('store').textContent = 'store unavailable'; }
}
refresh(); setInterval(refresh, 4000);
</script></body></html>"""


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="pixos-oversight", description="CLI-first multi-surface oversight & box bindings.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s1 = sub.add_parser("status", help="Show unified oversight snapshot.")
    s1.add_argument("--site", default=None)
    s1.add_argument("--json", action="store_true")

    s2 = sub.add_parser("surfaces", help="List all discovered box/sites and apps surfaces.")
    s2.add_argument("--json", action="store_true")

    s3 = sub.add_parser("threads", help="List ThreadStore conversation bindings across web surfaces.")
    s3.add_argument("--site", default=None)
    s3.add_argument("--json", action="store_true")

    s4 = sub.add_parser("bind", help="Bind a harness thread key to a web surface chat ID.")
    s4.add_argument("thread_key")
    s4.add_argument("--site", required=True)
    s4.add_argument("--chat-id", required=True)
    s4.add_argument("--profile", default="default")
    s4.add_argument("--url", default="")

    s5 = sub.add_parser("forget", help="Remove a ThreadStore binding.")
    s5.add_argument("thread_key")
    s5.add_argument("--site", required=True)
    s5.add_argument("--profile", default="default")

    args = p.parse_args(argv)
    if args.cmd == "surfaces":
        surfs = discover_surfaces()
        if args.json:
            print(json.dumps(surfs, indent=2))
        else:
            for s in surfs:
                print(f"{s['id']:26s} {s['transport']:16s} threads={str(s['thread_binding']['supported']):5s} {s['home_url']}")
        return 0
    if args.cmd == "threads":
        ths = ThreadStore().list_threads(site=args.site, limit=50)
        print(json.dumps(ths, indent=2) if args.json else "\n".join(f"{t['site']:10s} {t['thread_key']:24s} chat={t['chat_id']} turns={t['turn_count']}" for t in ths) or "(none)")
        return 0
    if args.cmd == "bind":
        rec = ThreadStore().bind(args.thread_key, site=args.site, chat_id=args.chat_id, profile=args.profile, url=args.url)
        print(json.dumps(rec, indent=2))
        return 0
    if args.cmd == "forget":
        ok = ThreadStore().forget(args.thread_key, site=args.site, profile=args.profile)
        print(json.dumps({"ok": ok}))
        return 0 if ok else 1
    if args.cmd == "status":
        snap = build_oversight_snapshot(site=args.site)
        print(json.dumps(snap, indent=2) if args.json else f"surfaces={len(snap['surfaces'])} leases={len(snap['box']['leases'])} threads={len(snap['box']['threads'])}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
