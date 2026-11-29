"""Tests for paste-any-URL launcher (zero live GPUs)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import colab.launch as L


def test_classify_url():
    assert L.classify_url("https://huggingface.co/Qwen/Q3")[0] == "hf_model"
    assert L.classify_url("Qwen/Q3")[0] == "hf_model"
    assert L.classify_url("https://huggingface.co/spaces/gradio/hello") == ("hf_space", "gradio/hello")
    assert L.classify_url("https://civitai.com/models/12345")[0] == "civitai"
    assert L.classify_url("civitai:999")[0] == "civitai"


def test_make_ipynb_valid():
    nb = L.make_ipynb("t.ipynb", ["print(1)"])
    assert nb["nbformat"] == 4 and nb["nbformat_minor"] == 5
    assert nb["metadata"]["accelerator"] == "GPU"
    assert nb["cells"][0]["source"] == ["print(1)\n"]


def test_launch_civitai_poi_blocked_before_serve(monkeypatch):
    served = []
    class FakeMod:
        def read_active_profile(self): return None
        def _account_env(self, a=None): return {}
        def cmd_serve(self, ns): served.append(ns.target)
    import colab.red as R
    monkeypatch.setattr(R, "parse_civitai_ref", lambda r: ("1", None))
    monkeypatch.setattr(R, "fetch_civitai_meta", lambda *a: {"poi": True, "name": "x", "type": "LORA"})
    try:
        L.launch_url("https://civitai.com/models/1", FakeMod(), assume_yes=True)
        assert False
    except SystemExit as e:
        assert "poi" in str(e).lower()
    assert served == []


def test_classify_civitai_image():
    import colab.launch as L
    assert L.classify_url("https://civitai.com/images/123") == ("civitai_image", "123")
    assert L.classify_url("https://civitai.red/images/149944702") == ("civitai_image", "149944702")
    assert L.classify_url("https://civitai.red/models/1")[0] == "civitai"


def test_parse_image_id_domains():
    import colab.red as R
    assert R.parse_civitai_image_id("https://civitai.red/images/149944702") == "149944702"
    assert R.parse_civitai_image_id("https://civitai.com/images/1") == "1"
    assert R.parse_civitai_image_id("https://civitai.com/models/1") is None


def test_fetch_image_recipe_resources(monkeypatch):
    import colab.red as R
    import json as _j
    import io as _io
    calls = []
    def _fake(path):
        calls.append(path)
        if path.startswith("/images"):
            return {"items": [{"meta": {
                "prompt": "p", "negativePrompt": "n", "seed": 7,
                "civitaiResources": [{"modelVersionId": 11, "weight": 0.6}],
                "hashes": {}}}]}
        if path == "/model-versions/11":
            return {"id": 11, "modelId": 5}
        raise AssertionError(path)
    monkeypatch.setattr(R, "_civitai_get", _fake)
    monkeypatch.setattr(R, "fetch_civitai_meta",
                        lambda mid, vid: {"id": str(mid), "version_id": str(vid),
                                          "name": "m", "type": "LORA",
                                          "filename": "f.safetensors"})
    rec = R.fetch_civitai_image_recipe("999")
    assert rec["prompt"] == "p" and rec["seed"] == 7
    assert rec["resources"][0]["weight"] == 0.6
    assert "/model-versions/11" in calls


def test_space_meta_and_gpu_map(monkeypatch):
    import colab.launch as L
    import json as _j
    import io as _io
    payload = {"sdk": "gradio",
               "cardData": {"sdk_version": "5.14.0", "app_file": "app.py"},
               "runtime": {"hardware": {"requested": "zero-a10g"}},
               "tags": ["not-for-all-audiences"], "models": ["Comfy-Org/Krea-2"]}
    class _C(_io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    import urllib.request as _ur
    monkeypatch.setattr(_ur, "urlopen", lambda *a, **k: _C(_j.dumps(payload).encode()))
    class FakeMod:
        def _hf_token(self): return ""
    m = L.fetch_hf_space_meta("Ziadhero/Krea-extra", FakeMod())
    assert m["recommended_gpu"] == "L4"
    assert m["sdk_version"] == "5.14.0" and m["nsfw"] is True
    assert "callable(args[0])" in L.ZEROGPU_SHIM


def test_space_nsfw_gate(monkeypatch):
    import colab.launch as L
    import colab.red as R
    monkeypatch.setattr(L, "fetch_hf_space_meta", lambda *a: {
        "sdk": "gradio", "sdk_version": "5.0", "app_file": "app.py",
        "nsfw": True, "recommended_gpu": "L4"})
    try:
        L.launch_url("https://huggingface.co/spaces/x/y?not-for-all-audiences=true",
                     FakeModNoGPU(), fictional_only=False)
        assert False
    except SystemExit as e:
        assert "fictional-only" in str(e).lower()


class FakeModNoGPU:
    def read_active_profile(self): return None
    def _account_env(self, a=None): return {}
    def burn_gate(self, *a, **k): pass
    def cmd_up(self, ns): raise AssertionError("must gate before up")


def test_build_agent_notebook_4_cells():
    import colab.launch as L
    nb = L.build_agent_notebook("hf_model", "o/m",
                                {"pipeline": "text-generation", "license": "apache-2.0",
                                 "markers": ["standard"], "recommended_gpu": "A100",
                                 "nsfw": False},
                                "https://huggingface.co/o/m", "m")
    assert nb["nbformat"] == 4 and nb["nbformat_minor"] == 5
    assert [c["cell_type"] for c in nb["cells"]] == ["markdown", "code", "code", "code"]
    assert "vllm serve" in nb["cells"][3]["source"][0]
    nb2 = L.build_agent_notebook("hf_space", "o/s",
                                 {"sdk": "gradio", "sdk_version": "5.14.0",
                                  "app_file": "app.py", "nsfw": True,
                                  "license": "check", "recommended_gpu": "L4"},
                                 "https://huggingface.co/spaces/o/s", "s")
    assert "POLICY" in "".join(nb2["cells"][0]["source"])
    assert "spaces.py" in nb2["cells"][2]["source"][1]
    nb3 = L.build_agent_notebook("civitai_image", "1",
                                 {"resources": [{"filename": "x.safetensors", "type": "LORA",
                                                 "download_url": "https://u", "weight": 0.5}],
                                  "prompt": "p", "seed": 7, "nsfw": True},
                                 "https://civitai.com/images/1", "civitai-img-1")
    assert "CIVITAI_TOKEN" in nb3["cells"][2]["source"][0]


def test_draft_only_zero_cu(tmp_path, monkeypatch):
    import colab.launch as L
    import colab.red as R
    monkeypatch.setattr(R, "parse_civitai_ref", lambda r: ("1", None))
    monkeypatch.setattr(R, "fetch_civitai_meta",
                        lambda *a: {"poi": False, "name": "M", "type": "LORA"})
    monkeypatch.setattr(R, "enforce_fictional_policy", lambda *a, **k: True)
    class FakeMod:
        PIX_COLAB_DIR = str(tmp_path)
        def _normalize_hf_repo(self, r): return r
        def _hf_model_meta_stdlib(self, r): return {}
        def _hf_token(self): return ""
    res = L.draft_notebook("civitai:1", FakeMod(), out_dir=str(tmp_path),
                           fictional_only=True)
    import json as _j
    nb = _j.loads((tmp_path / "m.ipynb").read_text())
    assert len(nb["cells"]) == 4 and nb["cells"][0]["cell_type"] == "markdown"
    assert res["notebook_path"].endswith("m.ipynb")


def test_draft_blocks_poi(monkeypatch):
    import colab.launch as L
    import colab.red as R
    monkeypatch.setattr(R, "parse_civitai_ref", lambda r: ("1", None))
    monkeypatch.setattr(R, "fetch_civitai_meta", lambda *a: {"poi": True, "name": "x"})
    class FakeMod:
        PIX_COLAB_DIR = "/tmp/nonexistent-xyz"
    try:
        L.draft_notebook("civitai:1", FakeMod(), out_dir="/tmp/nonexistent-xyz",
                         fictional_only=True)
        assert False
    except SystemExit as e:
        assert "poi" in str(e).lower()
