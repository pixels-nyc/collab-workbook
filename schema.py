#!/usr/bin/env python3
"""Centralized PixOS asset schema, file-type registry, and app capability matrix.

100% Python stdlib. Single source of truth for data types, sidecar envelopes
(<asset>.pixos.json), lineage DAGs, and cross-application workflow validation.
"""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
import shutil

SCHEMA_VERSION = "pixos.asset/v1"

# ext -> (data_type, mime, default_bucket)
EXT_REGISTRY = {
    # 2D flat & HDR rasters
    ".png":      ("raster_flat",    "image/png",                      "inbox"),
    ".jpg":      ("raster_flat",    "image/jpeg",                     "inbox"),
    ".jpeg":     ("raster_flat",    "image/jpeg",                     "inbox"),
    ".webp":     ("raster_flat",    "image/webp",                     "inbox"),
    ".tga":      ("raster_flat",    "image/x-tga",                    "inbox"),
    ".qoi":      ("raster_flat",    "image/qoi",                      "inbox"),
    ".exr":      ("raster_hdr",     "image/x-exr",                    "approved"),
    ".hdr":      ("raster_hdr",     "image/vnd.radiance",             "approved"),
    ".tif":      ("raster_hdr",     "image/tiff",                     "approved"),
    ".tiff":     ("raster_hdr",     "image/tiff",                     "approved"),
    # Layered 2D documents (PhotoCraft / Photoshop / Krita / GIMP / OpenRaster)
    ".psd":      ("raster_layered", "image/vnd.adobe.photoshop",      "inbox"),
    ".psb":      ("raster_layered", "image/vnd.adobe.photoshop",      "inbox"),
    ".pcraft":   ("raster_layered", "application/x-photocraft",       "inbox"),
    ".ora":      ("raster_layered", "image/openraster",               "inbox"),
    ".kra":      ("raster_layered", "application/x-krita",            "inbox"),
    ".xcf":      ("raster_layered", "image/x-xcf",                    "inbox"),
    ".afphoto":  ("raster_layered", "application/x-affinity-photo",   "inbox"),
    # Vectors
    ".svg":      ("vector",         "image/svg+xml",                  "inbox"),
    ".afdesign": ("vector",         "application/x-affinity-design",  "inbox"),
    # 3D meshes & rigged scenes
    ".glb":      ("mesh_static",    "model/gltf-binary",              "3d"),
    ".gltf":     ("mesh_static",    "model/gltf+json",                "3d"),
    ".obj":      ("mesh_static",    "model/obj",                      "3d"),
    ".stl":      ("mesh_static",    "model/stl",                      "3d"),
    ".blend":    ("mesh_rigged",    "application/x-blender",          "3d"),
    ".fbx":      ("mesh_rigged",    "application/octet-stream",       "3d"),
    ".usd":      ("mesh_rigged",    "model/vnd.usd+zip",              "3d"),
    ".usda":     ("mesh_rigged",    "model/vnd.usda",                 "3d"),
    ".usdc":     ("mesh_rigged",    "model/vnd.usdc",                 "3d"),
    ".bvh":      ("motion_clip",    "text/plain",                     "3d"),
    # Video & Audio
    ".mp4":      ("video_clip",     "video/mp4",                      "video"),
    ".webm":     ("video_clip",     "video/webm",                     "video"),
    ".mov":      ("video_clip",     "video/quicktime",                "video"),
    ".wav":      ("audio_clip",     "audio/wav",                      "audio"),
    ".ogg":      ("audio_clip",     "audio/ogg",                      "audio"),
    ".flac":     ("audio_clip",     "audio/flac",                     "audio"),
    # Project / Engine scenes
    ".artcraft": ("scene_project",  "application/x-artcraft",         "inbox"),
    ".tscn":     ("engine_scene",   "text/x-godot-scene",             "approved"),
    ".tres":     ("engine_scene",   "text/x-godot-resource",          "approved"),
    # Unity project / porting sources
    ".unity":    ("unity_scene",    "application/x-unity-scene",      "inbox"),
    ".prefab":   ("unity_prefab",   "application/x-unity-prefab",     "inbox"),
    ".mat":      ("unity_material", "application/x-unity-material",   "inbox"),
    ".anim":     ("motion_clip",    "application/x-unity-anim",       "3d"),
    ".shader":   ("unity_shader",   "text/x-unity-shader",            "inbox"),
    ".cs":       ("unity_script",   "text/x-csharp",                  "inbox"),
    # Godot scripts / shaders & video intermediates
    ".gd":       ("godot_script",   "text/x-gdscript",                "approved"),
    ".gdshader": ("godot_shader",   "text/x-godot-shader",            "approved"),
    ".avi":      ("video_clip",     "video/x-msvideo",                "video"),
    # Open-source creative suite extensions
    ".scad":     ("cad_script",     "text/x-openscad",                "3d"),
    ".ptex":     ("pbr_graph",      "application/json",               "approved"),
    ".kdenlive": ("video_project",  "application/xml",                "video"),
    ".mlt":      ("video_project",  "application/xml",                "video"),
    ".mid":      ("audio_midi",     "audio/midi",                     "audio"),
    ".dds":      ("raster_flat",    "image/vnd-ms.dds",               "approved"),
}


@dataclass
class AssetSpecs:
    width: int | None = None
    height: int | None = None
    bit_depth: int | None = None
    color_space: str = "sRGB"
    layers: list = field(default_factory=list)
    tris: int | None = None
    rig_skeleton: str | None = None      # e.g. "rigify_biped", "humanoid_mixamo"
    anim_clips: list = field(default_factory=list)
    duration_s: float | None = None
    fps: float | None = None


@dataclass
class AssetLineage:
    parents: list = field(default_factory=list)   # parent SHA256s
    job_id: str = ""
    stage_id: str = ""
    app: str = ""
    operation: str = ""
    model: str = ""
    loras: list = field(default_factory=list)
    seed: int | None = None
    instruction: str = ""
    safety_markers: list = field(default_factory=lambda: ["standard"])
    fictional_only_attested: bool = False


@dataclass
class AppBinding:
    primary_app: str = ""
    control_uri: str = ""       # e.g. unix:///run/user/1000/pixos/photocraft.sock
    editable_source: str = ""   # e.g. layered .psd/.pcraft or .blend master
    mask_path: str = ""         # paired binary mask PNG for inpainting


@dataclass
class AssetEnvelope:
    schema: str = SCHEMA_VERSION
    sha256: str = ""
    path: str = ""
    data_type: str = "unknown"
    mime: str = "application/octet-stream"
    bucket: str = "inbox"
    updated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    specs: AssetSpecs = field(default_factory=AssetSpecs)
    lineage: AssetLineage = field(default_factory=AssetLineage)
    app_binding: AppBinding = field(default_factory=AppBinding)

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class AppCapability:
    name: str
    binaries: tuple = ()
    protocols: tuple = ()           # cli | control_socket | mcp | rest | bpy | watch
    input_types: tuple = ()
    output_types: tuple = ()
    operations: tuple = ()
    waypipe_gui: bool = True
    headless: bool = True


APP_MATRIX: dict = {
    "photocraft": AppCapability(
        name="photocraft",
        binaries=("photocraft-cli", "photocraft"),
        protocols=("cli", "control_socket", "mcp"),
        input_types=("raster_layered", "raster_flat", "raster_hdr", "vector"),
        output_types=("raster_layered", "raster_flat", "raster_hdr"),
        operations=("extract_mask", "composite_layer", "grade", "batch", "interactive_mask"),
        waypipe_gui=True,
        headless=True,
    ),
    "artcraft": AppCapability(
        name="artcraft",
        binaries=("artcraft",),
        protocols=("watch", "cli"),
        input_types=("scene_project", "raster_flat", "mesh_static", "mesh_rigged"),
        output_types=("scene_project", "raster_flat", "mesh_static", "video_clip"),
        operations=("stage_3d", "pose_mannequin", "import_render", "interactive_stage"),
        waypipe_gui=True,
        headless=False,
    ),
    "blender": AppCapability(
        name="blender",
        binaries=("blender",),
        protocols=("bpy", "cli"),
        input_types=("mesh_static", "mesh_rigged", "motion_clip", "raster_flat", "raster_hdr"),
        output_types=("mesh_static", "mesh_rigged", "raster_flat", "raster_hdr"),
        operations=("decimate_glb", "auto_rig", "retarget_anim", "render_control_passes", "interactive_rig"),
        waypipe_gui=True,
        headless=True,
    ),
    "comfy": AppCapability(
        name="comfy",
        binaries=("python3",),
        protocols=("rest",),
        input_types=("raster_flat", "raster_hdr", "mesh_static", "video_clip"),
        output_types=("raster_flat", "mesh_static", "video_clip"),
        operations=("generate", "inpaint", "controlnet", "img2vid", "img23d"),
        waypipe_gui=False,
        headless=True,
    ),
    "ffmpeg": AppCapability(
        name="ffmpeg",
        binaries=("ffmpeg",),
        protocols=("cli",),
        input_types=("video_clip", "audio_clip", "raster_flat"),
        output_types=("video_clip", "audio_clip", "raster_flat"),
        operations=("loudnorm", "transcode", "extract_frames", "loop_trim"),
        waypipe_gui=False,
        headless=True,
    ),
    "godot": AppCapability(
        name="godot",
        binaries=("godot", "godot4"),
        protocols=("cli",),
        input_types=("mesh_static", "mesh_rigged", "raster_flat", "video_clip", "audio_clip",
                     "unity_scene", "unity_prefab", "godot_script", "engine_scene"),
        output_types=("engine_scene", "mesh_static", "mesh_rigged", "raster_flat",
                      "video_clip", "godot_script"),
        operations=("export_engine", "headless_import", "build_export",
                     "render_promo", "interactive_editor"),
        waypipe_gui=True,
        headless=True,
    ),
    "assetripper": AppCapability(
        name="assetripper",
        binaries=("AssetRipper", "assetripper"),
        protocols=("cli", "rest"),
        input_types=("unity_scene", "unity_prefab", "unity_material",
                     "unity_shader", "unity_script"),
        output_types=("mesh_static", "raster_flat", "audio_clip",
                      "unity_material", "unity_shader", "unity_script"),
        operations=("extract", "audit_port"),
        waypipe_gui=False,
        headless=True,
    ),
    "inkscape": AppCapability(
        name="inkscape",
        binaries=("inkscape",),
        protocols=("cli",),
        input_types=("vector", "raster_flat"),
        output_types=("vector", "raster_flat"),
        operations=("export_png", "vectorize", "interactive_edit"),
        waypipe_gui=True,
        headless=True,
    ),
    "krita": AppCapability(
        name="krita",
        binaries=("krita",),
        protocols=("cli",),
        input_types=("raster_layered", "raster_flat", "raster_hdr"),
        output_types=("raster_layered", "raster_flat"),
        operations=("export_flat", "interactive_paint"),
        waypipe_gui=True,
        headless=True,
    ),
    "gimp": AppCapability(
        name="gimp",
        binaries=("gimp", "gimp-console"),
        protocols=("cli",),
        input_types=("raster_layered", "raster_flat"),
        output_types=("raster_flat", "raster_layered"),
        operations=("batch_convert", "interactive_edit"),
        waypipe_gui=True,
        headless=True,
    ),
    "material_maker": AppCapability(
        name="material_maker",
        binaries=("material_maker", "material-maker"),
        protocols=("cli",),
        input_types=("pbr_graph", "raster_flat"),
        output_types=("raster_flat", "engine_scene"),
        operations=("export_pbr", "interactive_mat"),
        waypipe_gui=True,
        headless=True,
    ),
    "openscad": AppCapability(
        name="openscad",
        binaries=("openscad",),
        protocols=("cli",),
        input_types=("cad_script",),
        output_types=("mesh_static",),
        operations=("compile_scad", "interactive_cad"),
        waypipe_gui=True,
        headless=True,
    ),
    "kdenlive": AppCapability(
        name="kdenlive",
        binaries=("melt", "kdenlive"),
        protocols=("cli",),
        input_types=("video_project", "video_clip", "audio_clip"),
        output_types=("video_clip", "video_project"),
        operations=("render_timeline", "interactive_edit"),
        waypipe_gui=True,
        headless=True,
    ),
    "sox": AppCapability(
        name="sox",
        binaries=("sox", "fluidsynth"),
        protocols=("cli",),
        input_types=("audio_clip", "audio_midi"),
        output_types=("audio_clip",),
        operations=("sfx_prep", "render_midi"),
        waypipe_gui=False,
        headless=True,
    ),
}


def sha256_file(path, chunk=65536):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(chunk), b""):
            h.update(b)
    return h.hexdigest()


def classify_file(path):
    ext = os.path.splitext(str(path))[1].lower()
    return EXT_REGISTRY.get(ext, ("unknown", "application/octet-stream", "inbox"))


def envelope_path(asset_path):
    return str(asset_path) + ".pixos.json"


def read_envelope(asset_path):
    ep = envelope_path(asset_path)
    if os.path.isfile(ep):
        with open(ep) as f:
            d = json.load(f)
        return AssetEnvelope(
            schema=d.get("schema", SCHEMA_VERSION),
            sha256=d.get("sha256", ""),
            path=d.get("path", str(asset_path)),
            data_type=d.get("data_type", classify_file(asset_path)[0]),
            mime=d.get("mime", classify_file(asset_path)[1]),
            bucket=d.get("bucket", classify_file(asset_path)[2]),
            updated_at=d.get("updated_at", ""),
            specs=AssetSpecs(**(d.get("specs") or {})),
            lineage=AssetLineage(**(d.get("lineage") or {})),
            app_binding=AppBinding(**(d.get("app_binding") or {})),
        )
    dtype, mime, bucket = classify_file(asset_path)
    digest = sha256_file(asset_path) if os.path.isfile(asset_path) else ""
    return AssetEnvelope(sha256=digest, path=str(asset_path),
                         data_type=dtype, mime=mime, bucket=bucket)


def write_envelope(asset_path, env):
    env.path = str(asset_path)
    if not env.sha256 and os.path.isfile(asset_path):
        env.sha256 = sha256_file(asset_path)
    env.updated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ep = envelope_path(asset_path)
    with open(ep, "w") as f:
        json.dump(env.to_dict(), f, indent=2)
        f.write("\n")
    return ep


def evolve_envelope(parent_path, child_path, *, app="", operation="", job_id="",
                    stage_id="", model="", loras=None, seed=None, instruction="",
                    mask_path="", editable_source="", safety_markers=None,
                    fictional_only=False):
    """Create child's .pixos.json chaining parent's SHA256 & editable master."""
    parent = read_envelope(parent_path) if parent_path else None
    dtype, mime, bucket = classify_file(child_path)
    parents = []
    if parent and parent.sha256:
        parents.append(parent.sha256)
    env = AssetEnvelope(
        sha256=sha256_file(child_path) if os.path.isfile(child_path) else "",
        path=str(child_path),
        data_type=dtype,
        mime=mime,
        bucket=bucket,
        lineage=AssetLineage(
            parents=parents,
            job_id=job_id or (parent.lineage.job_id if parent else ""),
            stage_id=stage_id,
            app=app,
            operation=operation,
            model=model or (parent.lineage.model if parent else ""),
            loras=list(loras if loras is not None else (parent.lineage.loras if parent else [])),
            seed=seed if seed is not None else (parent.lineage.seed if parent else None),
            instruction=instruction or (parent.lineage.instruction if parent else ""),
            safety_markers=list(safety_markers or (parent.lineage.safety_markers if parent else ["standard"])),
            fictional_only_attested=bool(fictional_only or (parent and parent.lineage.fictional_only_attested)),
        ),
        app_binding=AppBinding(
            primary_app=app or (parent.app_binding.primary_app if parent else ""),
            editable_source=editable_source or (parent.app_binding.editable_source if parent else ""),
            mask_path=mask_path or (parent.app_binding.mask_path if parent else ""),
        ),
    )
    write_envelope(child_path, env)
    return env


def _repo_apps_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.abspath(os.path.join(here, "..", "..", ".."))
    return os.path.join(repo, "apps")


def _user_apps_dir():
    return os.path.join(os.path.expanduser("~"), ".config", "pix", "apps")


def load_app_manifests(search_dirs=None):
    """Merge apps/*/manifest.json + ~/.config/pix/apps/*/manifest.json.

    User dir takes precedence. Returns {name: manifest dict} with defaults
    filled: gui_binary, launch_args (["{target}"]), launch_args_empty ([]),
    operations (list or {op: template}), protocols, types, flags.
    """
    if search_dirs is None:
        search_dirs = [_repo_apps_dir(), _user_apps_dir()]
    merged = {}
    for d in search_dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            mp = os.path.join(d, name, "manifest.json")
            if not os.path.isfile(mp):
                continue
            try:
                with open(mp) as f:
                    m = json.load(f)
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict):
                continue
            m = dict(m)
            m.setdefault("name", name)
            bins = m.get("binaries") or []
            m["binaries"] = list(bins)
            m.setdefault("gui_binary", bins[0] if bins else name)
            m.setdefault("launch_args", ["{target}"])
            m.setdefault("launch_args_empty", [])
            m.setdefault("operations", [])
            m.setdefault("protocols", [])
            m.setdefault("input_types", [])
            m.setdefault("output_types", [])
            m.setdefault("waypipe_gui", False)
            m.setdefault("headless", True)
            merged[m["name"]] = m
    return merged


def get_app_matrix(search_dirs=None):
    """Manifest-first matrix: manifests override builtin APP_MATRIX entries."""
    manifests = load_app_manifests(search_dirs)
    matrix = {}
    for name, m in manifests.items():
        ops = m.get("operations", [])
        ops = tuple(ops.keys()) if isinstance(ops, dict) else tuple(ops)
        matrix[name] = AppCapability(
            name=name,
            binaries=tuple(m.get("binaries", ())),
            protocols=tuple(m.get("protocols", ())),
            input_types=tuple(m.get("input_types", ())),
            output_types=tuple(m.get("output_types", ())),
            operations=ops,
            waypipe_gui=bool(m.get("waypipe_gui", False)),
            headless=bool(m.get("headless", True)),
        )
    for name, cap in APP_MATRIX.items():
        matrix.setdefault(name, cap)
    return matrix


def matrix_report():
    """Return live capability + local binary availability matrix."""
    rows = []
    for name, cap in get_app_matrix().items():
        found = next((b for b in cap.binaries if shutil.which(b)), None)
        rows.append({
            "app": name,
            "installed": bool(found),
            "binary": found,
            "protocols": list(cap.protocols),
            "input_types": list(cap.input_types),
            "output_types": list(cap.output_types),
            "operations": list(cap.operations),
            "waypipe_gui": cap.waypipe_gui,
            "headless": cap.headless,
        })
    return rows
