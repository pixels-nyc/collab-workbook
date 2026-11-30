"""CLI entrypoint for PixOS 3-tier ServiceRouter (`doctor` and `route`)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

from compute.colab_driver import ColabServiceDriver
from compute.container_driver import ContainerServiceDriver
from compute.exe_driver import ExeDevServiceDriver
from compute.free_api_driver import FreeApiServiceDriver
from compute.service_driver import ServiceSpec
from compute.service_router import ServiceRouter


def build_router(pix_dir: Optional[Path] = None) -> ServiceRouter:
    pdir = pix_dir or (Path.home() / ".config" / "pix")
    kiri = ContainerServiceDriver("kiri")
    docker = ContainerServiceDriver("docker")
    free_api = FreeApiServiceDriver(pix_dir=pdir)
    colab = ColabServiceDriver(pix_dir=pdir)
    exe_dev = ExeDevServiceDriver()
    return ServiceRouter(
        {"kiri": kiri, "docker": docker, "free_api": free_api, "colab": colab, "exe_dev": exe_dev},
        pix_dir=pdir,
    )


def main(argv: Optional[list[str]] = None, *, router: Optional[ServiceRouter] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    from common.remote_exec import is_self_host, proxy_to_node, strip_flag
    target_node, raw_argv = strip_flag(raw_argv, "--node")
    if target_node and not is_self_host(target_node):
        return proxy_to_node("pixos-service", target_node, raw_argv)
    argv = raw_argv
    parser = argparse.ArgumentParser(prog="pixos-service", description="PixOS 3-tier service router.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", help="0-CU health check across kiri, docker, free_api, and colab.")
    d.add_argument("--json", action="store_true", help="print JSON output")

    r = sub.add_parser("route", help="Dry-run which tier handles a given service kind.")
    r.add_argument("kind", help="service kind (llm_fast, llm, mcp, tool, audio, inpaint, comfyui)")
    r.add_argument("--driver", default="auto", help="force driver (auto|kiri|docker|free_api|colab)")
    r.add_argument("--json", action="store_true", help="print JSON output")

    tr = sub.add_parser("trial", help="Run a containerized creative package trial (Docker/Kiri) and write SHA-256 receipt.")
    tr.add_argument("package_dir", help="path to apps/<pkg> directory containing manifest.json")
    tr.add_argument("--in", dest="in_dir", required=True, help="input directory mounted at /in:ro")
    tr.add_argument("--out", dest="out_dir", required=True, help="output directory mounted at /out:rw")
    tr.add_argument("--engine", default="auto", help="container engine (auto|kiri|docker)")
    tr.add_argument("--json", action="store_true", help="print JSON receipt summary")

    args = parser.parse_args(argv)
    rt = router or build_router()

    if args.cmd == "doctor":
        rep = rt.doctor_all()
        if args.json:
            print(json.dumps(rep, indent=2))
        else:
            for name, info in rep["drivers"].items():
                state = "OK" if info.get("ok") else ",".join(info.get("issues") or ["unhealthy"])
                print(f"{name:10s} [{state}]")
        return 0 if rep["ok"] else 1

    if args.cmd == "route":
        spec = ServiceSpec(name=f"dryrun-{args.kind}", kind=args.kind, preferred_driver=args.driver)
        try:
            chosen, _ = rt.select_driver(spec)
            payload = {"ok": True, "kind": args.kind, "driver": chosen}
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                print(f"{args.kind} -> {chosen}")
            return 0
        except RuntimeError as exc:
            payload = {"ok": False, "kind": args.kind, "error": str(exc)}
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 1

    if args.cmd == "trial":
        from compute.island_telemetry import IslandPublisher
        from compute.package_testbed import run_package_trial
        res = run_package_trial(
            Path(args.package_dir),
            input_dir=Path(args.in_dir),
            output_dir=Path(args.out_dir),
            engine=args.engine,
            publisher=IslandPublisher(),
        )
        payload = {
            "ok": res.ok, "package": res.package, "engine": res.engine,
            "elapsed_s": res.elapsed_s, "receipt": str(res.receipt_path),
            "files": res.files,
        }
        print(json.dumps(payload, indent=2) if args.json else f"{res.package} ({res.engine}): {'OK' if res.ok else 'FAIL'} -> {res.receipt_path}")
        return 0 if res.ok else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
