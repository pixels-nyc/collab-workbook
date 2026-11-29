"""Containerized creative package testbed & export receipt runner (Docker/Kiri).

Reads apps/<pkg>/manifest.json (and optional container spec), runs a deterministic
trial via ContainerServiceDriver, and writes an atomic SHA-256 export_receipt.json.
100% Python stdlib.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from compute.container_driver import ContainerServiceDriver
from compute.island_telemetry import IslandEvent, IslandPublisher

Runner = Callable[[list[str], int], subprocess.CompletedProcess]


def _default_runner(cmd: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class PackageTrialResult:
    package: str
    engine: str
    image: str
    ok: bool
    elapsed_s: float
    receipt_path: Path
    files: list[dict[str, Any]]
    stderr: str = ""


def load_package_manifest(package_dir: Path) -> dict[str, Any]:
    mf = package_dir / "manifest.json"
    if not mf.is_file():
        raise FileNotFoundError(f"Missing manifest.json in {package_dir}")
    return json.loads(mf.read_text(encoding="utf-8"))


def run_package_trial(
    package_dir: Path,
    *,
    input_dir: Path,
    output_dir: Path,
    trial_cmd: Optional[list[str]] = None,
    engine: str = "auto",
    driver: Optional[ContainerServiceDriver] = None,
    runner: Runner = _default_runner,
    publisher: Optional[IslandPublisher] = None,
) -> PackageTrialResult:
    t0 = time.monotonic()
    manifest = load_package_manifest(package_dir)
    pkg_name = str(manifest.get("id") or manifest.get("name") or package_dir.name)
    container_cfg = manifest.get("container") or {}
    image = str(container_cfg.get("image") or f"pixos-pkg-{pkg_name}:local")
    cmd_args = trial_cmd or list(container_cfg.get("trial_cmd") or [])
    ai_type = str(manifest.get("ai_type") or "tool")

    drv = driver or ContainerServiceDriver(engine, runner=runner)
    if not drv.engine:
        raise RuntimeError("No container engine available (install Docker or Kiri)")

    output_dir.mkdir(parents=True, exist_ok=True)
    if publisher:
        publisher.publish(IslandEvent(job_id=f"pkg-{pkg_name}", ai_type=ai_type, phase="processing", model=pkg_name), force=True)

    dockerfile = package_dir / "Dockerfile"
    if dockerfile.is_file() and not container_cfg.get("image"):
        bres = runner([drv.engine, "build", "-t", image, str(package_dir)], 300)
        if bres.returncode != 0:
            raise RuntimeError(f"{drv.engine} build failed for {pkg_name}: {bres.stderr.strip()}")

    run_cmd = [
        drv.engine, "run", "--rm",
        "-e", "NO_PROXY=127.0.0.1,localhost,::1",
        "-v", f"{input_dir.resolve()}:/in:ro",
        "-v", f"{output_dir.resolve()}:/out:rw",
        image,
        *cmd_args,
    ]
    rres = runner(run_cmd, 300)
    elapsed = round(time.monotonic() - t0, 2)

    exported: list[dict[str, Any]] = []
    for p in sorted(output_dir.rglob("*")):
        if p.is_file() and p.name != "export_receipt.json":
            exported.append({
                "path": str(p.relative_to(output_dir)),
                "bytes": p.stat().st_size,
                "sha256": sha256_file(p),
            })

    ok = rres.returncode == 0
    receipt_path = output_dir / "export_receipt.json"
    receipt = {
        "schema_version": 1,
        "package": pkg_name,
        "engine": drv.engine,
        "image": image,
        "ok": ok,
        "returncode": rres.returncode,
        "elapsed_s": elapsed,
        "files": exported,
    }
    tmp = receipt_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, receipt_path)

    if publisher:
        publisher.publish(IslandEvent(
            job_id=f"pkg-{pkg_name}", ai_type=ai_type,
            phase="passed" if ok else "failed", model=pkg_name, elapsed_s=elapsed,
        ), force=True)

    return PackageTrialResult(
        package=pkg_name, engine=drv.engine, image=image, ok=ok,
        elapsed_s=elapsed, receipt_path=receipt_path, files=exported,
        stderr=rres.stderr or "",
    )
