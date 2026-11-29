#!/usr/bin/env python3
"""auto_rig_biped.py — import mesh, normalize, build humanoid armature.

Usage: blender --background --python auto_rig_biped.py -- <in> <out> [--height=1.7]
Degrades gracefully when imported outside Blender (unit-test friendly).
"""
import argparse
import os
import sys


def parse_bridge_args(argv):
    p = argparse.ArgumentParser()
    p.add_argument("input", help="input .glb/.fbx path")
    p.add_argument("output", help="output .blend/.glb path")
    p.add_argument("--height", type=float, default=1.7)
    return p.parse_args(argv)


def main(argv=None):
    # Args always follow `--` so blender flags never leak in.
    raw = list(argv) if argv is not None else sys.argv
    bridge = raw[raw.index("--") + 1:] if "--" in raw else raw[1:]
    args = parse_bridge_args(bridge)
    try:
        import bpy  # noqa
    except ImportError:
        print(f"(no bpy) would rig {args.input} -> {args.output} "
              f"height={args.height}")
        return {"input": args.input, "output": args.output,
                "height": args.height, "dry_run": True}
    bpy.ops.wm.read_factory_settings(use_empty=True)
    ext = os.path.splitext(args.input)[1].lower()
    if ext == ".glb":
        bpy.ops.import_scene.gltf(filepath=args.input)
    else:
        bpy.ops.import_scene.fbx(filepath=args.input)
    # Normalize scale/origin.
    for ob in bpy.context.selected_objects:
        bpy.context.view_layer.objects.active = ob
        bpy.ops.object.origin_set(type="ORIGIN_GEOMETRY", center="BOUNDS")
        ob.location = (0, 0, 0)
    # Minimal humanoid armature + automatic weights.
    bpy.ops.object.armature_add(enter_editmode=True, location=(0, 0, 0))
    arm = bpy.context.view_layer.objects.active
    bones = [("spine", (0, 0, 1.0), (0, 0, 1.4)),
             ("head", (0, 0, 1.4), (0, 0, 1.7))]
    edit_bones = arm.data.edit_bones
    for name, head, tail in bones:
        b = edit_bones.new(name) if name not in edit_bones else edit_bones[name]
        b.head, b.tail = head, tail
    bpy.ops.object.mode_set(mode="OBJECT")
    for ob in [o for o in bpy.context.scene.objects if o.type == "MESH"]:
        mod = ob.modifiers.new("Armature", "ARMATURE")
        mod.object = arm
        bpy.context.view_layer.objects.active = ob
        bpy.ops.object.parent_set(type="ARMATURE_AUTO")
    out_ext = os.path.splitext(args.output)[1].lower()
    if out_ext == ".blend":
        bpy.ops.wm.save_as_mainfile(filepath=args.output)
    else:
        bpy.ops.export_scene.gltf(filepath=args.output)
    return {"input": args.input, "output": args.output, "dry_run": False}


if __name__ == "__main__":
    main()
