"""Unit tests for pix colab comfy — mocked urllib, no live server."""
import io
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.comfy as C


class FakeResp:
    def __init__(self, data=b"{}", status=200):
        self._data = data
        self.status = status

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _urlopen_factory(history=None, view=b"PNG"):
    def fake(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else req
        if url.endswith("/system_stats"):
            return FakeResp(json.dumps({"system": {"os": "linux"}}).encode())
        if url.endswith("/prompt"):
            return FakeResp(json.dumps({"prompt_id": "abc"}).encode())
        if "/history/" in url:
            return FakeResp(json.dumps(history or {}).encode())
        if "/view" in url:
            return FakeResp(view)
        if url.endswith("/upload/image"):
            return FakeResp(json.dumps({"name": "up.png"}).encode())
        return FakeResp()
    return fake


def test_status_running():
    with mock.patch.object(C.urllib.request, "urlopen",
                           side_effect=_urlopen_factory()):
        st = C.comfy_status()
    assert st["running"] is True and "stats" in st


def test_status_down():
    with mock.patch.object(C.urllib.request, "urlopen",
                           side_effect=OSError("down")):
        assert C.comfy_status() == {"running": False, "stats": {}}


def test_bootstrap_cmd_contents():
    cmd = C.comfy_bootstrap_cmd("/content/drive/MyDrive/comfy")
    for needle in ("git clone", "ComfyUI", "extra_model_paths.yaml",
                   "/tmp/hf_cache", "drive", "--listen 127.0.0.1",
                   "--port 8188", "/tmp/comfyui.log", "symlink" if False else "ln -sfn"):
        assert needle in cmd, needle


def test_run_patches_and_downloads(tmp_path):
    wf = {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "old"}},
          "2": {"class_type": "KSampler",
                "inputs": {"seed": 1, "steps": 5, "model": ["x", 0]}},
          "3": {"class_type": "LoadImage", "inputs": {"image": "old.png"}}}
    wfp = tmp_path / "w.json"
    wfp.write_text(json.dumps(wf))
    img = tmp_path / "in.png"
    img.write_bytes(b"IMGBYTES")
    hist = {"abc": {"outputs": {"9": {"images": [
        {"filename": "out.png", "subfolder": "", "type": "output"}]}}}}
    seen = {}

    def fake(req, timeout=10):
        url = req.full_url
        if url.endswith("/prompt"):
            seen["prompt"] = json.loads(req.data.decode())
            return FakeResp(json.dumps({"prompt_id": "abc"}).encode())
        if "/history/" in url:
            return FakeResp(json.dumps(hist).encode())
        if "/view" in url:
            return FakeResp(b"PNGDATA")
        if url.endswith("/upload/image"):
            return FakeResp(json.dumps({"name": "up.png"}).encode())
        raise AssertionError(url)

    with mock.patch.object(C.urllib.request, "urlopen", side_effect=fake):
        with mock.patch.object(C.time, "sleep", lambda s: None):
            res = C.comfy_run(str(wfp), str(tmp_path / "o"),
                              prompt="hero", seed=7, steps=9,
                              image=str(img))
    assert res["outputs"] == [str(tmp_path / "o" / "out.png")]
    assert (tmp_path / "o" / "out.png").read_bytes() == b"PNGDATA"
    p = seen["prompt"]["prompt"]
    assert p["1"]["inputs"]["text"] == "hero"
    assert p["2"]["inputs"]["seed"] == 7 and p["2"]["inputs"]["steps"] == 9
    assert p["3"]["inputs"]["image"] == "up.png"


def test_open_verifies_then_opens():
    with mock.patch.object(C, "comfy_status",
                           return_value={"running": True, "stats": {}}), \
         mock.patch.object(C.subprocess, "run") as run:
        res = C.comfy_open(8188, "coder")
    assert res["opened"] is True
    assert run.call_args[0][0][:3] == ["chrome-box", "--profile", "colab_coder"]


def test_open_when_down():
    with mock.patch.object(C, "comfy_status",
                           return_value={"running": False, "stats": {}}):
        assert C.comfy_open()["opened"] is False


def test_workflows_valid_json():
    d = Path(__file__).parent / "comfy_workflows"
    for fn in ("2d_concept.json", "flux_asset.json",
               "cutscene_i2v.json", "prop_3d_glb.json"):
        wf = json.loads((d / fn).read_text())
        assert isinstance(wf, dict) and wf
        assert any("KSampler" in str(v) or "Sampler" in str(v)
                   or "CLIPTextEncode" in str(v) for v in wf.values())


def test_lora_stack_patch_existing(tmp_path):
    from colab.comfy import _stack_loras
    wf = {"1": {"class_type": "LoraLoader",
                "inputs": {"lora_name": "old.safetensors", "strength_model": 1.0,
                           "strength_clip": 1.0, "model": ["2", 0], "clip": ["3", 0]}},
          "2": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "clip": ["1", 0]}}}
    _stack_loras(wf, ["new.safetensors:0.5"])
    assert wf["1"]["inputs"]["lora_name"] == "new.safetensors"
    assert wf["1"]["inputs"]["strength_model"] == 0.5


def test_lora_stack_insert_before_ksampler():
    from colab.comfy import _stack_loras
    wf = {"5": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "clip": ["2", 0]}}}
    _stack_loras(wf, ["lora_a.safetensors"])
    loader = next(n for n in wf.values() if n.get("class_type") == "LoraLoader")
    assert loader["inputs"]["lora_name"] == "lora_a.safetensors"
    assert loader["inputs"]["strength_model"] == 0.8
    assert wf["5"]["inputs"]["model"][0] != "1"


def test_lora_ls_parses_object_info(monkeypatch):
    from colab import comfy as CF
    import json as _j
    payload = _j.dumps({"LoraLoader": {"input": {"required": {
        "lora_name": [["a.safetensors", "b.safetensors"], {}]}}}}).encode()
    monkeypatch.setattr(CF, "_get", lambda *a, **k: (200, payload))
    assert CF.comfy_lora_ls() == ["a.safetensors", "b.safetensors"]
    monkeypatch.setattr(CF, "_get", lambda *a, **k: (500, b""))
    assert CF.comfy_lora_ls() == []


def _wf_two_enc():
    return {"1": {"class_type": "CheckpointLoaderSimple", "inputs": {}},
            "2": {"class_type": "CLIPTextEncode", "inputs": {"text": "old", "clip": ["1", 1]}},
            "3": {"class_type": "CLIPTextEncode", "inputs": {"text": "oldneg", "clip": ["1", 1]}},
            "5": {"class_type": "KSampler", "inputs": {"seed": 1, "steps": 5, "model": ["1", 0]}},
            "9": {"class_type": "SaveImage", "inputs": {}}}


def test_apply_loras_patches_existing():
    wf = {"1": {"class_type": "LoraLoader", "inputs": {"lora_name": "x", "strength_model": 1.0, "strength_clip": 1.0}},
          "5": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "clip": ["1", 1]}}}
    C.apply_loras(wf, ["new.safetensors:0.8"])
    assert wf["1"]["inputs"]["lora_name"] == "new.safetensors"
    assert wf["1"]["inputs"]["strength_model"] == 0.8


def test_apply_loras_chains_new():
    wf = {"5": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "clip": ["1", 1]}}}
    C.apply_loras(wf, ["a.safetensors", "b.safetensors:0.5"])
    loaders = [n for n in wf.values() if n.get("class_type") == "LoraLoader"]
    assert len(loaders) == 2
    assert any(n["inputs"]["lora_name"] == "b.safetensors" for n in loaders)


def test_keyboard_interrupt_posts_interrupt(tmp_path):
    wfp = tmp_path / "w.json"
    wfp.write_text(json.dumps(_wf_two_enc()))
    hist = {"abc": {"outputs": {}}}
    posted = []

    def fake(req, timeout=10):
        url = req.full_url
        if url.endswith("/interrupt"):
            posted.append(url)
            return FakeResp(b"{}")
        if url.endswith("/prompt"):
            return FakeResp(json.dumps({"prompt_id": "abc"}).encode())
        if "/history/" in url:
            raise KeyboardInterrupt()
        raise AssertionError(url)

    with mock.patch.object(C.urllib.request, "urlopen", side_effect=fake):
        with mock.patch.object(C.time, "sleep", lambda s: None):
            with pytest.raises(SystemExit):
                C.comfy_run(str(wfp), str(tmp_path / "o"))
    assert any(u.endswith("/interrupt") for u in posted)


def test_batch_three_queues_and_sidecars(tmp_path):
    wfp = tmp_path / "w.json"
    wfp.write_text(json.dumps(_wf_two_enc()))
    hist = {"p%d" % i: {"outputs": {"9": {"images": [{"filename": "o.png", "subfolder": "", "type": "output"}]}}} for i in range(3)}
    pids = ["p0", "p1", "p2"]
    calls = {"n": 0}

    def fake(req, timeout=10):
        url = req.full_url
        if url.endswith("/prompt"):
            i = calls["n"]
            calls["n"] += 1
            return FakeResp(json.dumps({"prompt_id": pids[i]}).encode())
        if "/history/" in url:
            pid = url.rsplit("/", 1)[-1]
            return FakeResp(json.dumps({pid: hist[pid]}).encode())
        if "/view" in url:
            return FakeResp(b"PNG")
        raise AssertionError(url)

    with mock.patch.object(C.urllib.request, "urlopen", side_effect=fake):
        with mock.patch.object(C.time, "sleep", lambda s: None):
            res = C.comfy_run(str(wfp), str(tmp_path / "o"), prompt="p",
                              negative="n", seeds=[11, 22, 33],
                              loras=["a.safetensors:0.5"])
    assert calls["n"] == 3 and len(res["outputs"]) == 3
    for dest in res["outputs"]:
        assert dest.startswith(str(tmp_path / "o" / "seed"))
        meta = json.loads(Path(dest + ".meta.json").read_text())
        assert meta["prompt"] == "p" and meta["loras"] == ["a.safetensors:0.5"]


def test_inspect_remote_cmd_construction():
    with mock.patch.object(C.shutil, "which",
                           side_effect=lambda x: f"/bin/{x}"), \
         mock.patch.object(C.os.path, "isfile", return_value=False), \
         mock.patch.object(C.subprocess, "Popen") as pop:
        cmd = C.comfy_inspect("a.png", waypipe_host="colab-vm")
    assert cmd == ["waypipe", "ssh", "colab-vm", "imv", "a.png"]
    assert pop.called


def test_inspect_remote_requires_waypipe():
    with mock.patch.object(C.shutil, "which", return_value=None), \
         mock.patch.object(C.os.path, "isfile", return_value=False):
        with pytest.raises(FileNotFoundError):
            C.comfy_inspect("a.png", waypipe_host="colab-vm")


def test_inspect_remote_via_launcher(monkeypatch):
    monkeypatch.setattr(C, "WAYPIPE_LAUNCHER", "/tmp/fake-launch.sh")
    with mock.patch.object(C.os.path, "isfile", return_value=True), \
         mock.patch.object(C.os, "access", return_value=True), \
         mock.patch.object(C.shutil, "which",
                           side_effect=lambda x: f"/bin/{x}"), \
         mock.patch.object(C.subprocess, "Popen") as pop:
        cmd = C.comfy_inspect("a.png", waypipe_host="colab-vm")
    assert cmd[:2] == ["/tmp/fake-launch.sh", "colab-vm"]
    assert pop.called


def test_inspect_inline_png(monkeypatch):
    import sys as _sys, types
    mod = types.ModuleType("magic.pixel_preview")
    mod.render_preview = mock.Mock()
    _sys.modules["magic.pixel_preview"] = mod
    try:
        cmd = C.comfy_inspect("a.png", inline=True)
    finally:
        del _sys.modules["magic.pixel_preview"]
    assert cmd == ["pixel_preview", "a.png"]
    assert mod.render_preview.called


def test_pick_viewer_glb_blender_which():
    with mock.patch.object(C.shutil, "which",
                           side_effect=lambda x: "/usr/bin/blender" if x == "blender" else None):
        assert C._pick_viewer("m.glb") == ["blender", "m.glb"]


def test_pick_viewer_glb():
    with mock.patch.object(C.shutil, "which",
                           side_effect=lambda x: "/bin/f3d" if x == "f3d" else None):
        assert C._pick_viewer("m.glb") == ["f3d", "m.glb"]


def test_watch_skips_seen_downloads_new(tmp_path):
    pid_old, pid_new = "oldpid123456", "newpid123456"
    old_out = {"9": {"images": [
        {"filename": "old.png", "subfolder": "", "type": "output"}]}}
    new_out = {"9": {"images": [
        {"filename": "new.png", "subfolder": "", "type": "output"}]}}
    seq = [{pid_old: {"outputs": old_out}},
           {pid_old: {"outputs": old_out},
            pid_new: {"outputs": new_out, "prompt": {"pos": "hero"}}}]
    calls = {"h": 0}

    def fake_get(url, timeout=10):
        if url.endswith("/history"):
            i = min(calls["h"], 1)
            calls["h"] += 1
            return 200, json.dumps(seq[i]).encode()
        if "/view" in url:
            return 200, b"BYTES"
        raise AssertionError(url)

    with mock.patch.object(C, "_get", side_effect=fake_get):
        C.comfy_watch(str(tmp_path), port=8188, once=True)
    dest = tmp_path / f"{pid_new[:8]}_new.png"
    assert dest.read_bytes() == b"BYTES"
    meta = json.loads((tmp_path / (dest.name + ".meta.json")).read_text())
    assert meta["prompt_id"] == pid_new
    assert not (tmp_path / f"{pid_old[:8]}_old.png").exists()


def test_apply_checkpoint_both_node_types():
    wf = {"1": {"class_type": "CheckpointLoaderSimple",
                "inputs": {"ckpt_name": "old.safetensors"}},
          "2": {"class_type": "UNETLoader",
                "inputs": {"unet_name": "old_unet.safetensors"}}}
    C.apply_checkpoint(wf, "new.safetensors")
    assert wf["1"]["inputs"]["ckpt_name"] == "new.safetensors"
    assert wf["2"]["inputs"]["unet_name"] == "new.safetensors"


def test_red_gate_blocks_chroma_without_attestation(tmp_path):
    d = Path(__file__).parent / "comfy_workflows"
    wf = json.loads((d / "chroma_uncensored.json").read_text())
    with mock.patch.object(C.sys.stdin, "isatty", return_value=False):
        with pytest.raises(SystemExit):
            C.enforce_comfy_red_gate(str(d / "chroma_uncensored.json"), wf,
                                     [], False, False)
    markers, is_red = C.enforce_comfy_red_gate(
        str(d / "chroma_uncensored.json"), wf, [], True, False)
    assert is_red is True and "red{nsfw}" in markers


def test_run_sidecar_new_keys(tmp_path):
    wfp = tmp_path / "w.json"
    wfp.write_text(json.dumps(_wf_two_enc()))
    hist = {"abc": {"outputs": {"9": {"images": [
        {"filename": "out.png", "subfolder": "", "type": "output"}]}}}}

    def fake(req, timeout=10):
        url = req.full_url
        if url.endswith("/prompt"):
            return FakeResp(json.dumps({"prompt_id": "abc"}).encode())
        if "/history/" in url:
            return FakeResp(json.dumps(hist).encode())
        if "/view" in url:
            return FakeResp(b"PNGDATA")
        raise AssertionError(url)

    with mock.patch.object(C.urllib.request, "urlopen", side_effect=fake):
        with mock.patch.object(C.time, "sleep", lambda s: None):
            C.comfy_run(str(wfp), str(tmp_path / "o"), fictional_only=True)
    meta = json.loads((tmp_path / "o" / "out.png.meta.json").read_text())
    assert "checkpoint" in meta and "safety_markers" in meta
    assert "fictional_only_attested" in meta and "output_sha256" in meta
    assert meta["fictional_only_attested"] is True
    import hashlib as _h
    assert meta["output_sha256"] == _h.sha256(b"PNGDATA").hexdigest()


def test_replay_aborts_on_poi_before_queue(tmp_path):
    import colab.red as R
    recipe = {"prompt": "p", "negative": "n", "seed": 1, "steps": 5,
              "resources": [{"filename": "evil.safetensors", "type": "LORA",
                             "weight": 0.9, "poi": True, "nsfw": True}]}
    queued = []
    with mock.patch.object(R, "parse_civitai_image_id", return_value="123"), \
         mock.patch.object(R, "fetch_civitai_image_recipe", return_value=recipe), \
         mock.patch.object(C, "comfy_run",
                           side_effect=lambda *a, **k: queued.append((a, k))):
        with pytest.raises(SystemExit):
            C.comfy_replay("https://civitai.com/images/123",
                           str(tmp_path), fictional_only=True)
    assert queued == []


def test_new_workflows_have_ksampler_lora():
    d = Path(__file__).parent / "comfy_workflows"
    for fn in ("chroma_uncensored.json", "sdxl_tileable_texture.json"):
        wf = json.loads((d / fn).read_text())
        kinds = [v.get("class_type") for v in wf.values()]
        assert "KSampler" in kinds and "LoraLoader" in kinds


def test_replay_empty_resources_requires_attestation(tmp_path):
    import colab.red as R
    with mock.patch.object(R, "parse_civitai_image_id", return_value="1"), \
         mock.patch.object(R, "fetch_civitai_image_recipe",
                           return_value={"prompt": "p", "resources": []}), \
         mock.patch.object(C, "comfy_run") as mrun:
        with pytest.raises(SystemExit):
            C.comfy_replay("https://civitai.com/images/1", str(tmp_path),
                           fictional_only=False)
        assert mrun.call_count == 0


def test_run_checkpoint_override_caught_by_red_gate(tmp_path):
    wf = {"1": {"class_type": "CheckpointLoaderSimple",
                "inputs": {"ckpt_name": "safe.safetensors"}},
          "2": {"class_type": "KSampler", "inputs": {"seed": 1}}}
    fp = tmp_path / "wf.json"
    fp.write_text(json.dumps(wf))
    with mock.patch.object(C, "_post") as mpost, \
         mock.patch.object(C, "_get") as mget:
        mpost.return_value = (200, json.dumps({"prompt_id": "pid1"}).encode())
        mget.side_effect = [
            (200, json.dumps({"pid1": {"outputs": {}}}).encode()),
            (200, b"PNGDATA")]
        with pytest.raises(SystemExit):
            C.comfy_run(str(fp), str(tmp_path / "o"), checkpoint="red{nsfw}.safetensors",
                        fictional_only=False)


def test_apply_node_overrides_class_and_id():
    wf = {"7": {"class_type": "KSampler", "inputs": {"cfg": 1.0}},
          "9": {"class_type": "CLIPTextEncode", "inputs": {"text": "a"}}}
    C.apply_node_overrides(wf, {"KSampler.cfg": "6.5"})
    assert wf["7"]["inputs"]["cfg"] == 6.5
    C.apply_node_overrides(wf, ["9.text=hello"])
    assert wf["9"]["inputs"]["text"] == "hello"


def test_inspect_inline_fallback_no_magic(monkeypatch):
    import sys as _sys
    monkeypatch.setitem(_sys.modules, "magic.pixel_preview", None)
    monkeypatch.setitem(_sys.modules, "colab.magic.pixel_preview", None)
    real_import = __import__

    def fake_import(name, *a, **k):
        if name in ("magic.pixel_preview", "colab.magic.pixel_preview"):
            raise ImportError("no magic")
        return real_import(name, *a, **k)

    monkeypatch.setattr("builtins.__import__", fake_import)
    monkeypatch.setattr(C.shutil, "which", lambda x: "/usr/bin/xdg-open" if x == "xdg-open" else None)
    called = []
    monkeypatch.setattr(C.subprocess, "Popen",
                        lambda *a, **k: called.append(a) or mock.Mock())
    cmd = C.comfy_inspect("a.png", inline=True)
    assert cmd and called
