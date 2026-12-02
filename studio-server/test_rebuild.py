"""«Разбор → Сборка»: plan, cost, a full dry run through the fal t2v process, and the studio routes (no network, no spend)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import subprocess
import threading
from pathlib import Path

import httpx
import pytest

import fal_backend
import main
import media_store
import rebuild

POD_DIR = Path(__file__).resolve().parent / "pod"


# ---- plan -----------------------------------------------------------------------------------

@pytest.mark.parametrize("request_text,caption", [
    ("tiny cafe", "TINY CAFE"),
    ("маленькая ванная комната", "TINY BATHROOM"),
    ("кухня в хрущёвке", "KITCHEN"),
    ("small bedroom", "TINY BEDROOM"),
])
def test_plan_matches_room_and_keeps_one_camera(request_text, caption, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    plan = rebuild.make_plan(request_text)
    assert plan["caption"] == caption
    assert len(plan["stills"]) == rebuild.N_STILLS and len(plan["clips"]) == rebuild.N_CLIPS
    assert plan["stills"][0].startswith("Photorealistic vertical 9:16")
    for still in plan["stills"][1:]:
        assert still.startswith("Edit this photo.") and "same camera position" in still
    for text in plan["stills"] + plan["clips"]:
        assert "No people" in text
    assert all(c.startswith("Locked-off static camera") for c in plan["clips"][:4])
    # the furnishing clip is the piece-by-piece "pop in one after another" stage
    assert "one after another" in plan["clips"][3]


def test_unknown_room_uses_the_request_as_subject(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    plan = rebuild.make_plan("старый гараж")
    assert "старый гараж" in plan["stills"][0]
    assert plan["caption"] == "СТАРЫЙ ГАРАЖ"
    assert plan["source"] == "template"


def test_uploaded_photo_becomes_the_first_edit():
    plan = rebuild.make_plan("tiny cafe", photo=True, use_llm=False)
    assert plan["stills"][0].startswith("Edit this photo into a shabby")


def test_llm_fields_are_validated(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "YOUR_LLM_API_KEY")
    good = {k: f"{k} text" for k in rebuild.FIELDS}
    good["caption"] = "tiny barn"

    class Resp:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "Here: " + json.dumps(self.payload)}}]}

    class Client:
        payload = good

        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, *a, **k):
            return Resp(Client.payload)

    monkeypatch.setattr(rebuild.httpx, "Client", Client)
    fields = rebuild.llm_fields("barn", rebuild.template_fields("barn"))
    assert fields and fields["caption"] == "TINY BARN"
    Client.payload = {**good, "c4": ""}
    assert rebuild.llm_fields("barn", rebuild.template_fields("barn")) is None


# ---- cost -----------------------------------------------------------------------------------

def _clear_cost_env(monkeypatch):
    for name in ("REBUILD_CLIP_MODEL", "REBUILD_GROK_RESOLUTION", "REBUILD_CLIP_SECONDS", "REBUILD_REVEAL", "XAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)


def test_default_cost_is_grok_480p_about_a_dollar_and_a_half(monkeypatch):
    _clear_cost_env(monkeypatch)
    est = rebuild.estimate_cost()
    assert est["clipSeconds"] == [3, 3, 3, 4, 3]
    assert "Grok Imagine Video 1.5 FLF 480p (fal)" == est["clipModel"]
    # 0.02 + 5 x 0.022 stills, 16 s x 0.08 + 10 input images x 0.01
    assert est["total"] == pytest.approx(0.13 + 1.28 + 0.10, abs=0.001)
    assert est["total"] <= rebuild.max_usd()


def test_wan_and_xai_costs(monkeypatch):
    _clear_cost_env(monkeypatch)
    monkeypatch.setenv("REBUILD_CLIP_MODEL", "wan")
    assert rebuild.estimate_cost()["total"] == pytest.approx(0.13 + 0.50, abs=0.001)
    monkeypatch.delenv("REBUILD_CLIP_MODEL")
    monkeypatch.setenv("XAI_API_KEY", "YOUR_XAI_API_KEY")
    est = rebuild.estimate_cost()
    assert rebuild.grok_resolution() == "720p" and "(xAI)" in est["clipModel"]
    assert est["total"] == pytest.approx(0.13 + 16 * 0.08, abs=0.001)


# ---- dry run ---------------------------------------------------------------------------------

def _samples(folder: Path) -> dict[str, bytes]:
    folder.mkdir(parents=True, exist_ok=True)
    jpg, clip, wan = folder / "still.jpg", folder / "clip.mp4", folder / "wan.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:s=768x1344",
                    "-frames:v", "1", str(jpg)], check=True)
    # Grok clips carry sound (480p, 24 fps); Wan clips are silent.
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=480x848:r=24:d=3",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3", "-shortest",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(clip)], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=720x1280:r=16:d=5",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(wan)], check=True)
    return {"jpg": jpg.read_bytes(), "clip": clip.read_bytes(), "wan": wan.read_bytes()}


class FakeFal:
    def __init__(self, samples):
        self.samples = samples
        self.requests: list[tuple[str, dict]] = []
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://queue.fal.run/"):
            assert request.headers.get("authorization", "").startswith("Key ")
        else:
            assert "authorization" not in request.headers
        if request.method == "POST" and url.startswith("https://queue.fal.run/"):
            endpoint = url[len("https://queue.fal.run/"):]
            with self.lock:
                rid = f"r{len(self.requests)}"
                self.requests.append((endpoint, json.loads(request.content)))
            base = f"https://queue.fal.run/x/requests/{rid}"
            return httpx.Response(200, json={"request_id": rid, "status_url": base + "/status",
                                             "response_url": base, "cancel_url": base + "/cancel"})
        if url.endswith("/status"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        if "/requests/" in url:
            rid = url.rsplit("/", 1)[1]
            endpoint = self.requests[int(rid[1:])][0]
            if endpoint.startswith("xai/grok-imagine-image"):
                return httpx.Response(200, json={"images": [{"url": f"https://cdn.fake/{rid}.jpg"}]})
            kind = "wan" if endpoint == rebuild.WAN_TURBO else "clip"
            return httpx.Response(200, json={"video": {"url": f"https://cdn.fake/{rid}-{kind}.mp4"}})
        if url.startswith("https://cdn.fake/"):
            if url.endswith(".jpg"):
                return httpx.Response(200, content=self.samples["jpg"])
            return httpx.Response(200, content=self.samples["wan" if url.endswith("-wan.mp4") else "clip"])
        return httpx.Response(404)


def _load_isolated_t2v(root: Path, monkeypatch):
    monkeypatch.setenv("T2V_ROOT", str(root))
    monkeypatch.setenv("T2V_PUBLIC_BASE", "http://127.0.0.1:1")
    monkeypatch.syspath_prepend(str(POD_DIR))
    spec = importlib.util.spec_from_file_location("t2v_rebuild_test", POD_DIR / "t2v.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize("model", ["grok", "wan"])
def test_dry_run_rebuild_job(tmp_path, monkeypatch, model):
    _clear_cost_env(monkeypatch)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("REBUILD_MUSIC_URL", raising=False)
    monkeypatch.setenv("FAL_KEY", "test-key-abcd")
    if model == "wan":
        monkeypatch.setenv("REBUILD_CLIP_MODEL", "wan")
    fake = FakeFal(_samples(tmp_path / "samples"))
    client = fal_backend.FalClient(transport=httpx.MockTransport(fake), sleep=lambda s: None)
    t2v = _load_isolated_t2v(tmp_path / "work", monkeypatch)
    fal_backend.patch(t2v, tmp_path / "work", client=client)
    assert t2v.normalize_mode("rebuild") == "rebuild" and t2v.normalize_mode("Разбор-Сборка") == "rebuild"
    job = {"id": f"rb-{model}", "prompt": "tiny cafe", "seconds": 25, "mode": "rebuild", "status": "queued"}
    t2v._run_job_bg(job)
    rec = t2v._load_job(job["id"])
    assert rec["state"] == "done", rec.get("error")
    endpoints = [e for e, _ in fake.requests]
    assert endpoints.count(rebuild.GROK_IMAGE) == 1
    assert endpoints.count(rebuild.GROK_EDIT) == 5
    edits = [b for e, b in fake.requests if e == rebuild.GROK_EDIT]
    assert all(b["image_urls"][0].startswith("data:image/jpeg") for b in edits)
    clip_ep = rebuild.WAN_TURBO if model == "wan" else rebuild.GROK_VIDEO
    clips = [b for e, b in fake.requests if e == clip_ep]
    assert len(clips) == 5
    assert all(b["end_image_url"].startswith("data:image/") for b in clips)
    if model == "grok":
        assert [b["duration"] for b in clips] == [3, 3, 3, 4, 3] and all(b["resolution"] == "480p" for b in clips)
    work = tmp_path / "work" / "out" / job["id"]
    final = work / "final.mp4"
    assert final.is_file()
    info = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(final)], capture_output=True, text=True).stderr
    assert "720x1280" in info and "Audio:" in info
    dur = fal_backend.probe_duration(final)
    clip_len = 5 * 5 if model == "wan" else 5 * 3
    assert abs(dur - (1.5 + 1.5 + clip_len + 3.0 + 1.5)) < 1.5
    status = t2v.status_payload(rec)
    assert status["mode"] == "rebuild"
    assert len(status["stillUrls"]) == 6 and status["stillUrls"][0].endswith(f"/media/{job['id']}/still-1.jpg")
    assert len(status["partUrls"]) == 5
    assert rec["rebuildCostUsd"] == pytest.approx(0.13 + (0.50 if model == "wan" else 16 * 0.08 + 0.10), abs=0.001)
    assert (work / "still-6.jpg").is_file() and (work / "first_frame.png").is_file()
    assert (work / "rebuild_plan.json").is_file()


def test_rebuild_without_fal_runner_fails_cleanly(tmp_path, monkeypatch):
    t2v = _load_isolated_t2v(tmp_path / "work", monkeypatch)
    job = {"id": "rb-gpu", "prompt": "tiny cafe", "seconds": 25, "mode": "rebuild", "status": "queued"}
    t2v._run_job_bg(job)
    rec = t2v._load_job("rb-gpu")
    assert rec["state"] == "error" and "fal" in rec.get("error", "")


def test_estimate_over_limit_refuses(tmp_path, monkeypatch):
    _clear_cost_env(monkeypatch)
    monkeypatch.setenv("REBUILD_MAX_USD", "0.5")
    t2v = _load_isolated_t2v(tmp_path / "work", monkeypatch)
    with pytest.raises(RuntimeError, match="REBUILD_MAX_USD"):
        rebuild.run_job(t2v, object(), {"id": "rb-x", "prompt": "tiny cafe"})


# ---- studio routes ---------------------------------------------------------------------------

def test_status_rewrites_still_urls(monkeypatch):
    monkeypatch.setattr(main, "_load_video", lambda uid, jid: {"id": jid, "mode": "rebuild", "state": "image", "url": None})

    async def fake_pod(method, path, **kw):
        return httpx.Response(200, json={"state": "image", "mode": "rebuild", "partUrls": [],
                                         "stillUrls": ["http://127.0.0.1:19124/media/x/still-1.jpg",
                                                       "http://127.0.0.1:19124/media/x/still-2.jpg"]})

    monkeypatch.setattr(main, "pod_request", fake_pod)
    monkeypatch.setattr(main, "_update_video_from_status", lambda jid, st: None)
    out = asyncio.run(main.status_for(1, "fal-x"))
    assert out["stillUrls"] == ["/api/media/fal-x/still/1", "/api/media/fal-x/still/2"]


def test_storage_names_for_stills():
    assert media_store.remote_name("still-3") == "still-3.jpg"
    assert media_store.r2_key("fal-x", "still-1").endswith("fal-x/still-1.jpg")
    assert media_store.remote_name("still-10") is None


def test_rebuild_generate_goes_to_fal_with_fixed_seconds(monkeypatch):
    sent = {}
    monkeypatch.setattr(fal_backend, "forced", lambda: False)
    monkeypatch.setattr(main, "fal_ready", lambda: False)
    res = asyncio.run(main._generate_impl(1, {"prompt": "tiny cafe", "mode": "rebuild", "seconds": 5}))
    assert res.status_code == 503 and "Разбор" in res.body.decode()
