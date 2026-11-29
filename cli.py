#!/usr/bin/env python3
"""cli.py — Unified agent & human CLI facade (`python3 -m compute.cli`).

Routes to queue/model/catalog/eval/scaffold/flow/create/tui subsystems
with global --json/--quiet/--dry-run flags and deterministic exit codes:
0 ok, 2 bad input, 3 policy blocked, 4 resource/VRAM limit,
5 gate paused, 6 unreachable/missing module.

All subsystem imports are lazy per-subcommand with a clean exit-6
fallback when a sibling module isn't merged yet. Stdlib only.
"""
import argparse
import json
import os
import shutil
import sys

EXIT_OK, EXIT_INPUT, EXIT_POLICY = 0, 2, 3
EXIT_RESOURCE, EXIT_GATE, EXIT_MISSING = 4, 5, 6


def _fail_missing(name):
    print(f"pixos-studio: '{name}' module not merged yet", file=sys.stderr)
    raise SystemExit(EXIT_MISSING)


def _import_dotted(*names):
    for dotted in names:
        try:
            mod = __import__(dotted, fromlist=["main"])
            return mod
        except ImportError:
            continue
    return None


def _forward(mod_names, argv, args=None):
    mod = _import_dotted(*mod_names)
    if mod is None or not hasattr(mod, "main"):
        _fail_missing(mod_names[0].split(".")[-1])
    if args is not None and getattr(args, "json", False) \
            and "--json" not in argv:
        argv = argv + ["--json"]
    return mod.main(argv)


def cmd_queue(args, extra):
    if extra[:1] == ["add"] and "-" in extra:
        idx = extra.index("-")
        paths = [ln.strip() for ln in sys.stdin if ln.strip()]
        if not paths:
            print("pixos-studio: no paths on stdin", file=sys.stderr)
            raise SystemExit(EXIT_INPUT)
        code = 0
        for p in paths:
            rc = _forward(("compute.queue_ctl", "queue_ctl"),
                          ["queue", "add", p] + extra[1:idx] + extra[idx + 1:], args)
            code = code or (rc or 0)
        return code
    return _forward(("compute.queue_ctl", "queue_ctl"), ["queue"] + extra, args)


def cmd_service(args, extra):
    return _forward(("compute.queue_ctl", "queue_ctl"), ["service"] + extra, args)


def cmd_model(args, extra):
    return _forward(("compute.model_mgr", "model_mgr"), extra, args)


def cmd_catalog(args, extra):
    if extra[:1] == ["ingest"] and "-" in extra:
        idx = extra.index("-")
        urls = [ln.strip() for ln in sys.stdin if ln.strip()]
        if not urls:
            print("pixos-studio: no URLs on stdin", file=sys.stderr)
            raise SystemExit(EXIT_INPUT)
        code = 0
        for u in urls:
            rc = _forward(("compute.catalog_db", "catalog_db"),
                          ["ingest", u] + extra[1:idx] + extra[idx + 1:], args)
            code = code or (rc or 0)
        return code
    return _forward(("compute.catalog_db", "catalog_db"), extra, args)


def cmd_eval(args, extra):
    return _forward(("compute.eval_tracker", "eval_tracker"), extra, args)


def cmd_score(args, extra):
    """score <model_id> [--tag T ...] [--rating 1..5] [--pipeline P]
    [--artifact A] [--notes N] — alias to eval record with criteria tags."""
    p = argparse.ArgumentParser(prog="pixos-studio score")
    p.add_argument("model_id")
    p.add_argument("--tag", action="append", default=[],
                   help="repeatable criterion tag, e.g. [realistic]")
    p.add_argument("--rating", type=int, default=None)
    p.add_argument("--pipeline", default="quick-score")
    p.add_argument("--artifact", default="")
    p.add_argument("--notes", default="")
    t = p.parse_args(extra)
    if t.rating is not None and not 1 <= t.rating <= 5:
        print("pixos-studio: --rating must be 1..5", file=sys.stderr)
        return EXIT_INPUT
    fwd = ["record", t.model_id, "--pipeline", t.pipeline,
           "--notes", t.notes]
    if t.artifact:
        fwd += ["--artifact", t.artifact]
    if t.rating is not None:
        fwd += ["--rating", str(t.rating)]
    for tag in t.tag:
        fwd += ["--tag", tag]
    return _forward(("compute.eval_tracker", "eval_tracker"), fwd, args)


def cmd_timing(args, extra):
    """timing <model_id> [--gpu L4] [--runtime comfyui] [--batch-size N]
    [--json] — exit 6 when runtime_timing isn't merged yet."""
    p = argparse.ArgumentParser(prog="pixos-studio timing")
    p.add_argument("model_id")
    p.add_argument("--gpu", default="L4")
    p.add_argument("--runtime", default="comfyui")
    p.add_argument("--batch-size", type=int, default=1)
    p.add_argument("--json", action="store_true")
    t = p.parse_args(extra)
    mod = _import_dotted("compute.runtime_timing", "runtime_timing")
    if mod is None or not hasattr(mod, "estimate_timing"):
        _fail_missing("runtime_timing")
    try:
        est = mod.estimate_timing([{"model": t.model_id}],
                                  gpu=t.gpu, runtime=t.runtime,
                                  batch_size=t.batch_size)
    except TypeError:
        est = mod.estimate_timing([{"model": t.model_id}], gpu=t.gpu)
    if t.json or args.json:
        print(json.dumps(est, indent=2))
    else:
        print(json.dumps(est, indent=2) if isinstance(est, dict) else est)
    return EXIT_OK


def cmd_eval_pack(args, extra):
    return _forward(("compute.eval_runner", "eval_runner"), extra, args)


def cmd_drive_sync(args, extra):
    return _forward(("compute.rclone_bridge", "rclone_bridge"), extra, args)


def cmd_scaffold(args, extra):
    return _forward(("colab.scaffold", "scaffold"), extra, args)


def cmd_flow(args, extra):
    return _forward(("colab.flow", "flow"), extra, args)


def cmd_create(args, extra):
    mod = _import_dotted("colab.colab")
    if mod is None or not hasattr(mod, "main"):
        _fail_missing("colab")
    return mod.main(["create"] + extra)


def cmd_tui(args, extra):
    mod = _import_dotted("colab.colab_tui")
    if mod is None or not hasattr(mod, "run_tui"):
        _fail_missing("colab_tui")
    p = argparse.ArgumentParser(prog="pixos-studio tui")
    p.add_argument("--pane", default="runtimes")
    p.add_argument("--prefill", default=None)
    p.add_argument("--watch-job", default=None)
    p.add_argument("--snapshot", action="store_true")
    p.add_argument("-a", "--account", default=None)
    t = p.parse_args(extra)
    mod.run_tui(None, initial_account=t.account,
                initial_pane=t.pane, prefill=t.prefill,
                watch_job=t.watch_job, snapshot=t.snapshot)
    return EXIT_OK


def cmd_tui_ctl(args, extra):
    mod = _import_dotted("colab.colab_tui")
    if mod is None or not hasattr(mod, "tui_ctl_send"):
        _fail_missing("colab_tui")
    p = argparse.ArgumentParser(prog="pixos-studio tui-ctl")
    p.add_argument("tcmd")
    p.add_argument("value", nargs="?", default=None)
    p.add_argument("--kind", default="dim")
    t = p.parse_args(extra)
    cmd = t.tcmd.replace("-", "_")
    payload = {"cmd": cmd}
    if cmd == "focus" and t.value:
        payload["pane"] = t.value
    elif cmd == "feedback":
        payload.update({"msg": t.value or "", "kind": t.kind})
    elif cmd == "inject":
        payload["text"] = t.value or ""
    elif cmd == "switch_account":
        payload["account"] = t.value
    result = mod.tui_ctl_send(payload)
    print(json.dumps(result, indent=2))
    return EXIT_OK


def _repo_root():
    here = os.path.abspath(__file__)
    for _ in range(6):
        here = os.path.dirname(here)
        if os.path.isdir(os.path.join(here, "config", "schemas")):
            return here
    return os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))


def cmd_install_desktop(root):
    """Symlink .desktop entries; return (linked[], snippet)."""
    apps = os.path.expanduser("~/.local/share/applications")
    os.makedirs(apps, exist_ok=True)
    linked = []
    for fn in ("pixos-asset-pipeline.desktop", "pixos-manga-studio.desktop"):
        src = os.path.join(root, "desktop", "studio", fn)
        if os.path.isfile(src):
            dst = os.path.join(apps, fn)
            try:
                if os.path.islink(dst) or os.path.isfile(dst):
                    os.remove(dst)
                os.symlink(src, dst)
                linked.append(dst)
            except OSError:
                pass
    snippet = (
        "# pixelbar custom capsule: Colab AI Runtime\n"
        "[capsule:colab-ai-runtime]\n"
        "exec = python3 -m compute.capsule_state --json\n"
        "click = python3 gtk/views/studio_capsule_popover.py\n"
        "tab-scorer = pixos-asset-pipeline-hub --tab scorer\n")
    return linked, snippet


def cmd_doctor(args, extra):
    p = argparse.ArgumentParser(prog="pixos-studio doctor")
    p.add_argument("--json", action="store_true")
    p.add_argument("--install-desktop", action="store_true",
                   help="symlink .desktop entries + print pixelbar snippet")
    t = p.parse_args(extra)
    root = _repo_root()
    if t.install_desktop:
        linked, snippet = cmd_install_desktop(root)
        if t.json or args.json:
            print(json.dumps({"linked": linked, "pixelbar": snippet},
                             indent=2))
        else:
            for dst in linked:
                print(f"linked {dst}")
            print(snippet, end="")
        return EXIT_OK
    modules = {}
    for m in ("queue_ctl", "model_mgr", "catalog_db", "eval_tracker",
              "notebook_kit", "capsule_state",
              "scaffold", "schema", "colab_tui"):
        dotted = (f"compute.{m}" if m in ("queue_ctl", "model_mgr",
                                         "catalog_db", "eval_tracker",
                                         "notebook_kit", "capsule_state")
                  else f"colab.{m}")
        try:
            __import__(dotted, fromlist=["main"])
            modules[m] = True
        except ImportError:
            modules[m] = False
    # Optional site + view layers (not modules, reported separately).
    extras = {}
    for label, dotted in (("box.sites", "box.sites.civitai"),
                          ("gtk.views", "gtk.views.task_view")):
        try:
            __import__(dotted)
            extras[label] = True
        except ImportError:
            extras[label] = False
    sch_dir = os.path.join(root, "config", "schemas")
    schemas, schemas_valid = [], True
    if os.path.isdir(sch_dir):
        for fn in sorted(os.listdir(sch_dir)):
            if fn.endswith(".json"):
                schemas.append(fn)
                try:
                    json.load(open(os.path.join(sch_dir, fn)))
                except Exception:
                    schemas_valid = False
    apps, apps_bins = [], {}
    apps_dir = os.path.join(root, "apps")
    if os.path.isdir(apps_dir):
        for app in sorted(os.listdir(apps_dir)):
            mp = os.path.join(apps_dir, app, "manifest.json")
            if os.path.isfile(mp):
                apps.append(app)
                try:
                    man = json.load(open(mp))
                    bins = man.get("binaries", [])
                    apps_bins[app] = {b: bool(shutil.which(b))
                                      for b in bins}
                except Exception:
                    apps_bins[app] = {}
    try:
        mod = _import_dotted("colab.colab_tui")
        sock = mod.tui_socket_path() if mod else None
        tui_up = bool(sock) and os.path.exists(sock)
    except Exception:
        sock, tui_up = None, False
    db_path = os.path.join(root, "catalog.db")
    db_info = None
    if os.path.isfile(db_path):
        try:
            import sqlite3
            con = sqlite3.connect(db_path)
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")]
            db_info = {"path": db_path,
                       "size_bytes": os.path.getsize(db_path),
                       "tables": tables}
            con.close()
        except Exception:
            db_info = {"path": db_path, "error": "unreadable"}
    wp = os.path.expanduser("~/pixos/runtime/waypipe/waypipe-launch.sh")
    waypipe = {"path": wp, "executable": os.path.isfile(wp)
               and os.access(wp, os.X_OK)}
    views, views_dir = [], os.path.join(root, "gtk", "views")
    if os.path.isdir(views_dir):
        views = sorted(fn for fn in os.listdir(views_dir)
                       if fn.endswith(".py") and fn != "__init__.py")
    try:
        rclone_mod = _import_dotted("compute.rclone_bridge",
                                    "rclone_bridge")
        rclone = (rclone_mod.check_rclone_remote() if rclone_mod else
                  {"installed": False, "configured": False, "remotes": []})
    except Exception:
        rclone = {"installed": False, "configured": False, "remotes": []}
    report = {"modules": modules, "extras": extras, "schemas": schemas,
              "schemas_valid": schemas_valid, "apps": apps,
              "app_binaries": apps_bins, "gtk_views": views,
              "tui_socket": sock,
              "tui_running": tui_up, "catalog_db": db_info,
              "waypipe": waypipe, "rclone": rclone}
    if t.json or args.json:
        print(json.dumps(report, indent=2))
    else:
        ok_mods = sum(1 for v in modules.values() if v)
        print(f"modules: {ok_mods}/{len(modules)} present")
        print(f"schemas: {len(schemas)} "
              f"({'valid' if schemas_valid else 'INVALID'})")
        print(f"apps: {', '.join(apps) or 'none'}")
        print(f"tui: {'running' if tui_up else 'not running'}"
              + (f" ({sock})" if sock else ""))
        print(f"catalog.db: {'present' if db_info else 'absent'}")
        print(f"waypipe: {'executable' if waypipe['executable'] else 'missing'}")
    return EXIT_OK


_COMPLETIONS = {
    "queue": ["add", "ls", "plan", "flush", "cancel"],
    "service": ["pin", "unpin", "ls", "fast-lane", "reap"],
    "model": ["ls", "pack", "prune", "sync"],
    "catalog": ["sync", "ingest", "search", "pairs", "loras", "stats"],
    "eval": ["import", "candidates", "record", "active", "scorecard"],
    "scaffold": ["matrix", "inspect", "validate", "init"],
    "flow": ["enqueue", "run", "approve", "status", "verify"],
    "create": [],
    "tui": [],
    "tui-ctl": ["focus", "feedback", "inject", "switch-account", "refresh",
                "snapshot", "reap-expired"],
    "notebook": ["scaffold"],
    "capsule": ["--json", "--write", "--watch", "--popover"],
    "graph": ["--export"],
    "score": [],
    "timing": [],
    "eval-pack": ["pack", "ingest-report"],
    "drive-sync": ["check", "archive", "push-loras"],
    "doctor": [],
    "completions": [],
}


def cmd_completions(args, extra):
    p = argparse.ArgumentParser(prog="pixos-studio completions")
    p.add_argument("shell", choices=["bash", "zsh", "fish"])
    t = p.parse_args(extra)
    subs = sorted(_COMPLETIONS)
    second = " ".join(f"{k}:{' '.join(v)}" for k, v in
                      sorted(_COMPLETIONS.items()) if v)
    if t.shell == "bash":
        print(f"""# pixos-studio bash completion
_pixos_studio() {{
    local cur="${{COMP_WORDS[COMP_CWORD]}}"
    local subs="{' '.join(subs)}"
    if [[ $COMP_CWORD -eq 1 ]]; then COMPREPLY=($(compgen -W "$subs" -- "$cur")); fi
}}
complete -F _pixos_studio pixos-studio # {second}""")
    elif t.shell == "zsh":
        print(f"""#compdef pixos-studio
_pixos_studio() {{ compadd {' '.join(subs)} }}
compdef _pixos_studio pixos-studio # {second}""")
    else:
        print(f"""# pixos-studio fish completion
for s in {' '.join(subs)}; complete -c pixos-studio -n '__fish_use_subcommand' -f -a $s; end
# {second}""")
    return EXIT_OK


def cmd_notebook(args, extra):
    return _forward(("compute.notebook_kit", "notebook_kit"), extra, args)


def cmd_capsule(args, extra):
    if "--popover" in extra:
        extra = [e for e in extra if e != "--popover"]
        mod = _import_dotted("gtk.views.studio_capsule_popover",
                             "studio_capsule_popover")
        if mod is None:
            _fail_missing("studio_capsule_popover")
        if hasattr(mod, "main"):
            return mod.main(extra)
        return EXIT_OK
    return _forward(("compute.capsule_state", "capsule_state"), extra, args)


def cmd_graph(args, extra):
    if "--export" in extra:
        mod = _import_dotted("compute.catalog_db", "catalog_db")
        if mod is None or not hasattr(mod, "export_graph_json"):
            _fail_missing("catalog_db")
        import sqlite3 as _sq
        con = _sq.connect(os.environ.get("PIXOS_CATALOG_DB", ":memory:"))
        print(json.dumps(mod.export_graph_json(con), indent=2))
        return EXIT_OK
    mod = _import_dotted("gtk.views.hf_model_graph_view",
                         "hf_model_graph_view")
    if mod is None:
        _fail_missing("hf_model_graph_view")
    if hasattr(mod, "main"):
        return mod.main([e for e in extra if e != "--export"])
    return EXIT_OK


ROUTER = {"queue": cmd_queue, "service": cmd_service, "model": cmd_model,
          "catalog": cmd_catalog, "eval": cmd_eval,
          "scaffold": cmd_scaffold, "flow": cmd_flow, "create": cmd_create,
          "tui": cmd_tui, "tui-ctl": cmd_tui_ctl, "doctor": cmd_doctor,
          "completions": cmd_completions, "notebook": cmd_notebook,
          "capsule": cmd_capsule, "graph": cmd_graph, "score": cmd_score,
          "timing": cmd_timing, "eval-pack": cmd_eval_pack,
          "drive-sync": cmd_drive_sync}


def main(argv=None):
    p = argparse.ArgumentParser(prog="pixos-studio",
                                description="unified compute/colab controller")
    p.add_argument("--json", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("sub", nargs="?", choices=sorted(ROUTER),
                   help="subcommand")
    args, extra = p.parse_known_args(argv)
    if not args.sub:
        p.print_help()
        return EXIT_INPUT
    if args.dry_run:
        extra = extra + ["--dry-run"]
    try:
        return ROUTER[args.sub](args, extra) or EXIT_OK
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else EXIT_INPUT


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
