#!/usr/bin/env python3
"""VRAM-matched GPU+model failover for Colab AI runtime.

Fallback chain: A100 -> G4 (T4) -> L4. Models are pinned per tier so a
VRAM-constrained L4 always drops to FP8 quantization instead of failing
on a higher-precision weight.
"""

from . import runtime_probe as P

MODEL_QWEN3_14B_FP8 = "Qwen3-14B-FP8"
MODEL_QWEN3_14B_BF16 = "Qwen3-14B-BF16"
MODEL_QWEN3_32B = "Qwen3-32B"

# Minimum VRAM (MiB) per model weight.
MODEL_MIN_VRAM_MB = {
    MODEL_QWEN3_14B_FP8: 16 * 1024,
    MODEL_QWEN3_14B_BF16: 32 * 1024,
    MODEL_QWEN3_32B: 72 * 1024,
}

# Preferred model per GPU class.
CLASS_MODEL = {
    P.GPU_A100: MODEL_QWEN3_32B,
    P.GPU_G4: MODEL_QWEN3_14B_BF16,
    P.GPU_L4: MODEL_QWEN3_14B_FP8,
}

# Ordered fallback chain (best -> most available).
FALLBACK_CHAIN = [P.GPU_A100, P.GPU_G4, P.GPU_L4]


def select_model(probe_result=None, available_classes=None):
    """Pick (gpu_class, model) honoring the A100 -> G4 -> L4 chain.

    If `available_classes` is given, only those tiers are eligible
    (graceful degradation); otherwise tiers derive from the probe.
    An L4 (or <=24GB VRAM) always resolves to Qwen3-14B-FP8.
    """
    probe_result = probe_result or {}
    gpus = probe_result.get("gpus") or []
    detected = [g["gpu_class"] for g in gpus]
    total_vram = probe_result.get("total_vram_mb", 0)

    pool = ([c for c in FALLBACK_CHAIN if c in (available_classes or [])]
            if available_classes is not None
            else [c for c in FALLBACK_CHAIN if c in detected])
    if not pool:
        # No A100/G4/L4 at all: safest floor is L4+FP8.
        return {"gpu_class": P.GPU_L4, "model": MODEL_QWEN3_14B_FP8,
                "degraded": True}

    chosen = pool[0]
    model = CLASS_MODEL[chosen]
    # VRAM guard: constrained cards always drop to FP8.
    if total_vram and total_vram < MODEL_MIN_VRAM_MB[model]:
        if total_vram >= MODEL_MIN_VRAM_MB[MODEL_QWEN3_14B_FP8]:
            model = MODEL_QWEN3_14B_FP8
    if chosen == P.GPU_L4:
        model = MODEL_QWEN3_14B_FP8
    return {"gpu_class": chosen, "model": model,
            "degraded": chosen != P.GPU_A100}
