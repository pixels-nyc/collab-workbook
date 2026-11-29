#!/usr/bin/env python3
"""pixos colab media — local ingest buckets + push bundles (stdlib only)."""
import argparse
import hashlib
import json
import os
import shlex
import shutil
import subprocess

MEDIA_ROOT = os.environ.get(
    "PIXOS_MEDIA_DIR", os.path.expanduser("~/pixos/media"))
BUCKETS = ("inbox", "approved", "3d", "video", "audio", "evals")


def media_root():
    return MEDIA_ROOT


def ensure_layout(root=MEDIA_ROOT):
    for b in BUCKETS:
        os.makedirs(os.path.join(root, b), exist_ok=True)
    return root


def sha256_file(path, chunk=65536):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def sidecar_paths(asset_path):
    return [asset_path + ".pixos.json", asset_path + ".meta.json",
            asset_path + ".provenance.json"]


def load_index(root=MEDIA_ROOT):
    idx = os.path.join(root, "index.jsonl")
    entries = {}
    try:
        with open(idx) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if e.get("sha256"):
                    entries[e["sha256"]] = e
    except FileNotFoundError:
        pass
    return entries


def stage_asset(src, bucket="inbox", root=MEDIA_ROOT, meta=None):
    ensure_layout(root)
    if bucket not in BUCKETS:
        raise ValueError(f"unknown bucket: {bucket}")
    digest = sha256_file(src)
    index = load_index(root)
    if digest in index:
        e = dict(index[digest])
        e["deduped"] = True
        return e
    fname = os.path.basename(src)
    dest = os.path.join(root, bucket, f"{digest[:10]}_{fname}")
    shutil.copy2(src, dest)
    for side in sidecar_paths(src):
        if os.path.exists(side):
            shutil.copy2(side, os.path.join(
                root, bucket, f"{digest[:10]}_{os.path.basename(side)}"))
    entry = {"sha256": digest, "bucket": bucket, "path": dest,
             "fname": fname, "meta": meta or {}, "deduped": False}
    with open(os.path.join(root, "index.jsonl"), "a") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def push_bundle(asset_path, remote=None, remote_dir=None, peer_host=None,
                remote_bucket="inbox"):
    peer = peer_host or remote
    if peer is None:
        raise TypeError("push_bundle() requires peer_host (or remote)")
    if remote_dir is None:
        remote_dir = f"~/pixos/media/{remote_bucket}"
    try:
        digest = sha256_file(asset_path)
    except (OSError, FileNotFoundError):
        digest = None
    remote_index = "$HOME/pixos/media/index.jsonl"
    subprocess.run(["ssh", peer, f"mkdir -p {shlex.quote(remote_dir)}"],
                   check=True)
    token = digest if digest else os.path.basename(asset_path)
    check = subprocess.run(
        ["ssh", peer,
         f"grep -Fq {shlex.quote(token)} {remote_index} 2>/dev/null"],
        capture_output=True, text=True)
    if check.returncode == 0:
        return {"pushed": False, "reason": "already present"}
    files = [asset_path] + [s for s in sidecar_paths(asset_path)
                            if os.path.exists(s)]
    subprocess.run(["scp"] + files + [f"{peer}:{remote_dir}/"], check=True)
    if digest:
        row = {"sha256": digest, "bucket": remote_bucket,
               "fname": os.path.basename(asset_path),
               "source": "push_bundle"}
        subprocess.run(
            ["ssh", peer,
             f"printf '%s\\n' {shlex.quote(json.dumps(row))} >> {remote_index}"],
            check=True)
    return {"pushed": True, "files": files}


def build_parser():
    p = argparse.ArgumentParser(prog="media",
                                description="media ingest buckets")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stage", help="stage asset into a bucket")
    s.add_argument("src")
    s.add_argument("--bucket", default="inbox")
    s.add_argument("--root", default=MEDIA_ROOT)
    pu = sub.add_parser("push", help="push asset bundle to remote")
    pu.add_argument("asset")
    pu.add_argument("peer_host", nargs="?", default=None)
    pu.add_argument("--peer-host", dest="peer_host_opt", default=None)
    pu.add_argument("--remote", dest="remote_opt", default=None)
    pu.add_argument("--remote-bucket", default="inbox")
    pu.add_argument("--remote-dir", default=None)
    ls = sub.add_parser("ls", help="list index entries")
    ls.add_argument("--root", default=MEDIA_ROOT)
    ls.add_argument("--bucket", default=None)
    ls.add_argument("--json", action="store_true")
    return p


def main(argv=None):
    p = build_parser()
    a = p.parse_args(argv)
    if a.cmd == "stage":
        print(json.dumps(stage_asset(a.src, a.bucket, a.root), indent=2))
    elif a.cmd == "push":
        peer = a.peer_host_opt or a.peer_host or a.remote_opt
        print(json.dumps(push_bundle(a.asset, peer_host=peer,
                                     remote_dir=a.remote_dir,
                                     remote_bucket=a.remote_bucket),
                         indent=2))
    elif a.cmd == "ls":
        rows = list(load_index(a.root).values())
        if a.bucket:
            rows = [e for e in rows if e.get("bucket") == a.bucket]
        if a.json:
            print(json.dumps(rows))
        else:
            print(json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
