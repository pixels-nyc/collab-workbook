#!/usr/bin/env python3
"""Headless rclone bridge for PixOS: fast Drive LoRA/output sync without FUSE OAuth."""
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys

DEFAULT_REMOTE = os.environ.get("PIXOS_RCLONE_REMOTE", "gdrive")
DRIVE_LORAS_SUBPATH = "collab creative/comfy/loras"
DRIVE_OUTPUTS_SUBPATH = "collab creative/outputs"


def check_rclone_remote(remote=DEFAULT_REMOTE):
    """Verify rclone binary + configured remote without network calls."""
    exe = shutil.which("rclone")
    if not exe:
        return {"installed": False, "remote": remote, "configured": False, "remotes": []}
    out = subprocess.run([exe, "listremotes"], capture_output=True, text=True, check=False)
    remotes = [ln.strip().rstrip(":") for ln in (out.stdout or "").splitlines() if ln.strip()]
    return {
        "installed": True,
        "remote": remote,
        "configured": remote in remotes,
        "remotes": remotes,
    }


def archive_outputs_to_drive(local_dir, remote=DEFAULT_REMOTE,
                             subpath=DRIVE_OUTPUTS_SUBPATH, dry_run=False):
    """Copy local outputs + .pixos.json sidecars to Google Drive via headless rclone."""
    exe = shutil.which("rclone")
    if not exe:
        raise FileNotFoundError("`rclone` not installed on PATH")
    src = os.path.abspath(os.path.expanduser(local_dir))
    dst = f"{remote}:{subpath}"
    cmd = [exe, "copy", src, dst, "--transfers", "8", "--fast-list"]
    if dry_run:
        cmd.append("--dry-run")
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return {"src": src, "dst": dst, "dry_run": dry_run, "cmd": cmd, "ok": res.returncode == 0}


def sync_loras_to_vm(session, local_lora_dir, account=None,
                     vm_dir="/tmp/pixos_out/loras", dry_run=False):
    """Push local/rclone-cached LoRAs onto a warm Colab VM's fast NVMe over SSH (no Drive FUSE)."""
    from colab.colab import _ssh_host
    host = _ssh_host(session, account)
    src = os.path.abspath(os.path.expanduser(local_lora_dir))
    mkdir_cmd = ["ssh", host, f"mkdir -p {shlex.quote(vm_dir)}"]
    sync_cmd = (
        ["rsync", "-ah", "--ignore-existing", src.rstrip("/") + "/", f"{host}:{vm_dir}/"]
        if shutil.which("rsync")
        else ["scp", "-r", src, f"{host}:{vm_dir}/"]
    )
    if dry_run:
        return {"host": host, "src": src, "vm_dir": vm_dir,
                "dry_run": True, "cmds": [mkdir_cmd, sync_cmd]}
    subprocess.run(mkdir_cmd, check=True)
    subprocess.run(sync_cmd, check=True)
    return {"host": host, "src": src, "vm_dir": vm_dir, "dry_run": False, "ok": True}


def main(argv=None):
    p = argparse.ArgumentParser(prog="pixos-studio drive-sync",
                                description="Headless rclone Drive sync (0 interactive OAuth).")
    sub = p.add_subparsers(dest="cmd", required=True)
    ck = sub.add_parser("check", help="Verify rclone + configured Drive remote.")
    ck.add_argument("--remote", default=DEFAULT_REMOTE)
    ar = sub.add_parser("archive", help="Archive local outputs + .pixos.json sidecars to Drive.")
    ar.add_argument("local_dir")
    ar.add_argument("--remote", default=DEFAULT_REMOTE)
    ar.add_argument("--subpath", default=DRIVE_OUTPUTS_SUBPATH)
    ar.add_argument("--dry-run", action="store_true")
    pl = sub.add_parser("push-loras", help="Push LoRAs to a warm Colab VM NVMe over SSH.")
    pl.add_argument("session")
    pl.add_argument("local_lora_dir")
    pl.add_argument("-a", "--account", default=None)
    pl.add_argument("--vm-dir", default="/tmp/pixos_out/loras")
    pl.add_argument("--dry-run", action="store_true")
    a = p.parse_args(argv)
    if a.cmd == "check":
        print(json.dumps(check_rclone_remote(a.remote), indent=2))
    elif a.cmd == "archive":
        print(json.dumps(archive_outputs_to_drive(a.local_dir, a.remote, a.subpath, a.dry_run), indent=2))
    elif a.cmd == "push-loras":
        print(json.dumps(sync_loras_to_vm(a.session, a.local_lora_dir, a.account, a.vm_dir, a.dry_run), indent=2))


if __name__ == "__main__":
    main()
