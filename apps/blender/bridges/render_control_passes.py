#!/usr/bin/env python3
"""render_control_passes.py — depth/normal/clay PNGs for ControlNet.

Usage: blender --background --python render_control_passes.py -- <scene.blend> <out_dir> [--size=512]
Degrades gracefully when imported outside Blender (unit-test friendly).
"""
import argparse
import os
import sys

PASSES = ("depth", "normal", "clay")


def parse_bridge_args(argv):
    p = argparse.ArgumentParser()
    p.add_argument("scene", help="scene .blend path")
    p.add_argument("out_dir", help="output directory for PNG passes")
    p.add_argument("--size", type=int, default=512)
    return p.parse_args(argv)


def render_pass(pass_name, out_dir, size):
    import bpy
    scene = bpy.context.scene
    scene.render.resolution_x = scene.render.resolution_y = size
    scene.render.filepath = os.path.join(out_dir, f"{pass_name}.png")
    if pass_name == "clay":
        for mat in bpy.data.materials:
            mat.node_tree.nodes.clear() if mat.use_nodes else None
    elif pass_name == "depth":
        scene.view_layers[0].use_pass_z = True
    elif pass_name == "normal":
        scene.view_layers[0].use_pass_normal = True
    bpy.ops.render.render(write_still=True)


def main(argv=None):
    raw = list(argv) if argv is not None else sys.argv
    bridge = raw[raw.index("--") + 1:] if "--" in raw else raw[1:]
    args = parse_bridge_args(bridge)
    try:
        import bpy  # noqa
    except ImportError:
        print(f"(no bpy) would render {list(PASSES)} from {args.scene} "
              f"-> {args.out_dir}")
        return {"scene": args.scene, "out_dir": args.out_dir,
                "passes": list(PASSES), "dry_run": True}
    bpy.ops.wm.open_mainfile(filepath=args.scene)
    os.makedirs(args.out_dir, exist_ok=True)
    for pass_name in PASSES:
        render_pass(pass_name, args.out_dir, args.size)
    return {"scene": args.scene, "out_dir": args.out_dir,
            "passes": list(PASSES), "dry_run": False}


if __name__ == "__main__":
    main()
