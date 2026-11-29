#!/usr/bin/env python3
"""60-second headless diffusers fast-path for Colab T4/L4 (no ComfyUI clone).

Upload to any Colab VM and run:
    python3 run_diffusers_turbo.py --model Tongyi-MAI/Z-Image-Turbo \\
        --prompt "..." --seeds 42,43 --steps 4 --out /tmp/pixos_out

Loads AutoPipelineForText2Image once (float16/bfloat16 on GPU), generates
all seeds, writes PNGs + run_report.json ready for
compute.eval_runner.ingest_run_report().

torch/diffusers import lazily inside run() so --help and unit tests work
on CPU-only machines.
"""
import argparse
import json
import os
import sys
import time


def build_parser():
    p = argparse.ArgumentParser(prog="run_diffusers_turbo",
                                description="60s headless diffusers T2I on Colab T4/L4.")
    p.add_argument("--model", required=True)
    p.add_argument("--prompt", required=True)
    p.add_argument("--negative", default="")
    p.add_argument("--seeds", default="42")
    p.add_argument("--steps", type=int, default=4)
    p.add_argument("--guidance", type=float, default=0.0)
    p.add_argument("--width", type=int, default=1024)
    p.add_argument("--height", type=int, default=1024)
    p.add_argument("--dtype", default="float16",
                   choices=["float16", "bfloat16", "float32"])
    p.add_argument("--out", default="/tmp/pixos_out")
    return p


def parse_seeds(raw):
    seeds = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if part:
            seeds.append(int(part))
    return seeds or [42]


def run(args):
    import torch
    from diffusers import AutoPipelineForText2Image
    t_boot = time.time()
    dtype = {"float16": torch.float16, "bfloat16": torch.bfloat16,
             "float32": torch.float32}[args.dtype]
    pipe = AutoPipelineForText2Image.from_pretrained(args.model, torch_dtype=dtype)
    if torch.cuda.is_available():
        pipe = pipe.to("cuda")
    boot_s = round(time.time() - t_boot, 2)
    os.makedirs(args.out, exist_ok=True)
    seeds = parse_seeds(args.seeds)
    outputs, failed = [], []
    t0 = time.time()
    for seed in seeds:
        try:
            gen = torch.Generator("cuda" if torch.cuda.is_available() else "cpu")
            gen.manual_seed(seed)
            img = pipe(prompt=args.prompt, negative_prompt=args.negative or None,
                       num_inference_steps=args.steps,
                       guidance_scale=args.guidance, width=args.width,
                       height=args.height, generator=gen).images[0]
            fn = f"seed{seed}.png"
            img.save(os.path.join(args.out, fn))
            outputs.append(fn)
        except Exception as e:
            failed.append({"seed": seed, "error": str(e)[:300]})
    wall_s = round(time.time() - t0, 2)
    report = {
        "model_id": args.model,
        "actual_timing": {
            "boot_s": boot_s,
            "avg_item_s": round(wall_s / max(len(seeds), 1), 2),
            "wall_s": wall_s,
        },
        "ok": outputs,
        "failed": failed,
        "outputs": outputs,
    }
    with open(os.path.join(args.out, "run_report.json"), "w") as f:
        json.dump(report, f, indent=2)
    return report


def main(argv=None):
    a = build_parser().parse_args(argv)
    rep = run(a)
    print(json.dumps({"ok": rep["ok"], "failed": rep["failed"],
                      "timing": rep["actual_timing"]}, indent=2))
    return rep


if __name__ == "__main__":
    main()
