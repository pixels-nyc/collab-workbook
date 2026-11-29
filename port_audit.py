#!/usr/bin/env python3
"""Unity -> Godot port & plugin auditor (stdlib only).

Scans an extracted Unity directory (AssetRipper output or a Unity project)
and emits a structured port_audit.json classifying every file into
auto_portable / shader_remap / plugin_shim_needed, plus a readiness summary
and recommended flow.json stages. Also generates a minimal Godot 4 promo
turntable scene for Movie Maker capture.
"""
import argparse
import json
import os
import re

AUTO_PORTABLE_EXTS = frozenset({
    ".fbx", ".glb", ".obj", ".png", ".tga", ".exr",
    ".wav", ".ogg", ".anim",
})

SHADER_REMAP_EXTS = frozenset({".mat", ".shader", ".shadergraph"})

PLUGIN_SCRIPT_EXTS = frozenset({".dll", ".asmdef", ".cs"})

# Third-party Unity namespaces -> Godot 4 equivalents.
PLUGIN_MAP = {
    "Odin": "Godot inspector @export / EditorInspectorPlugin",
    "Cinemachine": "PhantomCamera addon or Camera3D + AnimationPlayer",
    "DOTween": "Tween (create_tween)",
    "TextMeshPro": "RichTextLabel / Label3D",
    "Mirror": "Godot multiplayer (MultiplayerSynchronizer)",
    "Photon": "Godot multiplayer or Nakama addon",
    "FMOD": "AudioStreamPlayer + .ogg/.wav",
    "Wwise": "AudioStreamPlayer + .ogg/.wav",
}

CLASS_RE = re.compile(r"\bclass\s+(\w+)\s*:\s*(MonoBehaviour|ScriptableObject)\b")
USING_RE = re.compile(r"^\s*using\s+([\w.]+)\s*;", re.MULTILINE)


def _classify(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in AUTO_PORTABLE_EXTS:
        return "auto_portable"
    if ext in SHADER_REMAP_EXTS:
        return "shader_remap"
    if ext in PLUGIN_SCRIPT_EXTS:
        return "plugin_shim_needed"
    return "other"


def _parse_cs(path):
    """Extract MonoBehaviour/ScriptableObject classes + used namespaces."""
    try:
        with open(path, errors="ignore") as f:
            src = f.read()
    except OSError:
        return [], []
    classes = [f"{name} : {base}" for name, base in CLASS_RE.findall(src)]
    usings = USING_RE.findall(src)
    return classes, usings


def audit_unity_export(root_dir, out_json=None):
    """Scan root_dir recursively; return (and optionally write) the audit dict."""
    auto, remap, shims = [], [], []
    plugin_hits = {}
    total = 0
    for dirpath, _dirnames, filenames in os.walk(root_dir):
        for fn in filenames:
            total += 1
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root_dir)
            bucket = _classify(full)
            if bucket == "auto_portable":
                auto.append(rel)
            elif bucket == "shader_remap":
                entry = {"path": rel}
                if full.lower().endswith(".mat"):
                    entry["note"] = ("URP/HDRP/Standard material: remap albedo, "
                                     "metallic, smoothness->roughness to "
                                     "StandardMaterial3D / .gdshader stub")
                else:
                    entry["note"] = "custom shader: hand-port to .gdshader"
                remap.append(entry)
            elif bucket == "plugin_shim_needed":
                entry = {"path": rel, "classes": [], "plugins": []}
                if full.lower().endswith(".cs"):
                    classes, usings = _parse_cs(full)
                    entry["classes"] = classes
                    for u in usings:
                        top = u.split(".")[0]
                        if top in PLUGIN_MAP and top not in entry["plugins"]:
                            entry["plugins"].append(top)
                            plugin_hits[top] = PLUGIN_MAP[top]
                elif full.lower().endswith(".dll"):
                    entry["note"] = "native/managed plugin: needs GDExtension or GDScript shim"
                shims.append(entry)
    portable = len(auto)
    readiness = round(100.0 * portable / total, 1) if total else 100.0
    report = {
        "root": os.path.abspath(root_dir),
        "auto_portable": sorted(auto),
        "shader_remap": sorted(remap, key=lambda e: e["path"]),
        "plugin_shim_needed": sorted(shims, key=lambda e: e["path"]),
        "plugin_equivalents": plugin_hits,
        "summary": {
            "total_files": total,
            "auto_portable": len(auto),
            "shader_remap": len(remap),
            "plugin_shim_needed": len(shims),
            "readiness_pct": readiness,
            "recommended_stages": [
                "assetripper:audit_port",
                "blender:unity_fbx_to_godot_glb",
                "godot:headless_import",
                "godot:render_promo",
                "media:stage",
            ],
        },
    }
    if out_json:
        with open(out_json, "w") as f:
            json.dump(report, f, indent=2)
            f.write("\n")
    return report


PROMO_TSCN = """[gd_scene load_steps=3 format=3 uid="uid://pixospromostage"]

[ext_resource type="Script" path="res://orbit_cam.gd" id="1"]
[ext_resource type="PackedScene" path="res://{model}"]

[node name="PromoStage" type="Node3D"]

[node name="WorldEnvironment" type="WorldEnvironment" parent="."]
environment = SubResource("Environment_default")

[node name="Sun" type="DirectionalLight3D" parent="."]
rotation = Vector3(-0.7, 0.6, 0)

[node name="Model" parent="." instance=ExtResource("2")]
position = Vector3(0, 0, 0)

[node name="OrbitCam" type="Camera3D" parent="."]
script = ExtResource("1")
position = Vector3(0, 1.4, 3.2)

[node name="Anim" type="AnimationPlayer" parent="."]
"""

ORBIT_CAM_GD = """extends Camera3D
## Turntable camera + auto-play first AnimationPlayer clip (Movie Maker ready).

@export var radius := 3.2
@export var height := 1.4
@export var angular_speed := TAU / {duration:.1f}

var _angle := 0.0

func _ready() -> void:
\t_play_first_clip(get_tree().current_scene)

func _process(delta: float) -> void:
\t_angle += angular_speed * delta
\tposition = Vector3(cos(_angle) * radius, height, sin(_angle) * radius)
\tlook_at(Vector3.ZERO, Vector3.UP)

func _play_first_clip(node: Node) -> void:
\tif node is AnimationPlayer and node.get_animation_list().size() > 0:
\t\tnode.play(node.get_animation_list()[0])
\t\treturn
\tfor child in node.get_children():
\t\t_play_first_clip(child)
"""


def generate_godot_promo_scene(glb_path, out_dir, duration_s=6.0, fps=60):
    """Write promo_stage.tscn + orbit_cam.gd next to an imported model."""
    del fps  # fps applies at capture time (--fixed-fps), not in the scene.
    os.makedirs(out_dir, exist_ok=True)
    model = os.path.basename(glb_path)
    tscn = os.path.join(out_dir, "promo_stage.tscn")
    with open(tscn, "w") as f:
        f.write(PROMO_TSCN.format(model=model))
    gd = os.path.join(out_dir, "orbit_cam.gd")
    with open(gd, "w") as f:
        f.write(ORBIT_CAM_GD.format(duration=duration_s))
    return {"tscn": tscn, "script": gd, "model": model,
            "duration_s": duration_s}


def main(argv=None):
    p = argparse.ArgumentParser(prog="port_audit",
                                description="Unity -> Godot port auditor + promo scene generator.")
    sub = p.add_subparsers(dest="cmd", required=True)
    au = sub.add_parser("audit", help="Audit a Unity export/project directory.")
    au.add_argument("root_dir")
    au.add_argument("--out", default=None)
    pr = sub.add_parser("promo", help="Generate promo_stage.tscn + orbit_cam.gd.")
    pr.add_argument("glb_path")
    pr.add_argument("--out-dir", required=True)
    pr.add_argument("--duration", type=float, default=6.0)
    pr.add_argument("--fps", type=int, default=60)
    a = p.parse_args(argv)
    if a.cmd == "audit":
        rep = audit_unity_export(a.root_dir, a.out)
        print(json.dumps(rep["summary"], indent=2))
    elif a.cmd == "promo":
        res = generate_godot_promo_scene(a.glb_path, a.out_dir,
                                         a.duration, a.fps)
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
