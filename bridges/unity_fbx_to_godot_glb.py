"""Headless Blender: Unity-FBX -> Godot-ready .glb rig/anim normalizer.

Run inside Blender:
    blender --background --python unity_fbx_to_godot_glb.py -- \\
        <in.fbx> <out.glb> [--scale=1.0] [--apply-transforms=1]

Unity uses left-handed +Z with 0.01 FBX scale; Godot expects right-handed -Z
meters. The script applies axis/scale normalization while preserving
Armature, vertex groups, and NLA animation tracks, then exports a clean
Godot 4 .glb (Y-up, animations on).

Importable outside Blender for unit testing (arg parsing only); the bpy
pipeline runs only under `blender --background`.
"""
import os
import sys


def parse_bridge_args(argv):
    """Parse args after `--`. Returns dict with in_fbx, out_glb, scale, apply."""
    args = list(argv or [])
    if "--" in args:
        args = args[args.index("--") + 1:]
    positional, opts = [], {}
    for a in args:
        if a.startswith("--") and "=" in a:
            k, _, v = a[2:].partition("=")
            opts[k] = v
        elif a.startswith("--"):
            opts[a[2:]] = "1"
        else:
            positional.append(a)
    if len(positional) < 2:
        raise SystemExit("usage: unity_fbx_to_godot_glb.py -- <in.fbx> <out.glb> "
                         "[--scale=1.0] [--apply-transforms=1]")
    try:
        scale = float(opts.get("scale", "1.0"))
    except ValueError:
        raise SystemExit("error: --scale must be numeric.")
    apply = str(opts.get("apply-transforms", "1")).lower() not in ("0", "no", "false")
    return {"in_fbx": positional[0], "out_glb": positional[1],
            "scale": scale, "apply_transforms": apply}


def convert(in_fbx, out_glb, scale=1.0, apply_transforms=True):
    """Run the bpy import/normalize/export pipeline. Requires Blender."""
    try:
        import bpy
    except ImportError:
        raise RuntimeError("bpy only available inside Blender; run with "
                           "`blender --background --python`.")
    if not os.path.isfile(in_fbx):
        raise SystemExit(f"error: input not found: {in_fbx}")
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.fbx(
        filepath=in_fbx,
        automatic_bone_orientation=True,
        global_scale=scale * 100.0,  # undo Unity 0.01 export scale -> meters
        axis_forward="-Z",            # Unity +Z -> Godot -Z
        axis_up="Y",
        use_anim=True,
    )
    if apply_transforms:
        for obj in list(bpy.data.objects):
            if obj.type in ("MESH", "ARMATURE") and obj.parent is None:
                bpy.context.view_layer.objects.active = obj
                obj.select_set(True)
                bpy.ops.object.transform_apply(location=False, rotation=True,
                                               scale=True)
                obj.select_set(False)
    # Keep every action on an NLA track so glTF exports all clips.
    for obj in bpy.data.objects:
        if obj.type == "ARMATURE" and obj.animation_data:
            for track in obj.animation_data.nla_tracks:
                track.mute = False
    os.makedirs(os.path.dirname(os.path.abspath(out_glb)) or ".", exist_ok=True)
    bpy.ops.export_scene.gltf(
        filepath=out_glb,
        export_format="GLB",
        export_yup=True,
        export_animations=True,
        export_nla_strips=True,
        export_skins=True,
        export_morph=True,
    )
    return out_glb


def main(argv=None):
    cfg = parse_bridge_args(list(argv) if argv is not None else sys.argv[1:])
    return convert(cfg["in_fbx"], cfg["out_glb"], cfg["scale"],
                   cfg["apply_transforms"])


if __name__ == "__main__":
    main()
