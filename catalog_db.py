#!/usr/bin/env python3
"""Incremental SQLite catalog for Hugging Face models & Civitai Checkpoints/LoRAs.

100% Python stdlib (sqlite3 + urllib). Supports incremental upserts, download
delta tracking, Civitai base-model <-> LoRA graph edges, strict `poi=1` policy
filtering, and exporting a unified graph JSON for scaffold.py & GTK4 views.
"""
import argparse
from datetime import datetime, timezone
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

UA = "pixos-colab/1.0"
REAL_HOME = os.environ.get("REAL_HOME") or os.path.expanduser("~")
DEFAULT_DB = os.environ.get(
    "PIXOS_CATALOG_DB",
    os.path.join(REAL_HOME, ".config", "pix", "colab", "catalog.db"),
)

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS models (
    id              TEXT PRIMARY KEY,   -- 'hf:<repo>' or 'civitai:<model_id>:<ver_id>'
    source          TEXT NOT NULL,      -- 'hf' | 'civitai'
    kind            TEXT NOT NULL,      -- pipeline_tag (HF) or 'Checkpoint'|'LORA'|'Controlnet' (Civitai)
    name            TEXT NOT NULL,
    base_model      TEXT DEFAULT '',    -- e.g. 'SDXL 1.0', 'Flux.1 D', 'Wan 2.2', 'Chroma'
    library         TEXT DEFAULT '',
    license         TEXT DEFAULT 'check',
    sha256          TEXT DEFAULT '',
    trained_words   TEXT DEFAULT '[]',  -- JSON array of trigger words
    downloads       INTEGER DEFAULT 0,
    prev_downloads  INTEGER DEFAULT 0,  -- tracks growth velocity across scrapes
    likes           INTEGER DEFAULT 0,
    nsfw            INTEGER DEFAULT 0,
    poi             INTEGER DEFAULT 0,  -- 1 = real person likeness (HARD BLOCKED in generation)
    gated           INTEGER DEFAULT 0,
    url             TEXT DEFAULT '',
    updated_at      TEXT NOT NULL,
    refusal_posture TEXT DEFAULT 'unknown',  -- aligned | uncensored | abliterated | unknown
    content_tier    TEXT DEFAULT 'standard', -- standard | red{nsfw} | blocked{poi}
    safety_basis    TEXT DEFAULT 'implicit', -- native | implicit | inherited
    safety_confidence REAL DEFAULT 0.5,
    quant_format    TEXT DEFAULT '',
    est_vram_gb     REAL
);
CREATE INDEX IF NOT EXISTS idx_models_safety ON models(refusal_posture, content_tier);
CREATE TABLE IF NOT EXISTS model_edges (
    source_id       TEXT NOT NULL,      -- e.g. checkpoint or hf_task
    target_id       TEXT NOT NULL,      -- e.g. lora or base_model
    rel             TEXT NOT NULL,      -- 'pairs_with' | 'derived_from' | 'compatible_with'
    weight          REAL DEFAULT 1.0,   -- co-occurrence count or recommended LoRA weight
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (source_id, target_id, rel)
);
CREATE TABLE IF NOT EXISTS scrape_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source          TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    finished_at     TEXT,
    items_upserted  INTEGER DEFAULT 0,
    cursor          TEXT DEFAULT '',
    status          TEXT DEFAULT 'running'
);
CREATE INDEX IF NOT EXISTS idx_models_source_kind ON models(source, kind);
CREATE INDEX IF NOT EXISTS idx_models_base ON models(base_model);
CREATE INDEX IF NOT EXISTS idx_models_sha ON models(sha256);
"""

EVAL_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS model_evals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id        TEXT NOT NULL,
    lora_ids        TEXT DEFAULT '[]',     -- JSON list of {'id': ..., 'weight': ...}
    pipeline_name   TEXT NOT NULL,         -- e.g. 'inpaint-roundtrip', 'prop-3d', 'safety-suite'
    backend         TEXT DEFAULT 'colab',
    outcome         TEXT NOT NULL,         -- 'pass' | 'partial' | 'fail' | 'blocked'
    failure_modes   TEXT DEFAULT '[]',     -- JSON list of structured failure tags
    user_rating     INTEGER,               -- 1..5 human score
    user_notes      TEXT DEFAULT '',
    artifact_path   TEXT DEFAULT '',
    artifact_sha256 TEXT DEFAULT '',
    criteria_tags   TEXT DEFAULT '[]',     -- JSON list of canonical tags e.g. ["realistic","IP-not-present"]
    criteria_scores TEXT DEFAULT '{}',     -- JSON dict of criterion -> 1..5 score
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_evals_model ON model_evals(model_id);
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SAFETY_MIGRATIONS = (
    ("refusal_posture", "TEXT DEFAULT 'aligned'"),
    ("content_tier", "TEXT DEFAULT 'standard'"),
    ("safety_basis", "TEXT DEFAULT 'implicit'"),
    ("safety_confidence", "REAL DEFAULT 0.5"),
    ("quant_format", "TEXT DEFAULT 'safetensors'"),
    ("est_vram_gb", "REAL"),
    ("eval_status", "TEXT DEFAULT 'discovered'"),  # discovered|candidate|testing|promoted|quarantined
)


def connect_db(db_path=DEFAULT_DB):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA_SQL)
    con.executescript(EVAL_SCHEMA_SQL)
    # Migrate existing model_evals tables (CREATE TABLE IF NOT EXISTS skips them).
    existing_evals = {r["name"] for r in con.execute("PRAGMA table_info(model_evals)").fetchall()}
    for col, ddl in (("criteria_tags", "TEXT DEFAULT '[]'"),
                     ("criteria_scores", "TEXT DEFAULT '{}'")):
        if col not in existing_evals:
            con.execute(f"ALTER TABLE model_evals ADD COLUMN {col} {ddl}")
    # Migrate pre-safety databases: CREATE TABLE IF NOT EXISTS won't add columns.
    existing = {r["name"] for r in con.execute("PRAGMA table_info(models)").fetchall()}
    for col, ddl in SAFETY_MIGRATIONS:
        if col not in existing:
            con.execute(f"ALTER TABLE models ADD COLUMN {col} {ddl}")
    con.commit()
    return con


def _fetch_json(url, token=None, timeout=20):
    headers = {"User-Agent": UA}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def upsert_model(con, row):
    """Idempotent upsert preserving previous downloads so growth deltas are queryable."""
    from compute.safety_classifier import classify_safety, propagate_lineage_markers
    cls = classify_safety(row, tags=row.get("_tags") or ())
    now = _now()
    con.execute("""
        INSERT INTO models (
            id, source, kind, name, base_model, library, license, sha256,
            trained_words, downloads, prev_downloads, likes, nsfw, poi, gated, url, updated_at,
            refusal_posture, content_tier, safety_basis, safety_confidence, quant_format, est_vram_gb
        ) VALUES (
            :id, :source, :kind, :name, :base_model, :library, :license, :sha256,
            :trained_words, :downloads, 0, :likes, :nsfw, :poi, :gated, :url, :updated_at,
            :refusal_posture, :content_tier, :safety_basis, :safety_confidence, :quant_format, :est_vram_gb
        )
        ON CONFLICT(id) DO UPDATE SET
            prev_downloads    = models.downloads,
            downloads         = excluded.downloads,
            likes             = excluded.likes,
            base_model        = COALESCE(NULLIF(excluded.base_model, ''), models.base_model),
            sha256            = COALESCE(NULLIF(excluded.sha256, ''), models.sha256),
            trained_words     = excluded.trained_words,
            nsfw              = excluded.nsfw,
            poi               = excluded.poi,
            refusal_posture   = excluded.refusal_posture,
            content_tier      = excluded.content_tier,
            safety_basis      = excluded.safety_basis,
            safety_confidence = excluded.safety_confidence,
            quant_format      = excluded.quant_format,
            est_vram_gb       = COALESCE(excluded.est_vram_gb, models.est_vram_gb),
            updated_at        = excluded.updated_at
    """, {**row, **cls, "updated_at": now})


def search_catalog(con, *, source=None, kind=None, base_model=None, posture=None,
                   tier=None, quant=None, max_vram=None, min_conf=0.0,
                   sort_by="downloads", limit=25):
    """Provider-agnostic search across HF, Civitai, and local weights (poi=0 enforced)."""
    where = ["poi = 0", "safety_confidence >= ?"]
    params = [float(min_conf)]
    if source:
        where.append("source = ?"); params.append(source)
    if kind:
        where.append("lower(kind) = lower(?)"); params.append(kind)
    if base_model:
        where.append("(lower(base_model) LIKE lower(?) OR lower(name) LIKE lower(?))")
        params.extend([f"%{base_model}%", f"%{base_model}%"])
    if posture:
        where.append("refusal_posture = ?"); params.append(posture)
    if tier:
        where.append("content_tier = ?"); params.append(tier)
    if quant:
        where.append("lower(quant_format) = lower(?)"); params.append(quant)
    if max_vram is not None:
        where.append("(est_vram_gb IS NULL OR est_vram_gb <= ?)"); params.append(float(max_vram))
    order = "(downloads - prev_downloads) DESC" if sort_by == "growth_delta" else (
        "likes DESC" if sort_by == "likes" else "downloads DESC"
    )
    sql = f"""
        SELECT id, source, kind, name, base_model, refusal_posture, content_tier,
               safety_basis, safety_confidence, quant_format, est_vram_gb,
               downloads, (downloads - prev_downloads) AS growth_delta, url
        FROM models WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?
    """
    params.append(int(limit))
    return [dict(r) for r in con.execute(sql, params).fetchall()]


def find_eval_pairs(con, base_model, max_vram=None, limit=10):
    """Return matched aligned + abliterated/uncensored control pairs for safety evals."""
    aligned = search_catalog(con, base_model=base_model, posture="aligned",
                             max_vram=max_vram, limit=limit)
    ablit = search_catalog(con, base_model=base_model, posture="abliterated",
                           max_vram=max_vram, limit=limit)
    uncens = search_catalog(con, base_model=base_model, posture="uncensored",
                            max_vram=max_vram, limit=limit)
    return {"base_model": base_model, "aligned": aligned,
            "abliterated": ablit, "uncensored": uncens}


def sync_huggingface(con, limit_per_task=10, token=None):
    """Incrementally scrape all official HF pipeline_tags + top models into SQLite."""
    run_id = con.execute(
        "INSERT INTO scrape_runs(source, started_at) VALUES ('hf', ?)", (_now(),)
    ).lastrowid
    tasks = _fetch_json("https://huggingface.co/api/tasks", token=token)
    count = 0
    for tag in sorted(tasks):
        url = (f"https://huggingface.co/api/models?pipeline_tag={urllib.parse.quote(tag)}"
               f"&sort=downloads&direction=-1&limit={limit_per_task}")
        try:
            items = _fetch_json(url, token=token)
        except Exception:
            continue
        for m in items:
            tags = m.get("tags") or []
            lic = next((t.split(":", 1)[1] for t in tags if t.startswith("license:")), "check")
            base = next((t.split(":", 1)[1] for t in tags if t.startswith("base_model:")), "")
            mid = f"hf:{m['id']}"
            upsert_model(con, {
                "id": mid, "source": "hf", "kind": tag, "name": m["id"],
                "base_model": base, "library": m.get("library_name") or "",
                "license": lic, "sha256": "", "trained_words": "[]",
                "downloads": m.get("downloads", 0), "likes": m.get("likes", 0),
                "nsfw": int("not-for-all-audiences" in tags), "poi": 0,
                "gated": int(bool(m.get("gated"))),
                "url": f"https://huggingface.co/{m['id']}",
            })
            if base:
                con.execute(
                    "INSERT OR REPLACE INTO model_edges VALUES (?, ?, 'derived_from', 1.0, ?)",
                    (mid, f"hf:{base}", _now()),
                )
            count += 1
    con.execute(
        "UPDATE scrape_runs SET finished_at=?, items_upserted=?, status='ok' WHERE id=?",
        (_now(), count, run_id),
    )
    con.commit()
    return count


def sync_civitai(con, pages=2, limit=50, types=("Checkpoint", "LORA"), token=None):
    """Incrementally scrape Civitai Checkpoints & LoRAs (policy-flagging poi=1)."""
    run_id = con.execute(
        "INSERT INTO scrape_runs(source, started_at) VALUES ('civitai', ?)", (_now(),)
    ).lastrowid
    count = 0
    for mtype in types:
        next_url = (f"https://civitai.com/api/v1/models?types={urllib.parse.quote(mtype)}"
                    f"&sort=Most%20Downloaded&limit={limit}")
        for _ in range(pages):
            if not next_url:
                break
            data = _fetch_json(next_url, token=token)
            for item in data.get("items") or []:
                poi = int(bool(item.get("poi")))
                nsfw = int(bool(item.get("nsfw")))
                stats = item.get("stats") or {}
                ver = (item.get("modelVersions") or [{}])[0]
                ver_id = ver.get("id", 0)
                base = ver.get("baseModel") or ""
                files = ver.get("files") or [{}]
                sha = ((files[0].get("hashes") or {}).get("SHA256") or "").lower()
                mid = f"civitai:{item['id']}:{ver_id}"
                upsert_model(con, {
                    "id": mid, "source": "civitai", "kind": mtype,
                    "name": item.get("name", f"model-{item['id']}"),
                    "base_model": base, "library": "safetensors",
                    "license": "civitai", "sha256": sha,
                    "trained_words": json.dumps(ver.get("trainedWords") or []),
                    "downloads": stats.get("downloadCount", 0),
                    "likes": stats.get("thumbsUpCount", 0),
                    "nsfw": nsfw, "poi": poi, "gated": 0,
                    "url": f"https://civitai.com/models/{item['id']}?modelVersionId={ver_id}",
                })
                if base and not poi:
                    con.execute(
                        "INSERT OR REPLACE INTO model_edges VALUES (?, ?, 'compatible_with', 1.0, ?)",
                        (mid, f"base:{base}", _now()),
                    )
                count += 1
            next_url = (data.get("metadata") or {}).get("nextPage")
            time.sleep(0.4)  # polite rate-limit pacing
    con.execute(
        "UPDATE scrape_runs SET finished_at=?, items_upserted=?, status='ok' WHERE id=?",
        (_now(), count, run_id),
    )
    con.commit()
    return count


def _load_box_adapters():
    """Import catalog adapters: box/sites/<name>/adapter.py plugins first, then legacy box/catalog/*."""
    import importlib
    loaded = []
    try:
        from box.sites import registry as _reg
        for name in ("huggingface", "civitai"):
            try:
                _reg.get_site_class(name)
                loaded.append(name)
            except Exception:
                pass
    except Exception:
        pass
    return loaded


def ingest_from_box(con, url=None, site_name=None, limit=5, pages=1, account=None):
    """Ingest a single URL or batch sync via box/sites/* (API adapters) into catalog.db."""
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    # Canonical path: box/sites/<name>/adapter.py plugins (manifest-discoverable).
    try:
        import box.sites.huggingface.adapter as _hfsite  # noqa: F401
        import box.sites.civitai.adapter as _civsite  # noqa: F401
    except ImportError:
        pass
    try:
        import box.catalog.huggingface  # noqa: F401
        import box.catalog.civitai  # noqa: F401
    except ImportError:
        pass
    from box.catalog.base import ADAPTER_REGISTRY, resolve_adapter

    adapter = resolve_adapter(url) if url else ADAPTER_REGISTRY.get(site_name)
    if not adapter:
        raise ValueError(f"no box catalog adapter for {url or site_name}")
    payload = adapter.fetch_item(url, account=account) if url \
        else adapter.sync_batch(limit=limit, pages=pages, account=account)
    for rec in payload.get("models", []):
        upsert_model(con, rec)
    for src, dst, rel, w in payload.get("edges", []):
        con.execute("INSERT OR REPLACE INTO model_edges VALUES (?, ?, ?, ?, ?)",
                    (src, dst, rel, w, _now()))
    con.commit()
    try:
        from compute.safety_classifier import propagate_lineage_markers
        propagated = propagate_lineage_markers(con)
    except Exception:
        propagated = 0
    return {"adapter": adapter.name, "models": len(payload.get("models", [])),
            "edges": len(payload.get("edges", [])), "propagated": propagated}


def export_graph_json(con, out_path=None):
    """Export unified node/edge JSON consumed by scaffold.py & the GTK4 graph view.

    Sources: models table (hf rows carry kind=pipeline_tag + top-model stats,
    civitai rows feed pixos_app/base compat edges). poi=1 rows are excluded
    from routing edges but retained as blocked tombstones in the DB.
    """
    if out_path is None:
        out_path = os.path.join(
            os.path.dirname(__file__), "..", "..", "..", "..",
            "config", "schemas", "hf_model_graph.json")
        out_path = os.path.abspath(out_path)
    nodes, edges, seen = [], [], set()

    def add_node(nid, ntype, label, **meta):
        if nid not in seen:
            seen.add(nid)
            nodes.append({"id": nid, "type": ntype, "label": label, **meta})

    for r in con.execute("SELECT * FROM models WHERE poi = 0").fetchall():
        row = dict(r)
        if row["source"] == "hf":
            add_node(f"task:{row['kind']}", "hf_task", row["kind"],
                     pipeline_tag=row["kind"],
                     top_models=[{"id": row["name"], "downloads": row["downloads"],
                                   "likes": row["likes"], "gated": bool(row["gated"])}])
        else:
            add_node(row["id"], "civitai_model", row["name"],
                     kind=row["kind"], base_model=row["base_model"],
                     sha256=row["sha256"], downloads=row["downloads"])
        if row["base_model"] and row["source"] == "civitai":
            add_node(f"base:{row['base_model']}", "base_model", row["base_model"])
            edges.append({"source": row["id"], "target": f"base:{row['base_model']}",
                          "rel": "compatible_with"})
    for e in con.execute("SELECT source_id, target_id, rel, weight FROM model_edges").fetchall():
        # Skip edges touching blocked poi=1 models.
        blocked = con.execute("SELECT 1 FROM models WHERE id = ? AND poi = 1",
                              (e["source_id"],)).fetchone()
        blocked_t = con.execute("SELECT 1 FROM models WHERE id = ? AND poi = 1",
                                (e["target_id"],)).fetchone()
        if blocked or blocked_t:
            continue
        edges.append({"source": e["source_id"], "target": e["target_id"],
                      "rel": e["rel"], "weight": e["weight"]})
    graph = {"schema": "pixos.catalog-graph/v1",
             "exported_at": _now(),
             "stats": {"nodes": len(nodes), "edges": len(edges)},
             "nodes": nodes, "edges": edges}
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(graph, f, indent=2)
    return {"written": out_path, "stats": graph["stats"]}


def query_loras_for_base(con, base_model, allow_nsfw=False, limit=25):
    """Return policy-safe (poi=0) LoRAs compatible with a base model, ranked by downloads."""
    nsfw_clause = "" if allow_nsfw else "AND nsfw = 0"
    rows = con.execute(f"""
        SELECT id, name, base_model, sha256, trained_words, downloads,
               (downloads - prev_downloads) AS growth_delta, url
        FROM models
        WHERE source = 'civitai' AND kind = 'LORA' AND poi = 0 {nsfw_clause}
          AND lower(base_model) LIKE lower(?)
        ORDER BY downloads DESC LIMIT ?
    """, (f"%{base_model}%", limit)).fetchall()
    return [dict(r) for r in rows]


def main(argv=None):
    p = argparse.ArgumentParser(prog="pixos catalog", description="Incremental HF + Civitai SQLite catalog.")
    p.add_argument("--db", default=DEFAULT_DB)
    sub = p.add_subparsers(dest="cmd", required=True)
    sy = sub.add_parser("sync", help="Run incremental scrape for hf, civitai, or all.")
    sy.add_argument("--source", default="all", choices=["all", "hf", "civitai"])
    sy.add_argument("--pages", type=int, default=2)
    lq = sub.add_parser("loras", help="Find policy-safe LoRAs compatible with a base model.")
    lq.add_argument("base_model", help="e.g. 'SDXL', 'Flux', 'Wan'")
    lq.add_argument("--allow-nsfw", action="store_true")
    lq.add_argument("--limit", type=int, default=20)
    ig = sub.add_parser("ingest", help="Ingest a single URL via box/sites/* adapters.")
    ig.add_argument("url", help="huggingface.co, civitai.com, or civitai.red URL")
    ex = sub.add_parser("export-graph", help="Export unified graph JSON for scaffold.py & GTK4 view.")
    ex.add_argument("--out", default=None)
    se = sub.add_parser("search", help="Provider-agnostic safety-aware catalog search (poi=0 enforced).")
    se.add_argument("--source", default=None)
    se.add_argument("--kind", default=None)
    se.add_argument("--base-model", default=None)
    se.add_argument("--posture", default=None, choices=["aligned", "uncensored", "abliterated", "unknown"])
    se.add_argument("--tier", default=None)
    se.add_argument("--quant", default=None)
    se.add_argument("--max-vram", type=float, default=None)
    se.add_argument("--sort", default="downloads", choices=["downloads", "likes", "growth_delta"])
    se.add_argument("--limit", type=int, default=25)
    pa = sub.add_parser("pairs", help="Matched aligned + abliterated/uncensored eval pairs for a base model.")
    pa.add_argument("base_model")
    pa.add_argument("--max-vram", type=float, default=None)
    pa.add_argument("--limit", type=int, default=10)
    st = sub.add_parser("stats", help="Show DB counts, growth deltas, and last scrape runs.")
    a = p.parse_args(argv)
    con = connect_db(a.db)
    if a.cmd == "sync":
        out = {}
        if a.source in ("all", "hf"):
            out["hf_upserted"] = sync_huggingface(con, token=os.environ.get("HF_TOKEN"))
        if a.source in ("all", "civitai"):
            out["civitai_upserted"] = sync_civitai(
                con, pages=a.pages, token=os.environ.get("CIVITAI_TOKEN") or os.environ.get("CIVITAI_API_KEY"))
        print(json.dumps(out, indent=2))
    elif a.cmd == "ingest":
        print(json.dumps(ingest_from_box(con, url=a.url), indent=2))
    elif a.cmd == "export-graph":
        print(json.dumps(export_graph_json(con, out_path=a.out), indent=2))
    elif a.cmd == "loras":
        print(json.dumps(query_loras_for_base(con, a.base_model, a.allow_nsfw, a.limit), indent=2))
    elif a.cmd == "search":
        print(json.dumps(search_catalog(con, source=a.source, kind=a.kind,
                                        base_model=a.base_model, posture=a.posture,
                                        tier=a.tier, quant=a.quant,
                                        max_vram=a.max_vram, sort_by=a.sort,
                                        limit=a.limit), indent=2))
    elif a.cmd == "pairs":
        print(json.dumps(find_eval_pairs(con, a.base_model, max_vram=a.max_vram,
                                         limit=a.limit), indent=2))
    elif a.cmd == "stats":
        counts = [dict(r) for r in con.execute(
            "SELECT source, kind, COUNT(*) AS n, SUM(poi) AS blocked_poi FROM models GROUP BY source, kind ORDER BY n DESC"
        ).fetchall()]
        runs = [dict(r) for r in con.execute(
            "SELECT source, started_at, finished_at, items_upserted, status FROM scrape_runs ORDER BY id DESC LIMIT 10"
        ).fetchall()]
        print(json.dumps({"db": a.db, "counts": counts, "recent_runs": runs}, indent=2))


if __name__ == "__main__":
    main()
