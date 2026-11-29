"""Run with: pytest -q   (needs requirements-dev.txt; renders real MP4s with the bundled ffmpeg)"""
import json
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from webapp import vast
from webapp.config import Settings, get_settings
from webapp.manifest import ManifestError, default_manifest, load_and_normalize, normalize, parse_manifest, to_director_manifest
from webapp.preview import find_ffmpeg, render_preview

SMALL = {
    "id": "t", "title": "tiny", "brief": {"aspect": "9:16", "fps": 24},
    "transition": {"type": "fade", "duration_s": 0.4},
    "scenes": [{"id": "a", "stage": "old", "title": "A", "caption": "a", "duration_s": 2},
               {"id": "b", "stage": "reveal", "title": "B", "caption": "b", "duration_s": 2}],
}


def duration(path: Path) -> float:
    r = subprocess.run([find_ffmpeg(), "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    h, m, s = r.stderr.split("Duration:")[1].split(",")[0].strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    for k in ("VAST_API_KEY", "COMFYUI_URL", "VAST_TEMPLATE_HASH", "VAST_COMFY_IMAGE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "out"))
    monkeypatch.setenv("PREVIEW_X264_PRESET", "ultrafast")


def test_default_manifest_is_30_40_seconds():
    m = normalize(default_manifest())
    assert 30 <= m["brief"]["length_s"] <= 40
    assert [s["stage"] for s in m["scenes"]] == ["old", "demolition", "painting", "cabinets", "island", "reveal"]


def test_parse_yaml_and_plain_prompt():
    assert normalize(parse_manifest("id: x\nscenes:\n  - {id: a, duration_s: 4}\n"))["scenes"][0]["id"] == "a"
    assert len(load_and_normalize("a kitchen glow-up")["scenes"]) == 6


KITCHEN_PROMPT = """Vertical 9:16 cinematic before/after kitchen renovation, 36 seconds, fixed locked tripod camera, same angle in every shot, photorealistic, warm natural morning light, no people faces, no text.

Scene 1 (0-6s): Old outdated kitchen: dark worn oak cabinets, cracked beige tile backsplash, yellowed laminate countertop, old white appliances, dim lighting, cluttered.
Scene 2 (6-12s): Demolition: workers' hands removing cabinet doors and tiles, dust in the air, debris on the floor, bare walls exposed.
Scene 3 (12-18s): Preparation and painting: smooth patched walls, roller painting walls soft white, drop cloths on the floor, painter's tape.
Scene 4 (18-24s): Installation: new matte sage-green shaker cabinets being installed, large kitchen island with white quartz top placed in the center.
Scene 5 (24-30s): Finishing: white zellige tile backsplash, brushed brass handles and faucet, three pendant lights above the island, stainless steel appliances.
Scene 6 (30-36s): Final reveal: bright modern kitchen, clean and styled, plants and wooden stools at the island, sunlight through the window, slow subtle light shift, satisfying ending.
"""


def test_kitchen_scene_prompt_is_not_parsed_as_yaml():
    m = load_and_normalize(KITCHEN_PROMPT)
    assert m["brief"]["aspect"] == "9:16"
    assert m["brief"]["length_s"] == 36
    assert len(m["scenes"]) == 6
    assert [s["duration_s"] for s in m["scenes"]] == [6, 6, 6, 6, 6, 6]
    assert [s["stage"] for s in m["scenes"]] == ["old", "demolition", "painting", "cabinets", "island", "reveal"]
    assert "Old outdated kitchen" in m["scenes"][0]["title"]
    assert "dark worn oak cabinets" in m["scenes"][0]["prompt"]
    assert "Final reveal" in m["scenes"][5]["title"]


def test_freetext_prompts_with_colons_emoji_and_russian():
    samples = [
        "time is 12:30: go to the kitchen: make coffee",
        "A cozy kitchen 🍳 with morning light ☀️",
        "Старая кухня до ремонта, потом новая светлая кухня",
        "key: value: still a prompt\nanother: line",
        "{oops not json",
        '{"title": "not a manifest"}',
    ]
    for text in samples:
        m = load_and_normalize(text)
        assert len(m["scenes"]) == 6
        assert m["brief"]["prompt"] == text.strip()


def test_emptyish_prompts_are_rejected():
    for bad in ("", "   ", "\n\n", "\t  \n ", None):
        with pytest.raises(ManifestError):
            load_and_normalize(bad)


def test_director_manifest_api_accepts_kitchen_prompt():
    from webapp.main import app

    r = TestClient(app).post("/api/director-manifest", json={"manifest": KITCHEN_PROMPT})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["shots"]) == 6 and body["brief"]["aspect"] == "9:16"
    assert body["brief"]["length_s"] == 36


@pytest.mark.parametrize("bad", ["", "   ", "\n\n", "\t", json.dumps({"scenes": [{"duration_s": 1000}]})])
def test_bad_manifests_rejected(bad):
    with pytest.raises(ManifestError):
        load_and_normalize(bad)


def test_placeholder_values_are_ignored(monkeypatch):
    monkeypatch.setenv("VAST_API_KEY", "YOUR_VAST_API_KEY")
    assert not get_settings().vast_key_ok()


def test_vast_missing_key_is_a_clear_error():
    msg = vast.check_config(get_settings())
    assert msg and "VAST_API_KEY" in msg and "COMFYUI_URL" in msg
    with pytest.raises(vast.VastError):
        vast.VastClient("YOUR_VAST_API_KEY")


def test_vast_defaults_to_builtin_image_and_onstart(monkeypatch):
    monkeypatch.setenv("VAST_API_KEY", "k")
    s = get_settings()
    assert vast.check_config(s) is None and s.vast_image.startswith("pytorch/pytorch:")
    assert s.vast_onstart_url.endswith("/scripts/vast_onstart.sh")
    monkeypatch.setenv("VAST_COMFY_IMAGE", "")  # an empty Render variable means "default", not "nothing"
    assert get_settings().vast_image.startswith("pytorch/pytorch:")
    monkeypatch.setenv("VAST_MAX_DPH", "9")
    assert "VAST_MAX_DPH" in vast.check_config(get_settings())


def test_create_instance_body(monkeypatch):
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("RENDER_GIT_COMMIT", "abc123")
    c = vast.VastClient("k")
    seen = {}

    def fake(method, path, **kw):
        seen.update(method=method, path=path, body=kw["json"])
        return {"success": True, "new_contract": 77}

    c._call = fake
    assert c.create_instance(5, get_settings(), "video-pipeline-x") == 77
    b = seen["body"]
    assert seen["path"] == "/asks/5/" and b["runtype"] == "ssh_direct" and b["label"] == "video-pipeline-x"
    assert b["env"]["-p 8188:8188"] == "1" and b["env"]["VP_MAX_MINUTES"] == "90"
    assert "/abc123/scripts/vast_onstart.sh" in b["onstart"] and "HF_TOKEN" not in b["env"]


def test_offer_search_and_port_mapping(monkeypatch):
    monkeypatch.setenv("VAST_API_KEY", "k")
    c = vast.VastClient("k")
    calls = []

    def fake(method, path, **kw):
        calls.append((method, path, kw))
        return {"offers": [{"id": 1, "gpu_name": "RTX A6000", "gpu_ram": 49140, "dph_total": 0.5},
                           {"id": 2, "gpu_name": "RTX 3060", "gpu_ram": 12288, "dph_total": 0.1},
                           {"id": 3, "gpu_name": "A40", "gpu_ram": 48, "dph_total": 0.4},
                           {"id": 4, "gpu_name": "A40", "gpu_ram": 46068, "dph_total": 0.3, "geolocation": "Beijing, CN"},
                           {"id": 5, "gpu_name": "GB10", "gpu_ram": 121856, "dph_total": 0.2, "cpu_arch": "arm64"}]}

    c._call = fake
    offers = c.search_offers(get_settings())
    # 12 GB card, CN host and ARM host filtered out, cheapest first; MB and GB both understood
    assert [o["id"] for o in offers] == [3, 1]
    q = calls[0][2]["json"]
    assert calls[0][0:2] == ("POST", "/bundles/") and q["verified"] == {"eq": True}
    assert q["dph_total"] == {"lte": 1.5} and q["cuda_max_good"] == {"gte": 13.0} and q["gpu_ram"] == {"gte": 32000}
    inst = {"actual_status": "running", "public_ipaddr": "1.2.3.4 ", "ports": {"8188/tcp": [{"HostIp": "0.0.0.0", "HostPort": "40123"}]}}
    assert vast.comfy_url_from_instance(inst) == "http://1.2.3.4:40123"
    assert vast.comfy_url_from_instance({"ports": {}}) is None
    assert vast.frames_for(5) == 121 and vast.frames_for(7) == 169 and vast.frames_for(100) == 241


def test_preview_render_small(tmp_path):
    m = normalize(SMALL)
    out = render_preview(m, tmp_path / "o.mp4", get_settings(), scale=0.25)
    assert out.exists() and abs(duration(out) - 4.0) < 0.2


def test_api_preview_job_end_to_end():
    from webapp.main import app

    c = TestClient(app)
    assert c.get("/healthz").json()["status"] == "ok"
    assert "<textarea" in c.get("/").text
    cfg = c.get("/api/config").json()
    assert cfg["backends"]["preview"]["available"] and not cfg["backends"]["vast"]["available"]
    r = c.post("/api/jobs", json={"manifest": json.dumps(SMALL), "backend": "preview"})
    assert r.status_code == 202
    jid = r.json()["id"]
    for _ in range(120):
        j = c.get(f"/api/jobs/{jid}").json()
        if j["state"] in ("done", "error"):
            break
        time.sleep(0.5)
    assert j["state"] == "done", j
    v = c.get(j["video_url"])
    assert v.status_code == 200 and v.headers["content-type"] == "video/mp4" and v.content[4:8] == b"ftyp"
    assert "attachment" in c.get(j["download_url"]).headers["content-disposition"]
    # empty prompt and missing backend config are 400s with a readable message
    assert c.post("/api/jobs", json={"manifest": "   ", "backend": "preview"}).status_code == 400
    r = c.post("/api/jobs", json={"manifest": json.dumps(SMALL), "backend": "vast"})
    assert r.status_code == 400 and "VAST_API_KEY" in r.json()["detail"]
    assert c.get("/api/jobs/nope").status_code == 404


def test_director_manifest_shape():
    d = to_director_manifest(default_manifest())
    assert d["schema_version"] == "1.0" and len(d["shots"]) == 6 and d["brief"]["aspect"] == "9:16"


# ---- a fake ComfyUI server proves the whole vast pipeline (COMFYUI_URL mode) without a GPU or keys
class FakeComfy(BaseHTTPRequestHandler):
    clip: bytes = b""
    submitted: list = []

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith("/system_stats"):
            return self._json({"system": {}})
        if self.path.startswith("/object_info"):
            root = Path(__file__).resolve().parent.parent
            s = get_settings()
            info = {}
            for rel in (s.comfy_workflow, s.comfy_i2v_workflow):
                wf = json.loads((root / rel).read_text())
                for n in wf.values():
                    info.setdefault(n["class_type"], {"input": {"required": {}}})
                    f = {"UNETLoader": "unet_name", "UnetLoaderGGUF": "unet_name", "VAELoader": "vae_name", "CLIPLoader": "clip_name", "LatentUpscaleModelLoader": "model_name"}.get(n["class_type"])
                    if f:
                        info[n["class_type"]]["input"]["required"].setdefault(f, [[]])[0].append(n["inputs"][f])
            return self._json(info)
        if self.path.startswith("/history/"):
            pid = self.path.split("/")[2].split("?")[0]
            return self._json({pid: {"status": {"status_str": "success", "completed": True},
                                     "outputs": {"75": {"images": [{"filename": "scene.mp4", "subfolder": "video", "type": "output"}], "animated": [True]}}}})
        if self.path.startswith("/view"):
            self.send_response(200); self.send_header("Content-Type", "video/mp4"); self.send_header("Content-Length", str(len(self.clip))); self.end_headers(); self.wfile.write(self.clip)
            return
        self._json({}, 404)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.startswith("/upload/image"):
            return self._json({"name": "start.jpg", "subfolder": "", "type": "input"})
        body = json.loads(raw or b"{}")
        if self.path == "/prompt":
            self.submitted.append(body["prompt"])
            return self._json({"prompt_id": f"p{len(self.submitted)}"})
        self._json({})


def test_vast_pipeline_against_fake_comfyui(monkeypatch, tmp_path):
    clip = tmp_path / "scene.mp4"
    subprocess.run([find_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=272x480:rate=24:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip)], check=True)
    FakeComfy.clip, FakeComfy.submitted = clip.read_bytes(), []
    srv = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("COMFYUI_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("PREVIEW_X264_PRESET", "ultrafast")
    s = get_settings()
    m = normalize(SMALL)
    msgs = []
    out = vast.run_vast(m, tmp_path / "v.mp4", s, "t1", lambda f, t: msgs.append(t), lambda: False, lambda t: None)
    srv.shutdown()
    assert abs(duration(out) - 4.0) < 0.2
    assert len(FakeComfy.submitted) == 2
    first, second = FakeComfy.submitted
    assert first["356"]["inputs"]["length"] == 49 and first["366"]["inputs"]["frames_number"] == 49
    assert first["356"]["inputs"]["width"] == 544
    assert first["900"]["inputs"]["string_a"].endswith(m["scenes"][0]["prompt"])
    assert "Continue from the supplied frame" not in first["900"]["inputs"]["string_a"]
    assert "visible filming equipment" in first["373"]["inputs"]["text"]
    assert "401" not in first  # scene 1 is text-to-video
    assert second["401"]["class_type"] == "LoadImage"
    assert second["401"]["inputs"]["image"] == "start.jpg"
    assert second["377"]["inputs"]["video_latent"][0] == "357"
    assert "Continue from the supplied frame" in second["900"]["inputs"]["string_a"]


def test_director_manifest_validates_with_upstream_tool(tmp_path):
    import sys

    f = tmp_path / "m.json"
    f.write_text(json.dumps(to_director_manifest(default_manifest())))
    root = Path(__file__).resolve().parent.parent
    r = subprocess.run([sys.executable, str(root / "skills/video-director/scripts/direct.py"), "validate", str(f)], capture_output=True, text=True)
    assert r.returncode == 0 and '"valid": true' in r.stdout, r.stdout + r.stderr


def test_work_max_height_still_outputs_target_resolution(tmp_path, monkeypatch):
    monkeypatch.setenv("PREVIEW_WORK_MAX_HEIGHT", "480")
    m = normalize(SMALL)
    out = render_preview(m, tmp_path / "up.mp4", get_settings(), scale=1.0)
    # SMALL is 9:16, so target is 1080x1920 even though work size was 270x480
    r = subprocess.run([find_ffmpeg(), "-hide_banner", "-i", str(out)], capture_output=True, text=True)
    assert "1080x1920" in r.stderr
    assert abs(duration(out) - 4.0) < 0.2


def test_keepalive_pings_while_a_job_runs(monkeypatch, tmp_path):
    from webapp.jobs import Job, JobManager

    hits = []

    class Ping(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            hits.append(self.path)
            self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), Ping)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("KEEPALIVE_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("KEEPALIVE_INTERVAL_S", "1")
    s = get_settings()
    stop = threading.Event()
    jm = JobManager()
    t = threading.Thread(target=jm._keepalive, args=(s, stop, Job(id="k1", backend="vast", title="t")))
    t.start()
    time.sleep(2.5)
    stop.set()
    t.join(3)
    srv.shutdown()
    assert len(hits) >= 2 and hits[0] == "/healthz"


def test_lost_job_is_reported_instead_of_404():
    from webapp.main import app, jobs

    jobs.add_lost("lost123", "The web server restarted while this GPU job was running")
    j = TestClient(app).get("/api/jobs/lost123").json()
    assert j["state"] == "error" and "restarted" in j["error"]


def test_find_reusable_instance_prefers_running_with_port():
    running = {"id": 2, "label": "video-pipeline-keep", "actual_status": "running",
               "public_ipaddr": "1.2.3.4", "ports": {"8188/tcp": [{"HostIp": "0.0.0.0", "HostPort": "40123"}]}}
    booting = {"id": 3, "label": "video-pipeline-abc", "actual_status": "loading"}
    dead = {"id": 4, "label": "video-pipeline-old", "actual_status": "exited"}
    other = {"id": 5, "label": "something-else", "actual_status": "running",
             "public_ipaddr": "1.2.3.4", "ports": {"8188/tcp": [{"HostIp": "0.0.0.0", "HostPort": "1"}]}}
    assert vast.find_reusable_instance([dead, other, booting, running])["id"] == 2
    assert vast.find_reusable_instance([dead, booting])["id"] == 3
    assert vast.find_reusable_instance([dead, other]) is None
    assert vast.find_reusable_instance([]) is None


def test_create_instance_body_disables_watchdog_when_keeping(monkeypatch):
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("VAST_KEEP_INSTANCE", "1")
    c = vast.VastClient("k")
    seen = {}

    def fake(method, path, **kw):
        seen.update(method=method, path=path, body=kw["json"])
        return {"success": True, "new_contract": 88}

    c._call = fake
    assert c.create_instance(5, get_settings(), "video-pipeline-keep") == 88
    env = seen["body"]["env"]
    assert env["VP_KEEP_INSTANCE"] == "1" and env["VP_MAX_MINUTES"] == "0"
    assert seen["body"]["label"] == "video-pipeline-keep"


def _fake_comfy_clip(tmp_path):
    clip = tmp_path / "scene.mp4"
    subprocess.run([find_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=272x480:rate=24:duration=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-shortest", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip)], check=True)
    FakeComfy.clip, FakeComfy.submitted = clip.read_bytes(), []
    srv = HTTPServer(("127.0.0.1", 0), FakeComfy)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_keep_instance_reuses_warm_gpu_and_does_not_destroy(monkeypatch, tmp_path):
    srv = _fake_comfy_clip(tmp_path)
    port = str(srv.server_port)
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("VAST_KEEP_INSTANCE", "1")
    monkeypatch.setenv("PREVIEW_X264_PRESET", "ultrafast")
    created, destroyed, logs = [], [], []
    inst = {"id": 99, "label": "video-pipeline-keep", "actual_status": "running", "dph_total": 0.57,
            "public_ipaddr": "127.0.0.1", "ports": {"8188/tcp": [{"HostIp": "0.0.0.0", "HostPort": port}]}}

    class FakeVast:
        def __init__(self, *a, **k):
            pass

        def list_instances(self):
            return [inst]

        def instance(self, iid):
            return inst

        def create_instance(self, *a, **k):
            created.append(1)
            raise AssertionError("should reuse the warm instance, not rent")

        def search_offers(self, s):
            return [{"id": 1, "gpu_name": "A40", "gpu_ram": 48000, "dph_total": 0.4}]

        def destroy(self, iid):
            destroyed.append(iid)

    monkeypatch.setattr(vast, "VastClient", FakeVast)
    out = vast.run_vast(normalize(SMALL), tmp_path / "reuse.mp4", get_settings(), "job1",
                        lambda f, t: None, lambda: False, logs.append)
    srv.shutdown()
    assert abs(duration(out) - 4.0) < 0.2
    assert created == [] and destroyed == []
    assert any("reusing warm GPU instance 99" == m or m.startswith("reusing warm GPU instance 99") for m in logs)
    assert any("Keeping Vast instance 99" in m for m in logs)


def test_keep_instance_rents_new_and_does_not_destroy(monkeypatch, tmp_path):
    srv = _fake_comfy_clip(tmp_path)
    port = str(srv.server_port)
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("VAST_KEEP_INSTANCE", "1")
    monkeypatch.setenv("PREVIEW_X264_PRESET", "ultrafast")
    created, destroyed, logs = [], [], []
    inst = {"id": 77, "label": "video-pipeline-keep", "actual_status": "running", "dph_total": 0.4,
            "public_ipaddr": "127.0.0.1", "ports": {"8188/tcp": [{"HostIp": "0.0.0.0", "HostPort": port}]}}

    class FakeVast:
        def __init__(self, *a, **k):
            pass

        def list_instances(self):
            return []

        def instance(self, iid):
            return inst

        def create_instance(self, offer_id, s, label):
            created.append(label)
            return 77

        def search_offers(self, s):
            return [{"id": 1, "gpu_name": "A40", "gpu_ram": 48000, "dph_total": 0.4, "geolocation": "Frankfurt, DE"}]

        def destroy(self, iid):
            destroyed.append(iid)

    monkeypatch.setattr(vast, "VastClient", FakeVast)
    out = vast.run_vast(normalize(SMALL), tmp_path / "rent.mp4", get_settings(), "job2",
                        lambda f, t: None, lambda: False, logs.append)
    srv.shutdown()
    assert abs(duration(out) - 4.0) < 0.2
    assert created == ["video-pipeline-keep"] and destroyed == []
    assert "renting new instance" in logs
    assert any("Keeping Vast instance 77" in m for m in logs)
    assert any("no self-destruct watchdog" in m for m in logs)


def test_startup_cleanup_skipped_when_keeping_but_manual_cleanup_destroys(monkeypatch):
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("VAST_KEEP_INSTANCE", "1")
    monkeypatch.setenv("ADMIN_TOKEN", "secret")
    destroyed = []

    class FakeVast:
        def __init__(self, *a, **k):
            pass

        def list_instances(self):
            return [{"id": 42, "label": "video-pipeline-keep", "actual_status": "running", "dph_total": 0.5}]

        def destroy(self, iid):
            destroyed.append(iid)

        def credit(self):
            return 9.0

    monkeypatch.setattr("webapp.main.VastClient", FakeVast)
    from webapp import main as mainmod

    assert mainmod._destroy_orphans("startup") == []
    assert destroyed == []
    c = TestClient(mainmod.app)
    assert c.get("/api/config").json()["backends"]["vast"]["keep_instance"] is True
    assert c.get("/api/config").json()["backends"]["vast"]["mode"] == "reuse a kept Vast.ai GPU"
    assert c.post("/api/vast/cleanup").status_code == 403
    r = c.post("/api/vast/cleanup", headers={"X-Admin-Token": "secret"})
    assert r.status_code == 200 and r.json()["destroyed"] == [42]
    assert destroyed == [42]


def test_i2v_workflow_uses_same_gguf_models_as_t2v():
    from webapp.comfy import load_workflow
    from webapp.config import REPO_ROOT
    from webapp.chain import NEGATIVE_PROMPT

    t2v = load_workflow(REPO_ROOT / "webapp/workflows/ltx25_t2v_gguf.api.json")
    i2v = load_workflow(REPO_ROOT / "webapp/workflows/ltx25_i2v_gguf.api.json")
    for nid in ("384", "385", "386", "387", "371"):
        assert i2v[nid]["inputs"] == t2v[nid]["inputs"]
    assert i2v["401"]["class_type"] == "LoadImage"
    assert i2v["357"]["class_type"] == "LTXVImgToVideoInplace"
    assert i2v["377"]["inputs"]["video_latent"][0] == "357"
    assert i2v["340"]["inputs"]["video_latent"][0] == "349"
    assert "people" not in NEGATIVE_PROMPT and "visible filming equipment" in NEGATIVE_PROMPT
    for nid, node in i2v.items():
        for val in node["inputs"].values():
            if isinstance(val, list) and len(val) == 2 and isinstance(val[0], str):
                assert val[0] in i2v, f"{nid} links to missing {val[0]}"


def test_independent_t2v_flag_skips_chaining(monkeypatch, tmp_path):
    srv = _fake_comfy_clip(tmp_path)
    monkeypatch.setenv("COMFYUI_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("VAST_SCENE_CHAIN", "0")
    monkeypatch.setenv("PREVIEW_X264_PRESET", "ultrafast")
    FakeComfy.submitted = []
    out = vast.run_vast(normalize(SMALL), tmp_path / "indep.mp4", get_settings(), "t0",
                        lambda f, t: None, lambda: False, lambda t: None)
    srv.shutdown()
    assert abs(duration(out) - 4.0) < 0.2
    assert len(FakeComfy.submitted) == 2
    assert all("401" not in wf for wf in FakeComfy.submitted)


def test_extract_last_frame_writes_jpeg(tmp_path):
    from webapp.assemble import extract_last_frame
    from PIL import Image

    clip = tmp_path / "c.mp4"
    subprocess.run([find_ffmpeg(), "-y", "-loglevel", "error", "-f", "lavfi",
                    "-i", "testsrc=size=320x240:rate=24:duration=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)], check=True)
    dest = extract_last_frame(find_ffmpeg(), clip, tmp_path / "last.jpg", 1080, 1920)
    with Image.open(dest) as im:
        assert im.size == (1080, 1920) and im.format == "JPEG"


def test_config_reports_scene_chain_on_by_default():
    from webapp.main import app

    cfg = TestClient(app).get("/api/config").json()
    assert cfg["backends"]["vast"]["scene_chain"] is True


def test_automatic_storyboard_shares_boundary_and_preserves_scene_changes(tmp_path, monkeypatch):
    from webapp import storyboard

    class Comfy:
        def __init__(self):
            self.graphs = []

        def submit(self, graph):
            self.graphs.append(graph)
            return str(len(self.graphs))

        def wait(self, job, timeout, cancelled):
            return job

        def download_video(self, job, directory):
            return directory / "shot.mp4"

        def upload_image(self, frame, name):
            return name

    monkeypatch.setattr(storyboard, "extract_last_frame", lambda ffmpeg, src, dst, *args: dst)
    root = Path(__file__).resolve().parent.parent
    s = get_settings()
    base = json.loads((root / s.comfy_workflow).read_text())
    i2v = json.loads((root / s.comfy_i2v_workflow).read_text())
    manifest = load_and_normalize("Scene 1 (0-6s): A bottle stands on a shelf.\nScene 2 (6-12s): Rotate the bottle.\nScene 3 (12-18s): A fox crosses a field.")
    manifest["scenes"][2]["continue_previous"] = False
    comfy = Comfy()
    frames = storyboard.render_storyboard(comfy, base, i2v, manifest["scenes"], manifest["brief"],
                                          "ffmpeg", tmp_path, "test", 544, 960, 5, lambda: False, lambda *_: None)
    assert len(comfy.graphs) == 5
    assert frames[0][1] == frames[1][0]
    assert frames[1][1] != frames[2][0]
    assert ["401" in graph for graph in comfy.graphs] == [False, True, True, False, True]
    assert all(graph["356"]["inputs"]["length"] == 9 for graph in comfy.graphs)
