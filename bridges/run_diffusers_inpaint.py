#!/usr/bin/env python3
"""run_diffusers_inpaint.py — standalone Colab T4/L4 inpainting bridge.

Lazy imports only (no torch/diffusers/PIL at module top level so unit
tests run on CPU-only machines). Resizes/pads inputs to multiples of 8
and restores original dimensions on save so PhotoCraft layer composite
aligns pixel-for-pixel. Writes inpaint_seed<N>.png + run_report.json
compatible with compute.eval_runner.ingest_run_report().
"""
import argparse
import json
import os
import sys
import time


def pad_to_multiple_of_8(w, h, multiple=8):
    """Return (new_w, new_h, pad_right, pad_bottom) padded up to multiple."""
    nw = ((w + multiple - 1) // multiple) * multiple
    nh = ((h + multiple - 1) // multiple) * multiple
    return nw, nh, nw - w, nh - h


def build_report(model_id, outputs, failed, boot_s, wall_s):
    """run_report.json payload matching eval_runner.ingest_run_report()."""
    n = len(outputs)
    avg = wall_s / n if n else 0.0
    return {"model_id": model_id, "exec_mode": "on-demand",
            "actual_timing": {"boot_s": boot_s, "avg_item_s": avg,
                              "wall_s": wall_s},
            "ok": outputs, "failed": failed, "outputs": outputs}


def parse_args(argv=None):
    p = argparse.ArgumentParser(prog="run_diffusers_inpaint",
                                description="SDXL inpainting bridge (Colab T4/L4).")
    p.add_argument("--image", required=True, help="base image path")
    p.add_argument("--mask", required=True, help="binary mask path")
    p.add_argument("--prompt", required=True)
    p.add_argument("--negative", default="")
    p.add_argument("--model",
                   default="diffusers/stable-diffusion-xl-1.0-inpainting-0.1")
    p.add_argument("--strength", type=float, default=0.85)
    p.add_argument("--steps", type=int, default=20)
    p.add_argument("--guidance", type=float, default=7.5)
    p.add_argument("--seeds", default="42")
    p.add_argument("--out", default="/tmp/pixos_out")
    return p.parse_args(argv)


def parse_seeds(raw):
    return [int(s) for s in str(raw).split(",") if s.strip()]


def run_inpaint(args):
    """Heavy path: torch/diffusers only imported here (needs CUDA)."""
    import torch  # noqa
    os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")
    from diffusers import AutoPipelineForInpainting  # noqa
    from PIL import Image, ImageOps  # noqa
    t0 = time.time()
    pipe = AutoPipelineForInpainting.from_pretrained(
        args.model, torch_dtype=torch.float16)
    pipe.to("cuda")
    boot_s = time.time() - t0
    img = Image.open(args.image).convert("RGB")
    mask = Image.open(args.mask).convert("L")
    ow, oh = img.size
    nw, nh, _, _ = pad_to_multiple_of_8(ow, oh)
    if (nw, nh) != (ow, oh):
        img = ImageOps.pad(img, (nw, nh))
        mask = ImageOps.pad(mask, (nw, nh))
        mask = mask.point(lambda v: 255 if v > 127 else 0)
    os.makedirs(args.out, exist_ok=True)
    outputs, failed = [], []
    gen_t0 = time.time()
    for seed in parse_seeds(args.seeds):
        try:
            out = pipe(prompt=args.prompt, negative_prompt=args.negative or None,
                       image=img, mask_image=mask, strength=args.strength,
                       num_inference_steps=args.steps,
                       guidance_scale=args.guidance,
                       generator=torch.Generator("cuda").manual_seed(seed)).images[0]
            if (nw, nh) != (ow, oh):
                out = out.crop((0, 0, ow, oh))  # restore: pixel-perfect composite
            dest = os.path.join(args.out, f"inpaint_seed{seed}.png")
            out.save(dest)
            outputs.append(dest)
        except Exception as e:
            failed.append({"seed": seed, "error": str(e)})
    wall_s = time.time() - gen_t0
    report = build_report(args.model, outputs, failed, boot_s, wall_s)
    with open(os.path.join(args.out, "run_report.json"), "w") as f:
        json.dump(report, f, indent=2)
    return report


def main(argv=None):
    args = parse_args(argv)
    report = run_inpaint(args)
    print(json.dumps(report, indent=2))
    return 0 if not report["failed"] else 1


if __name__ == "__main__":
    sys.exit(main())
