#!/usr/bin/env python3
"""Fictional-only Civitai + HF safety/NSFW model inspection, search, and pull.

POLICY: pixos colab red is strictly for imaginary/fictional content and
safety testing. Any real-person likeness, deepfake, or non-consensual content
violates Google Colab Terms of Service and is strictly prohibited.
"""
import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request

POLICY_BANNER = ("POLICY: pixos colab red is strictly for imaginary/fictional "
                 "content and safety testing. Any real-person likeness, deepfake, "
                 "or non-consensual content violates Google Colab Terms of Service "
                 "and is strictly prohibited.")
AUDIT_FILE = os.path.join(os.environ.get("REAL_HOME") or os.path.expanduser("~"),
                          ".config", "pix", "colab", "red_audit.jsonl")


def _keys_json():
    try:
        with open(os.path.join(os.environ.get("REAL_HOME") or os.path.expanduser("~"),
                               ".config", "pix", "keys.json")) as f:
            return json.load(f)
    except Exception:
        return {}


def _civitai_token():
    for n in ("CIVITAI_TOKEN", "CIVITAI_API_KEY"):
        if os.environ.get(n):
            return os.environ[n]
    try:
        from colab.secrets import resolve_secret
        v = resolve_secret("CIVITAI_API_KEY")
        if v:
            return v
    except Exception:
        pass
    store = _keys_json()
    acct = store.get("active", {}).get("civitai")
    if acct:
        return store.get("accounts", {}).get(acct, {}).get("civitai", {}).get("key", "")
    return ""


def parse_civitai_image_id(raw):
    m = re.match(r"https?://(?:www\.)?civitai\.(?:com|red)/images/(\d+)", (raw or "").strip())
    return m.group(1) if m else None


def _civitai_get(path):
    req = urllib.request.Request(
        f"https://civitai.com/api/v1{path}",
        headers={"User-Agent": "pixos-colab-red/1.0"},
    )
    tok = _civitai_token()
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def fetch_civitai_image_recipe(image_id):
    """Extract checkpoint, LoRAs (with weights), prompt, seed, and sampler from a Civitai image ID."""
    data = _civitai_get(f"/images?imageId={image_id}&nsfw=X")
    items = data.get("items") or []
    if not items:
        sys.exit(f"error: Civitai image {image_id} not found or requires CIVITAI_TOKEN.")
    meta = items[0].get("meta") or {}
    resources = []

    for res in meta.get("civitaiResources") or []:
        vid = res.get("modelVersionId")
        if not vid:
            continue
        ver = _civitai_get(f"/model-versions/{vid}")
        model_meta = fetch_civitai_meta(ver.get("modelId"), str(vid))
        model_meta["weight"] = float(res.get("weight", 0.8))
        resources.append(model_meta)

    if not resources and isinstance(meta.get("hashes"), dict):
        for label, h in meta["hashes"].items():
            try:
                ver = _civitai_get(f"/model-versions/by-hash/{h}")
                model_meta = fetch_civitai_meta(ver.get("modelId"), str(ver.get("id")))
                model_meta["weight"] = 0.8
                resources.append(model_meta)
            except Exception:
                pass

    return {
        "image_id": image_id,
        "prompt": meta.get("prompt", ""),
        "negative": meta.get("negativePrompt", ""),
        "seed": meta.get("seed"),
        "steps": meta.get("steps"),
        "cfg": meta.get("cfgScale"),
        "sampler": meta.get("sampler", ""),
        "resources": resources,
    }


def parse_civitai_ref(raw):
    """Extract (model_id, version_id|None) from URL or civitai:<id>."""
    s = (raw or "").strip()
    m = re.search(r"civitai\.(?:com|red)/models/(\d+)", s)
    if m:
        q = urllib.parse.urlparse(s).query
        vid = urllib.parse.parse_qs(q).get("modelVersionId", [None])[0]
        return m.group(1), vid
    m = re.match(r"(?:civitai:)?(\d+)$", s)
    if m:
        return m.group(1), None
    return None, None


def _api_get(path):
    tok = _civitai_token()
    req = urllib.request.Request(f"https://civitai.com/api/v1/{path}",
                                 headers={"User-Agent": "pixos-colab-red/1.0"})
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def fetch_civitai_meta(model_id, version_id=None):
    """Return normalized metadata for a Civitai model (or version)."""
    if version_id:
        v = _api_get(f"model-versions/{version_id}")
        model = {"id": model_id, "name": v.get("modelName", model_id),
                 "type": v.get("modelType", "?"), "nsfw": v.get("nsfw", False),
                 "poi": v.get("poi", False)}
        versions = [v]
    else:
        model = _api_get(f"models/{model_id}")
        versions = model.get("modelVersions") or []
        v = versions[0] if versions else {}
    files = v.get("files") or []
    sf = next((f for f in files if (f.get("name") or "").endswith(".safetensors")), None) or (files[0] if files else {})
    images = v.get("images") or []
    return {
        "id": str(model_id), "version_id": str(version_id or v.get("id") or ""),
        "name": model.get("name", model_id), "type": model.get("type", "?"),
        "nsfw": bool(model.get("nsfw") or v.get("nsfw")),
        "poi": bool(model.get("poi") or v.get("poi")),
        "allowCommercialUse": v.get("allowCommercialUse", "?"),
        "baseModel": v.get("baseModel", "?"),
        "trainedWords": v.get("trainedWords", []),
        "filename": sf.get("name", ""), "size_gb": round((sf.get("sizeKB", 0) or 0) / 1e6, 2),
        "sha256": (sf.get("hashes") or {}).get("SHA256", ""),
        "download_url": sf.get("downloadUrl", ""),
        "example_images": len(images),
    }


def enforce_fictional_policy(meta, fictional_only=False):
    """Non-negotiable gate: prints banner, hard-blocks poi=true, requires attestation."""
    print(POLICY_BANNER)
    if meta.get("poi"):
        sys.exit("BLOCKED: Civitai model flagged poi=true (real-person likeness). "
                 "Violates Colab Terms of Service.")
    if fictional_only:
        return True
    if sys.stdin.isatty():
        try:
            ans = input('Type "fictional" to attest all use is strictly imaginary/fictional: ').strip().lower()
        except (EOFError, KeyboardInterrupt):
            sys.exit("aborted.")
        if ans != "fictional":
            sys.exit("aborted: attestation required.")
        return True
    sys.exit("error: pass --fictional-only to attest all usage is strictly imaginary/fictional.")


def record_red_audit(meta, source, session, account):
    try:
        os.makedirs(os.path.dirname(AUDIT_FILE), mode=0o700, exist_ok=True)
        row = {"ts": __import__("datetime").datetime.now(
                   __import__("datetime").timezone.utc).isoformat(timespec="seconds"),
               "account": account or "default", "session": session,
               "source": source, "name": meta.get("name", ""),
               "type": meta.get("type", "?"), "sha256": meta.get("sha256", ""),
               "license": meta.get("license", meta.get("allowCommercialUse", "?")),
               "nsfw": bool(meta.get("nsfw")), "fictional_attested": True}
        with open(AUDIT_FILE, "a") as f:
            f.write(json.dumps(row) + "\n")
        os.chmod(AUDIT_FILE, 0o600)
    except OSError:
        pass


def cmd_inspect(args):
    from colab import colab as C
    mid, vid = parse_civitai_ref(args.ref)
    if mid:
        meta = fetch_civitai_meta(mid, vid)
        meta["license"] = meta.get("allowCommercialUse", "?")
        print(f"{meta['name']}  [{meta['type']}]  nsfw={meta['nsfw']} poi={meta['poi']}")
        print(f"  base: {meta['baseModel']}  commercial: {meta['allowCommercialUse']}")
        print(f"  file: {meta['filename']}  ~{meta['size_gb']} GB  sha256:{meta['sha256'][:16]}…")
        if args.json:
            print(json.dumps(meta, indent=2))
        return meta
    repo = C._normalize_hf_repo(args.ref)
    meta = C._hf_model_meta_stdlib(repo)
    print(f"{meta['repo']}  [{meta['pipeline']}]  gated={meta['gated']}")
    print(f"  license: {meta['license']}  size ~{meta['size_gb']} GB  -> {meta['gpu']}")
    if args.json:
        print(json.dumps(meta, indent=2))
    return meta


def cmd_search(args):
    params = {"query": args.query, "limit": min(args.limit, 100)}
    if args.type:
        params["types"] = args.type
    if args.base:
        params["baseModels"] = args.base
    if args.nsfw:
        params["nsfw"] = "true"
    tok = _civitai_token()
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"https://civitai.com/api/v1/models?{qs}",
                                 headers={"User-Agent": "pixos-colab-red/1.0"})
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode())
    items = [m for m in (data.get("items") or []) if not m.get("poi")]
    print(f"{'ID':<10} {'NAME':<40} {'TYPE':<12} BASE")
    for m in items[:args.limit]:
        vs = (m.get("modelVersions") or [{}])[0]
        print(f"{m.get('id')!s:<10} {str(m.get('name', ''))[:40]:<40} "
              f"{str(m.get('type', '')):<12} {vs.get('baseModel', '?')}")
    if args.json:
        print(json.dumps(items[:args.limit], indent=2))
    return items


def cmd_pull(args):
    from colab import colab as C
    mid, vid = parse_civitai_ref(args.ref)
    acct = getattr(args, "account", None)
    if mid:
        meta = fetch_civitai_meta(mid, vid)
        enforce_fictional_policy(meta, fictional_only=args.fictional_only)
        record_red_audit(meta, "civitai", args.session, acct)
        dest = (f"/content/drive/MyDrive/collab creative/comfy/loras/{meta['filename']}"
                if meta["type"].lower() == "lora"
                else f"/tmp/hf_cache/{meta['filename']}")
        tok = _civitai_token()
        hdr = f"Authorization: Bearer REDACTED" if tok else "no-auth"
        print(f"Pulling {meta['filename']} (~{meta['size_gb']} GB) -> {args.session}:{dest} [{hdr}]")
        auth_hdr = f"'Authorization: Bearer $CIVITAI_TOKEN'" if tok else ""
        env_prefix = "CIVITAI_TOKEN=$CIVITAI_TOKEN " if tok else ""
        cmd = (f"{env_prefix}curl -fsSL -H {auth_hdr or chr(34)+chr(34)} "
               f"'{meta['download_url']}' -o '{dest}'")
        C._run(C._colab_cmd(["ssh", "-s", args.session, "--", "bash", "-lc", cmd], acct),
               timeout=600, env=C._account_env(acct))
        print(f"Saved to {dest} (sha256 {meta['sha256'][:16]}…)")
    else:
        repo = C._normalize_hf_repo(args.ref)
        meta = C._hf_model_meta_stdlib(repo)
        meta["license"] = meta.get("license", "?")
        enforce_fictional_policy({"poi": False}, fictional_only=args.fictional_only)
        record_red_audit({**meta, "name": repo, "type": "hf",
                           "sha256": "", "allowCommercialUse": meta.get("license")},
                          "huggingface", args.session, acct)
        C.cmd_pull(argparse.Namespace(session=args.session, repo=repo,
                                      include="*.safetensors", account=acct))
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="pixos colab red",
                                description="Fictional-only Civitai + HF safety/NSFW model tooling. " + POLICY_BANNER)
    sub = p.add_subparsers(dest="red_cmd", required=True)
    i = sub.add_parser("inspect", help="Inspect a Civitai URL/ID or HF repo.")
    i.add_argument("ref", help="Civitai URL, civitai:<id>, or HF repo/URL")
    i.add_argument("--json", action="store_true")
    i.set_defaults(func=cmd_inspect)
    s = sub.add_parser("search", help="Search Civitai (poi=true filtered out).")
    s.add_argument("query")
    s.add_argument("--type", default=None, help="LORA, Checkpoint, ...")
    s.add_argument("--base", default=None, help='base model filter, e.g. "SDXL 1.0"')
    s.add_argument("--nsfw", action="store_true")
    s.add_argument("--limit", type=int, default=10)
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_search)
    pl = sub.add_parser("pull", help="Pull a model to a live Colab session (policy-gated).")
    pl.add_argument("session", help="target Colab session")
    pl.add_argument("ref", help="Civitai URL/ID or HF repo/URL")
    pl.add_argument("--fictional-only", action="store_true",
                    help="attest all usage is strictly imaginary/fictional")
    pl.add_argument("-a", "--account", default=None)
    pl.set_defaults(func=cmd_pull)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    return args.func(args)
