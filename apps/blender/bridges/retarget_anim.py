#!/usr/bin/env python3
"""retarget_anim.py — import motion clip onto rigged blend, bake, export glb.

Usage: blender --background --python retarget_anim.py -- <rig.blend> <clip.bvh|fbx> <out.glb>
Degrades gracefully when imported outside Blender (unit-test friendly).
"""
import argparse
import os
import sys


def parse_bridge_args(argv):
    p = argparse.ArgumentParser()
    p.add_argument("rig", help="rigged .blend path")
    p.add_argument("clip", help="motion clip .bvh/.fbx path")
    p.add_argument("output", help="output .glb path")
    p.add_argument("--bake-fps", type=int, default=30)
    return p.parse_args(argv)


def main(argv=None):
    raw = list(argv) if argv is not None else sys.argv
    bridge = raw[raw.index("--") + 1:] if "--" in raw else raw[1:]
    args = parse_bridge_args(bridge)
    try:
        import bpy  # noqa
    except ImportError:
        print(f"(no bpy) would retarget {args.clip} onto {args.rig} "
              f"-> {args.output}")
        return {"rig": args.rig, "clip": args.clip, "output": args.output,
                "dry_run": True}
    bpy.ops.wm.open_mainfile(filepath=args.rig)
    ext = os.path.splitext(args.clip)[1].lower()
    if ext == ".bvh":
        bpy.ops.import_anim.bvh(filepath=args.clip)
    else:
        bpy.ops.import_scene.fbx(filepath=args.clip)
    arm = next((o for o in bpy.context.scene.objects
                if o.type == "ARMATURE"), None)
    if arm is not None:
        bpy.context.view_layer.objects.active = arm
        bpy.ops.nla.bake(frame_start=1, frame_end=120,
                         step=1, only_selected=False, visual_keying=True,
                         bake_types={"POSE"})
    bpy.ops.export_scene.gltf(filepath=args.output)
    return {"rig": args.rig, "clip": args.clip, "output": args.output,
            "dry_run": False}


if __name__ == "__main__":
    main()
