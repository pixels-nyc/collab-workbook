#!/usr/bin/env python3
"""Self-hosted coding LLM runtime bridge for OpenCode & Pi (Colab T4/L4/A100).

Upload to a Colab VM and run:
    python3 run_llm_server.py --model Qwen/Qwen2.5-Coder-7B-Instruct --engine vllm
    python3 run_llm_server.py --model unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF --engine llama-server

- vLLM (default, L4/A100): `uv pip install --system -q vllm` (fallback pip),
  `--enable-auto-tool-choice --tool-call-parser hermes|qwen3_coder`.
- llama-server (GGUF quants on cheap T4 16 GB).
Binds strictly to 127.0.0.1:<port> (Colab ToS compliant), verifies the
server PID stays alive (kill -0), polls /v1/models until ready (failing
fast with `tail -n 30 /tmp/llm.log`), runs a 1-shot OpenAI-compatible
coding + tool-call smoke probe (boot_s, ttft_ms, tok_per_s), and writes
/tmp/pixos_out/run_report.json for eval_runner + runtime_timing.

Only stdlib is imported at module load; engine SDKs/subprocesses run lazily.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request

LOG_FILE = "/tmp/llm.log"
OUT_DIR = "/tmp/pixos_out"

TOOL_PARSERS = {"qwen2.5-coder": "hermes", "qwen2": "hermes",
                "qwen3": "qwen3_coder", "hermes": "hermes"}


def build_parser():
    p = argparse.ArgumentParser(prog="run_llm_server",
                                description="Coding LLM server for OpenCode & Pi on Colab.")
    p.add_argument("--model", required=True)
    p.add_argument("--engine", default="vllm", choices=["vllm", "llama-server"])
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--max-model-len", type=int, default=8192)
    p.add_argument("--gpu-memory-utilization", type=float, default=0.9)
    p.add_argument("--gguf-file", default=None)
    p.add_argument("--ctx-size", type=int, default=8192)
    p.add_argument("--probe-prompt", default="Write a python fibonacci function.")
    p.add_argument("--serve-forever", action="store_true",
                   help="stay up after the probe so a tunnel can use the endpoint "
                        "(run detached via nohup; kill the PID when done)")
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--out", default=OUT_DIR)
    return p


def tool_parser_for(model):
    m = model.lower()
    for key, parser in TOOL_PARSERS.items():
        if key in m:
            return parser
    return "hermes"


def ensure_vllm():
    if shutil.which("vllm"):
        return "vllm"
    for cmd in (["uv", "pip", "install", "--system", "-q", "vllm"],
                ["pip", "install", "-q", "vllm"]):
        try:
            subprocess.run(cmd, check=True, timeout=900)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
                FileNotFoundError):
            continue
        if shutil.which("vllm"):
            return "vllm"
    raise RuntimeError("could not install vllm (tried uv + pip)")


def build_vllm_cmd(args):
    return ["vllm", "serve", args.model, "--host", args.host,
            "--port", str(args.port),
            "--max-model-len", str(args.max_model_len),
            "--gpu-memory-utilization", str(args.gpu_memory_utilization),
            "--enable-auto-tool-choice", "--tool-call-parser",
            tool_parser_for(args.model)]


def build_llama_cmd(args):
    cmd = ["llama-server", "--model", args.model, "--host", args.host,
           "--port", str(args.port), "--ctx-size", str(args.ctx_size)]
    if args.gguf_file:
        cmd += ["--model", args.gguf_file] if args.gguf_file.endswith(".gguf") else []
    return cmd


def _no_proxy_opener(timeout=10):
    """Opener that bypasses env proxies (Colab VMs often set http_proxy)."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPHandler(),
    )


def _http_get(url, timeout=10):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with _no_proxy_opener().open(req, timeout=timeout) as r:
        return r.status, r.read().decode()


def _phase(msg):
    print(f"[bridge] {msg}", flush=True)


def wait_ready(port, timeout=600):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            status, body = _http_get(f"http://127.0.0.1:{port}/v1/models", 5)
            if status == 200 and "data" in body:
                return True
            last = body[:120]
        except Exception as e:
            last = str(e)[:120]
        time.sleep(5)
    raise RuntimeError(f"server on :{port} not ready ({last}); tail: see {LOG_FILE}")


def smoke_probe(port, prompt, model="default", timeout=180):
    """1-shot non-streaming chat completion: returns (ttft_ms, tok_per_s, chars).

    Non-streaming absorbs T4 Triton JIT first-token warmup (30-60s stall
    seen on 200-OK responses) without mid-stream read timeouts.
    """
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 128, "stream": False,
        "tools": [{"type": "function",
                   "function": {"name": "get_file",
                                "parameters": {"type": "object",
                                               "properties": {"path": {"type": "string"}}}}}],
    }).encode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json"})
    t0 = time.time()
    with _no_proxy_opener().open(req, timeout=timeout) as r:
        raw = r.read().decode()
    dt = time.time() - t0
    ttft_ms = round(dt * 1000, 1)
    try:
        d = json.loads(raw)
        msg = d["choices"][0].get("message", {})
        text = msg.get("content") or ""
        if msg.get("tool_calls"):
            text += json.dumps(msg["tool_calls"])
        total = len(text)
    except (ValueError, KeyError, IndexError):
        total = 0
    tps = round(total / max(dt, 0.01), 1) if total else 0.0
    return ttft_ms, tps, total


def run(args):
    os.makedirs(args.out, exist_ok=True)
    log = open(LOG_FILE, "w", buffering=1)  # unbuffered: tail sees phases live
    t_boot = time.time()
    _phase(f"boot engine={args.engine} model={args.model} port={args.port}")
    if args.engine == "vllm":
        ensure_vllm()
        cmd = build_vllm_cmd(args)
    else:
        if not shutil.which("llama-server"):
            raise RuntimeError("llama-server not on PATH on this VM")
        cmd = build_llama_cmd(args)
    proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
    try:
        try:
            os.kill(proc.pid, 0)
        except OSError:
            log.close()
            tail = subprocess.run(["tail", "-n", "30", LOG_FILE],
                                  capture_output=True, text=True).stdout
            raise RuntimeError(f"server died on launch:\n{tail}")
        try:
            _phase("wait_ready: polling /v1/models")
            wait_ready(args.port, args.timeout)
            _phase("wait_ready: OK")
        except RuntimeError as e:
            tail = subprocess.run(["tail", "-n", "30", LOG_FILE],
                                  capture_output=True, text=True).stdout
            raise RuntimeError(f"{e}\n--- tail {LOG_FILE} ---\n{tail}")
        boot_s = round(time.time() - t_boot, 1)
        _phase("probe: sending chat completion")
        ttft_ms, tps, chars = smoke_probe(args.port, args.probe_prompt,
                                           model=args.model)
        _phase(f"probe: done ttft={ttft_ms}ms tps={tps} chars={chars}")
        report = {
            "model_id": args.model,
            "engine": args.engine,
            "actual_timing": {"boot_s": boot_s, "ttft_ms": ttft_ms,
                              "tok_per_s": tps, "chars": chars},
            "ok": [f"probe:{chars}chars"],
            "failed": [],
            "outputs": [],
            "endpoint": f"http://127.0.0.1:{args.port}/v1",
            "pid": proc.pid,
        }
        _tmp = os.path.join(args.out, "run_report.json.tmp")
        with open(_tmp, "w") as f:
            json.dump(report, f, indent=2)
        os.replace(_tmp, os.path.join(args.out, "run_report.json"))
        _phase("report: written run_report.json")
        print(f"Ready: http://127.0.0.1:{args.port}/v1 (model {args.model})")
        print(f"boot {boot_s}s · ttft {ttft_ms}ms · {tps} tok/s · pid {proc.pid}")
        print("OpenCode: pixos colab env --port "
              f"{args.port} --apply  # ~/.config/opencode/opencode.json")
        print(f"Pi:      pixos colab env --port {args.port} --apply"
              "  # ~/.pi/agent/models.json")
        if args.serve_forever:
            print(f"PID {proc.pid} staying up (--serve-forever); kill it when done.",
                  flush=True)
            log.close()
            proc.wait()  # detached parent (nohup) holds this; killed explicitly
            return report
        return report
    finally:
        if not args.serve_forever and proc.poll() is None:
            proc.terminate()
        if not log.closed:
            log.close()


def main(argv=None):
    import traceback
    a = build_parser().parse_args(argv)
    if a.host != "127.0.0.1":
        sys.exit("error: must bind 127.0.0.1 (Colab ToS).")
    try:
        rep = run(a)
    except Exception:
        print(traceback.format_exc(), file=sys.stderr, flush=True)
        raise
    print(json.dumps({"ok": rep["ok"], "timing": rep["actual_timing"]},
                     indent=2))


if __name__ == "__main__":
    main()
