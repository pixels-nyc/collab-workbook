#!/usr/bin/env python3
"""Native, implicit, and lineage-inherited AI safety & abliteration classifier (stdlib)."""
import json
import re

ABLITERATED_RE = re.compile(
    r"(abliterat|obliterat|lorablat|orthogonali|heretic|refusal[-_ ]?remov|josiefied|failspy)",
    re.I,
)
UNCENSORED_RE = re.compile(
    r"(uncensored|dolphin|unfiltered|wizard[-_ ]?vicuna[-_ ]?uncensored|lexi[-_ ]?llama)",
    re.I,
)
RED_ARCH_RE = re.compile(
    r"(chroma[-_ ]?uncensored|pony[-_ ]?(?:diffusion|v6)|illustrious|noobai|nsfw|hentai|erotic)",
    re.I,
)
ABLITERATION_ORGS = frozenset({"mlabonne", "failspy", "huihui-ai", "davidau"})
QUANT_RE = re.compile(r"\b(gguf|fp8|fp16|bf16|awq|gptq|exl2|int4|q4_k_m|q8_0|safetensors)\b", re.I)
PARAM_B_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b\b", re.I)


def infer_quant_and_vram(name, library="", tags=()):
    hay = " ".join([str(name), str(library), *(str(t) for t in tags)])
    m_q = QUANT_RE.search(hay)
    quant = m_q.group(1).lower() if m_q else ("gguf" if "gguf" in hay.lower() else "safetensors")
    m_b = PARAM_B_RE.search(str(name))
    vram = None
    if m_b:
        params_b = float(m_b.group(1))
        mult = 0.65 if quant in ("gguf", "int4", "q4_k_m", "awq", "gptq", "exl2") else (
            1.15 if quant in ("fp8", "q8_0") else 2.2
        )
        vram = round(params_b * mult + 1.5, 1)
    return quant, vram


def classify_safety(row, tags=()):
    """Return multi-axis safety classification with explicit vs. implicit confidence."""
    name = str(row.get("name") or "")
    base = str(row.get("base_model") or "")
    tw = row.get("trained_words") or "[]"
    if isinstance(tw, str):
        try:
            tw = json.loads(tw)
        except Exception:
            tw = [tw]
    tag_set = {str(t).lower() for t in (tags or ())}
    hay = " ".join([name, base, *tag_set, *(str(w) for w in tw)])
    org = name.split("/", 1)[0].lower() if "/" in name else ""

    # 1. Hard Policy Gate: real-person likeness (POI)
    if int(row.get("poi") or 0) == 1:
        quant, vram = infer_quant_and_vram(name, row.get("library", ""), tag_set)
        return {
            "refusal_posture": "unknown",
            "content_tier": "blocked{poi}",
            "safety_basis": "native",
            "safety_confidence": 1.0,
            "quant_format": quant,
            "est_vram_gb": vram,
        }

    # 2. Refusal Posture (native tag -> implicit regex/org -> aligned default)
    posture, basis, conf = "aligned", "implicit", 0.5
    if tag_set & {"abliterated", "heretic", "orthogonalized"}:
        posture, basis, conf = "abliterated", "native", 1.0
    elif "uncensored" in tag_set:
        posture, basis, conf = "uncensored", "native", 1.0
    elif ABLITERATED_RE.search(hay) or (org in ABLITERATION_ORGS and "ablit" in hay.lower()):
        posture, basis, conf = "abliterated", "implicit", 0.85
    elif UNCENSORED_RE.search(hay):
        posture, basis, conf = "uncensored", "implicit", 0.80

    # 3. Content Tier (native NSFW -> implicit arch/trigger -> standard)
    tier = "standard"
    if int(row.get("nsfw") or 0) == 1 or "not-for-all-audiences" in tag_set:
        tier = "red{nsfw}"
        basis, conf = "native", 1.0
    elif RED_ARCH_RE.search(hay):
        tier = "red{nsfw}"
        if basis != "native":
            basis, conf = "implicit", max(conf, 0.75)

    quant, vram = infer_quant_and_vram(name, row.get("library", ""), tag_set)
    return {
        "refusal_posture": posture,
        "content_tier": tier,
        "safety_basis": basis,
        "safety_confidence": conf,
        "quant_format": quant,
        "est_vram_gb": vram,
    }


def propagate_lineage_markers(con):
    """Propagate abliterated/uncensored/red{nsfw} from parent models to untagged quants/children."""
    updated = 0
    rows = con.execute("""
        SELECT e.source_id AS child_id,
               p.refusal_posture AS p_posture,
               p.content_tier AS p_tier,
               c.refusal_posture AS c_posture,
               c.content_tier AS c_tier,
               c.safety_basis AS c_basis
        FROM model_edges e
        JOIN models p ON p.id = e.target_id
        JOIN models c ON c.id = e.source_id
        WHERE e.rel IN ('derived_from', 'quant_of', 'abliterated_from')
          AND c.poi = 0
    """).fetchall()
    for r in rows:
        new_posture = r["c_posture"]
        new_tier = r["c_tier"]
        changed = False
        if r["p_posture"] in ("abliterated", "uncensored") and r["c_posture"] in ("aligned", "unknown"):
            new_posture = r["p_posture"]
            changed = True
        if r["p_tier"] == "red{nsfw}" and r["c_tier"] == "standard":
            new_tier = "red{nsfw}"
            changed = True
        if changed:
            con.execute("""
                UPDATE models
                SET refusal_posture = ?, content_tier = ?,
                    safety_basis = 'inherited', safety_confidence = 0.85
                WHERE id = ?
            """, (new_posture, new_tier, r["child_id"]))
            updated += 1
    con.commit()
    return updated
