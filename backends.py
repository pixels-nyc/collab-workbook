#!/usr/bin/env python3
"""Provider-agnostic GPU compute backends: local, fleet, colab, runpod, ssh.

Flow router calls parse_backend_spec / backend_status / backend_forward /
backend_stop with a single spec string; each backend maps onto the same
(name, endpoint) contract. Stdlib only.
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import urllib.request

RUNPOD_GQL = "https://api.runpod.io/graphql"
LOCAL_PORTS = (8188, 8000, 7860)


def parse_backend_spec(spec):
    """Split 'kind[:detail]' into (kind, detail). Unknown kinds exit."""
    if not spec:
        sys.exit("error: empty --backend spec.")
    kind, _, detail = spec.partition(":")
    kind = kind.strip().lower()
    detail = detail.strip()
    if kind in ("local", "colab", "runpod", "fleet", "ssh", "auto"):
        return kind, detail
    sys.exit(f"error: unknown backend '{spec}'. "
             "expected local|fleet:<host>|colab[:account]|runpod|ssh:<target>[:port]|auto.")


def _port_open(port, host="127.0.0.1"):
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def _ssh_forward(ssh_target, remote_port, local_port, ssh_port=None):
    if _port_open(local_port):
        return None
    cmd = ["ssh", "-N", "-o", "ServerAliveInterval=30"]
    if ssh_port:
        cmd += ["-p", str(ssh_port)]
    cmd += ["-L", f"{local_port}:localhost:{remote_port}", ssh_target]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    return proc


def _split_ssh_target(detail):
    """Split 'user@host[:port]' into (target, port|None)."""
    if ":" in detail and detail.rsplit(":", 1)[1].isdigit():
        target, port = detail.rsplit(":", 1)
        return target, port
    return detail, None


def _load_colab():
    """Lazy-load colab.colab (avoids import cycles; works as script or package)."""
    try:
        from cli.src.colab import colab as _c
        return _c
    except ImportError:
        pass
    try:
        import colab as _c2
        return _c2
    except ImportError:
        pass
    import importlib.util as _ilu
    path = os.path.join(os.path.dirname(os.path.realpath(__file__)), "colab.py")
    spec = _ilu.spec_from_file_location("colab_colab_mod", path)
    mod = _ilu.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _runpod_key():
    key = os.environ.get("RUNPOD_API_KEY", "").strip()
    if key:
        return key
    try:
        _c = _load_colab()
    except Exception:
        _c = None
    if _c is not None:
        try:
            pix = _c._pix_store()
            if pix is not None:
                store = pix.load_store()
                for _acct, provs in (store.get("accounts", {}) or {}).items():
                    tok = ((provs or {}).get("runpod", {}) or {}).get("key")
                    if tok:
                        return tok
        except Exception:
            pass
    return ""


def _runpod_gql(query, variables=None):
    key = _runpod_key()
    if not key:
        sys.exit("error: no RunPod API key. Set RUNPOD_API_KEY or "
                 "onboard via pix keys.json (provider 'runpod').")
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(
        RUNPOD_GQL, data=body,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def backend_status(spec):
    kind, detail = parse_backend_spec(spec)
    if kind == "local":
        open_ports = [p for p in LOCAL_PORTS if _port_open(p)]
        return {"backend": spec, "kind": kind, "active": bool(open_ports),
                "open_ports": open_ports}
    if kind == "fleet":
        if not detail:
            sys.exit("error: fleet backend needs a host: fleet:<host>.")
        out = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=5", detail, "nvidia-smi", "-L"],
            capture_output=True, text=True)
        gpus = [l.strip() for l in (out.stdout or "").splitlines() if l.strip()]
        return {"backend": spec, "kind": kind, "host": detail,
                "active": out.returncode == 0, "gpus": gpus}
    if kind == "colab":
        _c = _load_colab()
        acct = detail or None
        sessions = [{"name": n, "gpu": g,
                     "cost_rate": f"${_c.CU_PER_HR.get(g, 0):.2f} CU/hr"}
                    for n, g in _c._load_sessions(acct)]
        return {"backend": spec, "kind": kind, "account": acct,
                "active": bool(sessions), "sessions": sessions}
    if kind == "runpod":
        data = _runpod_gql("{ myself { pods { id name desiredStatus "
                           "costPerHr imageName } } }")
        pods = (((data.get("data") or {}).get("myself") or {}).get("pods")) or []
        norm = [{"name": p.get("name"), "id": p.get("id"),
                 "status": p.get("desiredStatus"),
                 "cost_rate": f"${float(p.get('costPerHr') or 0):.2f}/hr",
                 "endpoint": f"https://{p.get('id')}-8188.proxy.runpod.net"
                             if p.get("id") else ""}
                for p in pods]
        return {"backend": spec, "kind": kind,
                "active": any(p.get("desiredStatus") == "RUNNING" for p in pods),
                "pods": norm}
    if kind == "ssh":
        if not detail:
            sys.exit("error: ssh backend needs a target: ssh:<target>[:port].")
        return {"backend": spec, "kind": kind, "target": detail,
                "active": None, "note": "reachability checked on forward."}
    sys.exit(f"error: unknown backend '{spec}'.")


def backend_forward(spec, name, remote_port, local_port=None):
    kind, detail = parse_backend_spec(spec)
    local_port = local_port or remote_port
    if kind == "local":
        return f"http://localhost:{remote_port}"
    if kind == "fleet":
        if not detail:
            sys.exit("error: fleet backend needs a host: fleet:<host>.")
        _ssh_forward(detail, remote_port, local_port)
        return f"http://localhost:{local_port}"
    if kind == "colab":
        _c = _load_colab()
        acct = detail or None
        host = _c._ssh_host(name, acct)
        _ssh_forward(host, remote_port, local_port)
        return f"http://localhost:{local_port}"
    if kind == "runpod":
        data = _runpod_gql("{ myself { pods { id name desiredStatus } } }")
        pods = (((data.get("data") or {}).get("myself") or {}).get("pods")) or []
        pod = next((p for p in pods if p.get("name") == name or
                    p.get("id") == name), None)
        if pod is None:
            sys.exit(f"error: no runpod pod named '{name}'.")
        return (f"https://{pod.get('id')}-{remote_port}.proxy.runpod.net"
                if pod.get("id") else f"https://{name}-{remote_port}"
                ".proxy.runpod.net")
    if kind == "ssh":
        if not detail:
            sys.exit("error: ssh backend needs a target: ssh:<target>[:port].")
        target, ssh_port = _split_ssh_target(detail)
        _ssh_forward(target, remote_port, local_port, ssh_port)
        return f"http://localhost:{local_port}"
    if kind == "auto":
        if _port_open(remote_port):
            return f"http://localhost:{remote_port}"
        return backend_forward("colab", name, remote_port, local_port)
    sys.exit(f"error: unknown backend '{spec}'.")


def backend_stop(spec, name):
    kind, detail = parse_backend_spec(spec)
    if kind in ("local", "fleet", "ssh"):
        return False  # no-op: nothing provider-side to tear down
    if kind == "colab":
        _c = _load_colab()
        _c.cmd_down(argparse.Namespace(name=name, account=detail or None,
                                       all=False, idle=None))
        return True
    if kind == "runpod":
        _runpod_gql("mutation($id: String!) { podStop(input: {podId: $id}) }",
                    {"id": name})
        return True
    sys.exit(f"error: unknown backend '{spec}'.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="backends")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("status")
    s.add_argument("--backend", required=True)
    f = sub.add_parser("forward")
    f.add_argument("--backend", required=True)
    f.add_argument("--name", required=True)
    f.add_argument("--remote-port", type=int, required=True)
    f.add_argument("--local-port", type=int, default=None)
    d = sub.add_parser("stop")
    d.add_argument("--backend", required=True)
    d.add_argument("--name", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "status":
        print(json.dumps(backend_status(args.backend), indent=2))
    elif args.cmd == "forward":
        print(backend_forward(args.backend, args.name,
                              args.remote_port, args.local_port))
    elif args.cmd == "stop":
        print(json.dumps({"stopped": backend_stop(args.backend, args.name)}))


if __name__ == "__main__":
    main()
