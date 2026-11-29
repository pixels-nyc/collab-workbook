#!/usr/bin/env python3
"""Headless Blender bridge: decimate raw AI GLB, bottom-center pivot, export Godot GLB.

Usage: blender --background --python prep_godot_glb.py -- in.glb out.glb --max_tris=4000
"""
import sys
import bpy
from mathutils import Vector

argv = sys.argv[sys.argv.index("--") + 1:]
src_glb, dst_glb = argv[0], argv[1]
max_tris = 4000
for a in argv[2:]:
    if a.startswith("--max_tris="):
        max_tris = int(a.split("=", 1)[1])

bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=src_glb)
meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]

for obj in meshes:
    bpy.context.view_layer.objects.active = obj
    # Decimate if above triangle budget
    tris = sum(len(p.vertices) - 2 for p in obj.data.polygons)
    if tris > max_tris and tris > 0:
        mod = obj.modifiers.new("PixDecimate", "DECIMATE")
        mod.ratio = max(0.05, max_tris / float(tris))
        bpy.ops.object.modifier_apply(modifier=mod.name)
    # Move pivot to bottom-center (0, 0, min_z) for clean Godot placement
    bbox = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
    cx = (min(v.x for v in bbox) + max(v.x for v in bbox)) / 2.0
    cy = (min(v.y for v in bbox) + max(v.y for v in bbox)) / 2.0
    mz = min(v.z for v in bbox)
    obj.location -= Vector((cx, cy, mz))

bpy.ops.export_scene.gltf(filepath=dst_glb, export_format="GLB", export_apply=True)
