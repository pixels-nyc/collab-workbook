# WO-STUDIO-BUS-001 — PixOS Tree Modularity: Catalog, Sites, Auth, Studio

Status: accepted. This work order freezes the module boundaries for all
model-catalog, site-adapter, auth, and studio-UI work so future agents stop
bloating `cli/src/colab/` with unrelated concerns.

## 1. Ownership map (strict, zero overlap)

| Domain | Owner path(s) | Notes |
|---|---|---|
| `pix` auth/credentials | `box/core/auth_pix.py` | `get_provider_token()` / `auth_headers()`; env-first, then `~/.config/pix/keys.json`. Never print tokens. `box/catalog/auth_pix.py` is a thin re-export shim. |
| External site adapters | `box/sites/<name>/` (manifest + `adapter.py`) | API-only REST ingest (HF Hub, Civitai REST v1). No HTML/DOM scraping, no OAuth automation. Shares `box/catalog/base.py` adapter contract + registry. `box/sites/base.py` (CDP `SiteDriver`) is a separate system and MUST NOT be overwritten. |
| Catalog SQLite store | `cli/src/compute/catalog_db.py` | WAL-mode `catalog.db`; tables `models` / `model_edges` / `scrape_runs`. Site-agnostic: all site logic enters via `ingest_from_box()`. |
| Canonical schemas + export | `config/schemas/` | JSON Schemas plus exported `hf_model_graph.json` (via `catalog_db export-graph`). |
| Per-app capabilities | `apps/<app>/` | Capability manifests + headless bridges only. |
| Workflow DAGs | `pipelines/flows/` | Reusable multi-app flows. |
| GPU/queue backends | `cli/src/compute/` | `queue_ctl.py`, `catalog_db.py` — no site-scraping logic here. |
| GTK4 graph view | `gtk/views/hf_model_graph_view.py` | PyGObject + Cairo only; reads the exported graph JSON. |

### Agent lanes (frozen by this WO)
- **Agent 1**: `colab_tui.py`, `cli/src/compute/queue_ctl.py`, `config/schemas/*.schema.json`, `apps/*`, `pipelines/flows/*`, `scripts/sync-collab-workbook.sh`.
- **Agent 2**: `cli/src/colab/{agentic.py, schema.py, scaffold.py, flow.py, comfy.py, media.py, backends.py, colab.py}`.
- **Agent 3** (this WO): `box/core/auth_pix.py`, `box/sites/{huggingface,civitai}/`, `box/catalog/*`, `cli/src/compute/catalog_db.py`, `gtk/views/hf_model_graph_view.py`, `box/tests/test_box_sites_catalog.py`, this doc.

## 2. Adapter contract

Every catalog adapter subclasses `box.catalog.base.CatalogAdapter` and
registers via `register_adapter()`. Two entry points, one payload shape:

- `fetch_item(url, account=None)` → `{"models": [...], "edges": [(src, dst, rel, weight)]}`.
- `sync_batch(limit, pages, account)` → same shape, plus optional `task_count`.

Model rows match the `catalog_db.models` columns exactly
(`id, source, kind, name, base_model, library, license, sha256,
trained_words, downloads, likes, nsfw, poi, gated, url`).

Policy invariants (non-negotiable):
- `poi=1` rows are stored as blocked tombstones. Adapters MUST NOT emit
  routing/`pairs_with` edges touching them; `query_loras_for_base()` and
  `export_graph_json()` MUST filter them.
- Civitai ingest is REST v1 only. Image-recipe URLs (`/images/<id>`) are the
  sole sanctioned source of `pairs_with` checkpoint↔LoRA edges.

## 3. Data flow

```text
pix keys.json ──► box/core/auth_pix.py ──► box/sites/<name>/adapter.py
                                                      │ fetch_item / sync_batch
                                                      ▼
                                    cli/src/compute/catalog_db.py (ingest_from_box)
                                                      │ models / model_edges
                                                      ▼
                                    config/schemas/hf_model_graph.json (export-graph)
                                     ╱                                ╲
                    cli/src/colab/scaffold.py              gtk/views/hf_model_graph_view.py
```

## 4. Lift-and-shim plan (post-merge, `cli/src/studio/`)

When the studio tree lands, move `schema.py`, `scaffold.py`, `flow.py`,
`media.py`, `agentic.py` from `cli/src/colab/` to `cli/src/studio/` and
leave exactly three lines per module in the old location:

```python
"""Lifted to cli.src.studio.<name> per WO-STUDIO-BUS-001."""
from cli.src.studio.<name> import *  # noqa: F401,F403
```

No new imports of `colab.*` for moved modules after the lift; update
`colab.py` lazy-import table to point at `studio.*`.

## 5. Verification

```bash
pytest box/tests/test_box_sites_catalog.py -v   # mocked HTTP, zero live network
python3 -m compute.catalog_db stats --db ~/.config/pix/colab/catalog.db
```
