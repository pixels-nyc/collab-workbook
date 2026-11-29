#!/usr/bin/env python3
"""Live Hugging Face model-type graph scraper & PixOS runtime/app router (stdlib only)."""
import argparse
import concurrent.futures
from datetime import datetime, timezone
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request

UA = "pixos-colab/1.0"
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
DEFAULT_GRAPH_PATH = os.path.join(REPO_ROOT, "config", "schemas", "hf_model_graph.json")

# pipeline_tag -> (modality, inputs, outputs, pixos_apps, colab_gpu, runtime, exec_mode)
TAXONOMY = {
    "text-to-image": ("vision_2d", ["text_prompt"], ["raster_flat"], ["comfyui", "photocraft", "artcraft"], "L4", "comfyui", "both"),
    "image-to-image": ("vision_2d", ["raster_flat", "raster_layered"], ["raster_flat"], ["photocraft", "comfyui", "artcraft"], "L4", "comfyui", "on-demand"),
    "image-text-to-image": ("vision_2d", ["raster_flat", "text_prompt"], ["raster_flat"], ["photocraft", "comfyui"], "L4", "comfyui", "on-demand"),
    "mask-generation": ("vision_2d", ["raster_flat"], ["mask_pair", "raster_layered"], ["photocraft", "comfyui"], "T4", "sam3/comfyui", "on-demand"),
    "image-segmentation": ("vision_2d", ["raster_flat"], ["mask_pair", "raster_layered"], ["photocraft", "comfyui"], "T4", "transformers", "on-demand"),
    "depth-estimation": ("vision_2d", ["raster_flat"], ["raster_hdr", "depth_map"], ["blender", "artcraft", "comfyui"], "T4", "comfyui", "on-demand"),
    "keypoint-detection": ("vision_2d", ["raster_flat"], ["keypoints", "mesh_rigged"], ["blender", "artcraft", "comfyui"], "T4", "comfyui", "on-demand"),
    "image-to-3d": ("spatial_3d", ["raster_flat"], ["mesh_static"], ["comfyui", "blender", "godot"], "L4", "comfyui", "batch"),
    "text-to-3d": ("spatial_3d", ["text_prompt"], ["mesh_static"], ["comfyui", "blender", "godot"], "L4", "comfyui", "batch"),
    "text-to-video": ("video", ["text_prompt"], ["video_clip"], ["comfyui", "artcraft", "ffmpeg"], "A100", "comfyui", "batch"),
    "image-to-video": ("video", ["raster_flat"], ["video_clip"], ["comfyui", "artcraft", "ffmpeg"], "A100", "comfyui", "batch"),
    "image-text-to-video": ("video", ["raster_flat", "text_prompt"], ["video_clip"], ["comfyui", "artcraft", "ffmpeg"], "A100", "comfyui", "batch"),
    "video-to-video": ("video", ["video_clip"], ["video_clip"], ["comfyui", "ffmpeg"], "A100", "comfyui", "batch"),
    "text-to-speech": ("audio", ["text_prompt"], ["audio_clip"], ["ffmpeg", "godot"], "T4", "tts", "both"),
    "automatic-speech-recognition": ("audio", ["audio_clip"], ["text_prompt"], ["ffmpeg", "opencode"], "T4", "whisper", "on-demand"),
    "any-to-any": ("multimodal", ["text_prompt", "raster_flat", "audio_clip"], ["text_prompt", "raster_flat", "audio_clip"], ["opencode", "comfyui", "artcraft"], "A100", "vllm", "on-demand"),
    "image-text-to-text": ("multimodal", ["raster_flat", "text_prompt"], ["text_prompt"], ["opencode", "photocraft", "media_triage"], "L4", "vllm", "on-demand"),
    "video-text-to-text": ("multimodal", ["video_clip", "text_prompt"], ["text_prompt"], ["opencode", "media_triage"], "L4", "vllm", "on-demand"),
    "text-generation": ("text_llm", ["text_prompt"], ["text_prompt"], ["opencode", "pi", "godot"], "A100", "vllm", "on-demand"),
}


def _fetch_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def scrape_hf_graph(out_path=DEFAULT_GRAPH_PATH, limit_per_task=5):
    """Scrape all official HF pipeline_tags + top downloaded models into a typed graph."""
    tasks = _fetch_json("https://huggingface.co/api/tasks")

    def _one(tag):
        url = f"https://huggingface.co/api/models?pipeline_tag={urllib.parse.quote(tag)}&sort=downloads&direction=-1&limit={limit_per_task}"
        try:
            items = _fetch_json(url)
            return tag, [{
                "id": m.get("id"),
                "downloads": m.get("downloads", 0),
                "likes": m.get("likes", 0),
                "library": m.get("library_name") or "",
                "license": next((t.split(":", 1)[1] for t in (m.get("tags") or []) if t.startswith("license:")), "check"),
                "gated": bool(m.get("gated")),
            } for m in items]
        except Exception:
            return tag, []

    models_by_tag = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
        for tag, items in ex.map(_one, sorted(tasks)):
            models_by_tag[tag] = items

    nodes, edges, seen = [], [], set()

    def add_node(nid, ntype, label, **meta):
        if nid not in seen:
            seen.add(nid)
            nodes.append({"id": nid, "type": ntype, "label": label, **meta})

    for tag in sorted(tasks):
        mod, ins, outs, apps, gpu, rt, mode = TAXONOMY.get(
            tag, ("other", ["unknown"], ["unknown"], ["media_triage"], "T4", "transformers", "batch")
        )
        add_node(f"mod:{mod}", "modality", mod)
        add_node(f"gpu:{gpu}", "colab_gpu", gpu)
        add_node(f"mode:{mode}", "exec_mode", mode)
        add_node(f"task:{tag}", "hf_task", tasks[tag].get("label") or tag,
                 pipeline_tag=tag, modality=mod, input_types=ins, output_types=outs,
                 colab_gpu=gpu, runtime=rt, exec_mode=mode, top_models=models_by_tag.get(tag, []))
        edges.append({"source": f"mod:{mod}", "target": f"task:{tag}", "rel": "contains"})
        edges.append({"source": f"task:{tag}", "target": f"gpu:{gpu}", "rel": "runs_on", "runtime": rt})
        edges.append({"source": f"task:{tag}", "target": f"mode:{mode}", "rel": "scheduled_as"})
        for app in apps:
            add_node(f"app:{app}", "pixos_app", app)
            edges.append({"source": f"task:{tag}", "target": f"app:{app}", "rel": "feeds_app"})
        for dt in ins:
            add_node(f"dt:{dt}", "data_type", dt)
            edges.append({"source": f"dt:{dt}", "target": f"task:{tag}", "rel": "input_to"})
        for dt in outs:
            add_node(f"dt:{dt}", "data_type", dt)
            edges.append({"source": f"task:{tag}", "target": f"dt:{dt}", "rel": "emits"})

    graph = {
        "schema": "pixos.hf-model-graph/v1",
        "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "stats": {"hf_tasks": len(tasks), "nodes": len(nodes), "edges": len(edges)},
        "nodes": nodes,
        "edges": edges,
    }
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, "w") as f:
        json.dump(graph, f, indent=2)
    return graph


def load_hf_graph(path=DEFAULT_GRAPH_PATH):
    with open(path) as f:
        return json.load(f)


def resolve_task_route(pipeline_tag, graph_path=DEFAULT_GRAPH_PATH):
    """Return GPU tier, runtime, PixOS apps, and batch vs. on-demand routing for a HF task."""
    g = load_hf_graph(graph_path)
    tid = f"task:{pipeline_tag}"
    node = next((n for n in g["nodes"] if n["id"] == tid), None)
    if not node:
        return {"pipeline_tag": pipeline_tag, "colab_gpu": "L4", "runtime": "transformers",
                "exec_mode": "batch", "pixos_apps": ["comfyui"], "top_models": []}
    apps = [e["target"].split(":", 1)[1] for e in g["edges"]
            if e["source"] == tid and e["rel"] == "feeds_app"]
    return {
        "pipeline_tag": pipeline_tag,
        "modality": node.get("modality"),
        "colab_gpu": node.get("colab_gpu", "L4"),
        "runtime": node.get("runtime", "comfyui"),
        "exec_mode": node.get("exec_mode", "batch"),
        "pixos_apps": apps,
        "input_types": node.get("input_types", []),
        "output_types": node.get("output_types", []),
        "top_models": node.get("top_models", []),
    }


def main(argv=None):
    p = argparse.ArgumentParser(prog="pixos colab graph")
    sub = p.add_subparsers(dest="cmd", required=True)
    sy = sub.add_parser("sync", help="Scrape live HF Hub tasks + top models into config/schemas/hf_model_graph.json.")
    sy.add_argument("--out", default=DEFAULT_GRAPH_PATH)
    rt = sub.add_parser("route", help="Resolve GPU, runtime, apps, and batch/on-demand policy for a pipeline_tag.")
    rt.add_argument("pipeline_tag")
    rt.add_argument("--graph", default=DEFAULT_GRAPH_PATH)
    gk = sub.add_parser("gtk", help="Launch native GTK4 + Cairo interactive graph viewer.")
    gk.add_argument("--graph", default=DEFAULT_GRAPH_PATH)
    a = p.parse_args(argv)
    if a.cmd == "sync":
        g = scrape_hf_graph(a.out)
        print(json.dumps({"written": a.out, "stats": g["stats"]}, indent=2))
    elif a.cmd == "route":
        print(json.dumps(resolve_task_route(a.pipeline_tag, a.graph), indent=2))
    elif a.cmd == "gtk":
        viewer = os.path.join(REPO_ROOT, "gtk", "views", "hf_model_graph_view.py")
        subprocess.Popen([sys.executable, viewer, "--graph", a.graph])


if __name__ == "__main__":
    main()
