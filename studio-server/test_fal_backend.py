"""fal overflow: routing, backend choice, refunds, and a full dry run of the patched pod pipeline (no network, no spend)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

import fal_backend
import main

POD_DIR = Path(__file__).resolve().parent / "pod"


# ---- routing / config --------------------------------------------------------

def test_failed_fal_status_stops_without_waiting_out_the_timeout(monkeypatch):
    monkeypatch.setenv("FAL_KEY", "test-key-abcd")
    seen = {"status": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={
                "request_id": "r1",
                "status_url": "https://queue.fal.run/status",
                "response_url": "https://queue.fal.run/response",
                "cancel_url": "https://queue.fal.run/cancel",
            })
        seen["status"] += 1
        return httpx.Response(200, json={"status": "FAILED", "error": "bad prompt"})

    client = fal_backend.FalClient(transport=httpx.MockTransport(handler), sleep=lambda _s: None)
    with pytest.raises(fal_backend.FalError, match="failed"):
        client.run("fal-ai/demo", {"prompt": "x"}, timeout=900, poll=2)
    assert seen["status"] == 1


def test_unfinished_rife_is_not_ready_to_stitch():
    from concurrent.futures import Future
    failed = Future()
    failed.set_result(False)
    hanging = Future()
    done = Future()
    done.set_result(True)
    assert fal_backend.rife_parts_ready([]) is True
    assert fal_backend.rife_parts_ready([done]) is True
    assert fal_backend.rife_parts_ready([done, failed]) is False
    assert fal_backend.rife_parts_ready([hanging]) is False


def test_disabled_without_key(monkeypatch):
    monkeypatch.delenv("FAL_KEY", raising=False)
    assert not fal_backend.enabled()
    monkeypatch.setenv("FAL_KEY", "test-key-abcd")
    assert fal_backend.enabled()
    assert fal_backend.key_hint() == "…abcd"
    monkeypatch.setenv("VIDEO_BACKEND_FALLBACK", "off")
    assert not fal_backend.enabled()
    monkeypatch.setenv("VIDEO_BACKEND_FALLBACK", "fal")
    assert fal_backend.enabled()


def test_health_never_shows_the_key(monkeypatch):
    monkeypatch.setenv("FAL_KEY", "secret-value-wxyz")
    info = fal_backend.health_info()
    assert "secret-value" not in json.dumps(info)


def test_route_strips_prefix():
    assert fal_backend.route("/status/fal-20261202-1-abc") == (True, "/status/20261202-1-abc")
    assert fal_backend.route("/media/fal-x1/part-2.mp4") == (True, "/media/x1/part-2.mp4")
    assert fal_backend.route("/videos/fal-x1") == (True, "/videos/x1")
    assert fal_backend.route("/status/20261202-1-abc") == (False, "/status/20261202-1-abc")
    assert fal_backend.route("/generate") == (False, "/generate")
    assert fal_backend.studio_id("abc") == "fal-abc"
    assert fal_backend.local_id("fal-abc") == "abc"


def test_pod_media_url_for_fal_job(monkeypatch):
    monkeypatch.setenv("FAL_POD_PORT", "19999")
    url = asyncio.run(main._pod_media_url("/media/fal-job1/video.mp4"))
    assert url == "http://127.0.0.1:19999/media/job1/video.mp4"


def test_cost_estimate():
    assert fal_backend.estimate_video_cost(40, "video", "720p") == pytest.approx(0.80 + 0.023 + 0.08, abs=0.01)
    assert fal_backend.estimate_video_cost(45, "transform", "720p") < 1.3


# ---- backend choice in _generate_impl -----------------------------------------

class _Conn:
    """Tiny stand-in for the psycopg connection used by _generate_impl."""

    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return self

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), params))
        self._sql = sql

    def fetchone(self):
        if "FOR UPDATE" in self._sql and "users" in self._sql:
            return (10, "buyer@example.com")
        return None

    def fetchall(self):
        return []


def _setup_generate(monkeypatch, *, wake, busy=False, fal=True):
    calls = {"fal": [], "pod": [], "sql": []}
    if fal:
        monkeypatch.setenv("FAL_KEY", "test-key-abcd")
    else:
        monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.delenv("VIDEO_BACKEND", raising=False)
    monkeypatch.delenv("VIDEO_BACKEND_FALLBACK", raising=False)
    monkeypatch.setattr(fal_backend, "running", lambda: True)
    monkeypatch.setattr(main, "gpu_autosleep_enabled", lambda: True)
    monkeypatch.setattr(main, "_generate_block", lambda uid, seconds: None)
    monkeypatch.setattr(main.gpu, "wake", wake)
    monkeypatch.setattr(main, "_gpu_busy", lambda: busy)
    monkeypatch.setattr(main, "connect", lambda **kw: _Conn(calls["sql"]))
    monkeypatch.setattr(main, "fetch_user", lambda uid: {"credits": 2, "email": "buyer@example.com"})

    async def fake_fal(method, path, **kw):
        calls["fal"].append((method, path, kw.get("json")))
        return httpx.Response(202, json={"id": "20261202-170000-abc123", "reused": False})

    async def fake_pod(method, path, **kw):
        calls["pod"].append((method, path, kw.get("json")))
        return httpx.Response(202, json={"id": "20261202-170000-pod999", "reused": False})

    monkeypatch.setattr(main, "fal_request", fake_fal)
    monkeypatch.setattr(main, "pod_request", fake_pod)
    return calls


def test_no_gpu_goes_to_fal(monkeypatch):
    async def wake():
        raise main.GpuError("No GPU available: NVIDIA GeForce RTX 4090: no instances")

    calls = _setup_generate(monkeypatch, wake=wake)
    out = asyncio.run(main._generate_impl(1, {"prompt": "abandoned diner", "seconds": 40, "secondsLocked": True}))
    assert out["id"] == "fal-20261202-170000-abc123"
    assert out["backend"] == "fal"
    assert calls["pod"] == [] and calls["fal"][0][1] == "/generate"
    debit = [p for sql, p in calls["sql"] if sql.startswith("UPDATE users SET credits = credits -")]
    assert debit == [(8, 1)]  # 40 s = 8 credits, charged once


def test_no_gpu_and_no_key_keeps_old_error(monkeypatch):
    async def wake():
        raise main.GpuError("No GPU available")

    calls = _setup_generate(monkeypatch, wake=wake, fal=False)
    out = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 5}))
    assert out.status_code == 503
    assert "нет свободной видеокарты" in json.loads(out.body)["message"]
    assert calls["fal"] == [] and calls["sql"] == []  # nothing charged


def test_fal_paused_after_auth_error_keeps_old_error(monkeypatch):
    async def wake():
        raise main.GpuError("No GPU available")

    calls = _setup_generate(monkeypatch, wake=wake)
    fal_backend.block("fal 403: Exhausted balance")
    try:
        out = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 5}))
        assert out.status_code == 503
        assert calls["fal"] == []
    finally:
        fal_backend._health["blocked_until"] = 0.0


def test_ready_gpu_stays_on_gpu(monkeypatch):
    async def wake():
        return {"state": "ready"}

    calls = _setup_generate(monkeypatch, wake=wake)
    out = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 10}))
    assert out["id"] == "20261202-170000-pod999" and out["backend"] == "gpu"
    assert calls["fal"] == []


def test_busy_gpu_overflows_to_fal(monkeypatch):
    async def wake():
        return {"state": "ready"}

    calls = _setup_generate(monkeypatch, wake=wake, busy=True)
    out = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 10}))
    assert out["backend"] == "fal" and calls["pod"] == []
    monkeypatch.setenv("FAL_WHEN_GPU_BUSY", "0")
    calls2 = _setup_generate(monkeypatch, wake=wake, busy=True)
    out2 = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 10}))
    assert out2["backend"] == "gpu" and calls2["fal"] == []


def test_pod_timeout_does_not_start_a_second_job(monkeypatch):
    async def wake():
        return {"state": "ready"}

    calls = _setup_generate(monkeypatch, wake=wake)

    async def pod_times_out(method, path, **kw):
        calls["pod"].append((method, path))
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(main, "pod_request", pod_times_out)
    with pytest.raises(main.HTTPException) as exc:
        asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 10}))
    assert exc.value.status_code == 502
    assert calls["fal"] == []
    refunds = [params for _sql, params in calls["sql"] if params and "generate_refund" in params]
    assert refunds


def test_connect_timeout_and_asleep_pod_still_use_fal(monkeypatch):
    async def wake():
        return {"state": "ready"}

    for exc in (httpx.ConnectTimeout("connect"), main.PodAsleep("asleep"), httpx.PoolTimeout("pool")):
        calls = _setup_generate(monkeypatch, wake=wake)

        async def pod_down(method, path, **kw):
            calls["pod"].append((method, path))
            raise exc

        monkeypatch.setattr(main, "pod_request", pod_down)
        out = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 10}))
        assert out["backend"] == "fal", exc
        assert calls["fal"]


def test_pod_connect_failure_still_uses_fal(monkeypatch):
    async def wake():
        return {"state": "ready"}

    calls = _setup_generate(monkeypatch, wake=wake)

    async def pod_down(method, path, **kw):
        calls["pod"].append((method, path))
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(main, "pod_request", pod_down)
    out = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 10}))
    assert out["backend"] == "fal"
    assert calls["fal"]


def test_video_backend_fal_skips_the_gpu(monkeypatch):
    woke = {"n": 0}

    async def wake():
        woke["n"] += 1
        return {"state": "ready"}

    calls = _setup_generate(monkeypatch, wake=wake)
    monkeypatch.setenv("VIDEO_BACKEND", "fal")

    async def pod_should_not_run(method, path, **kw):
        raise AssertionError("RunPod was called")

    monkeypatch.setattr(main, "pod_request", pod_should_not_run)
    out = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 10}))
    assert out["backend"] == "fal" and out["id"].startswith("fal-")
    assert woke["n"] == 0 and calls["pod"] == [] and calls["fal"]
    health = asyncio.run(main.health())
    assert health["gpu"] == "disabled" and health["videoBackend"] == "fal" and health["gpuAutosleep"] is False
    monkeypatch.setattr(main, "require_user", lambda request: 1)
    assert asyncio.run(main.api_gpu_wake(None))["gpu"] == "disabled"
    assert woke["n"] == 0

    async def enhance():
        return await main._enhance_impl(1, "fal-job", {"upscale": True, "interpolate": True})

    monkeypatch.setattr(main, "_load_video", lambda uid, jid: {"id": jid, "state": "done", "url": "/x", "seconds": 10})
    with pytest.raises(main.HTTPException) as exc:
        asyncio.run(enhance())
    assert exc.value.status_code == 409

    async def enhance_gpu():
        return await main._enhance_impl(1, "pod-job", {"upscale": True, "interpolate": True})

    with pytest.raises(main.HTTPException) as gpu_exc:
        asyncio.run(enhance_gpu())
    assert gpu_exc.value.status_code == 409
    assert woke["n"] == 0


def test_waking_gpu_still_waits(monkeypatch):
    async def wake():
        return {"state": "starting", "etaSeconds": 200}

    calls = _setup_generate(monkeypatch, wake=wake)
    out = asyncio.run(main._generate_impl(1, {"prompt": "x", "seconds": 10}))
    assert out.status_code == 202
    assert calls["fal"] == [] and calls["pod"] == []


def test_wake_route_reports_fal_ready(monkeypatch):
    async def wake():
        raise main.GpuError("No GPU available")

    monkeypatch.setenv("FAL_KEY", "test-key-abcd")
    monkeypatch.setattr(fal_backend, "running", lambda: True)
    monkeypatch.setattr(main, "require_user", lambda request: 1)
    monkeypatch.setattr(main, "_generate_block", lambda uid, seconds: None)
    monkeypatch.setattr(main.gpu, "wake", wake)
    out = asyncio.run(main.api_gpu_wake(None))
    assert out == {"enabled": True, "state": "ready", "backend": "fal"}


# ---- dry run of the patched pod pipeline --------------------------------------

def _make_samples(folder: Path) -> dict[str, bytes]:
    folder.mkdir(parents=True, exist_ok=True)
    png = folder / "still.png"
    clip = folder / "clip.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=gray:s=720x1280",
                    "-frames:v", "1", str(png)], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=720x1280:r=16:d=5",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(clip)], check=True)
    rife = folder / "rife.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=s=720x1280:r=32:d=5",
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(rife)], check=True)
    return {"png": png.read_bytes(), "clip": clip.read_bytes(), "rife": rife.read_bytes()}


class FakeFal:
    def __init__(self, samples):
        self.samples = samples
        self.requests: list[tuple[str, dict]] = []
        self.lock = threading.Lock()
        self.status_hits = 0
        self.busy_once = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://queue.fal.run/"):
            assert request.headers.get("authorization", "").startswith("Key ")
        else:
            assert "authorization" not in request.headers  # the key never goes to the CDN
        if request.method == "POST" and url.startswith("https://queue.fal.run/"):
            if self.busy_once:  # first submit hits the concurrency limit
                self.busy_once = False
                return httpx.Response(429, json={"detail": "concurrency limit"})
            endpoint = url[len("https://queue.fal.run/"):]
            body = json.loads(request.content)
            with self.lock:
                rid = f"r{len(self.requests)}"
                self.requests.append((endpoint, body))
            base = f"https://queue.fal.run/fal-ai/x/requests/{rid}"
            return httpx.Response(200, json={"request_id": rid, "status_url": base + "/status",
                                             "response_url": base, "cancel_url": base + "/cancel"})
        if "/requests/" in url and url.endswith("/status"):
            return httpx.Response(200, json={"status": "COMPLETED"})
        if "/requests/" in url and request.method == "GET":
            rid = url.rsplit("/", 1)[1]
            endpoint = self.requests[int(rid[1:])][0]
            if endpoint.startswith("fal-ai/flux"):
                return httpx.Response(200, json={"images": [{"url": f"https://cdn.fake/{rid}.png"}], "seed": 1})
            if endpoint == fal_backend.RIFE:
                return httpx.Response(200, json={"video": {"url": f"https://cdn.fake/{rid}-rife.mp4"}})
            return httpx.Response(200, json={"video": {"url": f"https://cdn.fake/{rid}.mp4"}, "seed": 1})
        if url.startswith("https://cdn.fake/"):
            if url.endswith(".png"):
                return httpx.Response(200, content=self.samples["png"])
            if url.endswith("-rife.mp4"):
                return httpx.Response(200, content=self.samples["rife"])
            return httpx.Response(200, content=self.samples["clip"])
        return httpx.Response(404)


def _load_isolated_t2v(root: Path, monkeypatch):
    monkeypatch.setenv("T2V_ROOT", str(root))
    monkeypatch.setenv("T2V_PUBLIC_BASE", "http://127.0.0.1:1")
    monkeypatch.syspath_prepend(str(POD_DIR))
    spec = importlib.util.spec_from_file_location("t2v_fal_test", POD_DIR / "t2v.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
@pytest.mark.parametrize("mode,seconds", [("transform", 10), ("video", 15)])
def test_dry_run_pipeline(tmp_path, monkeypatch, mode, seconds):
    monkeypatch.setenv("FAL_KEY", "test-key-abcd")
    monkeypatch.setenv("FAL_RIFE", "1")
    samples = _make_samples(tmp_path / "samples")
    fake = FakeFal(samples)
    client = fal_backend.FalClient(transport=httpx.MockTransport(fake), sleep=lambda s: None)
    t2v = _load_isolated_t2v(tmp_path / "work", monkeypatch)
    fal_backend.patch(t2v, tmp_path / "work", client=client)
    job_id = f"test-{mode}"
    prompt = ("заброшенная кухня → уютная современная кухня" if mode == "transform"
              else "abandoned diner restored step by step, fixed corner camera")
    res = t2v.run_pipeline(prompt=prompt, seconds=seconds, job_id=job_id, mode=mode)
    assert res["status"] == "done", res.get("error")
    n = t2v.clips_for_seconds(seconds)
    endpoints = [e for e, _ in fake.requests]
    assert endpoints.count(fal_backend.WAN_TURBO) == n
    assert endpoints.count(fal_backend.RIFE) == n
    wan = [b for e, b in fake.requests if e == fal_backend.WAN_TURBO]
    assert all(b["image_url"].startswith("data:image/") for b in wan)
    assert all(b["resolution"] == "720p" for b in wan)
    if mode == "transform":
        # «было → стало»: every clip is first+last frame, stills are i2i from the before frame.
        assert all(b.get("end_image_url", "").startswith("data:image/") for b in wan)
        assert endpoints.count(fal_backend.FLUX_T2I) == 1
        assert endpoints.count(fal_backend.FLUX_I2I) == n
        strengths = [b["strength"] for e, b in fake.requests if e == fal_backend.FLUX_I2I]
        assert strengths == [max(0.3, min(0.95, t2v.i2i_denoise_for_stage(i, n))) for i in range(1, n + 1)]
    else:
        assert all("end_image_url" not in b for b in wan)
        assert endpoints.count(fal_backend.FLUX_T2I) == 1
    final = tmp_path / "work" / "out" / job_id / "final.mp4"
    assert final.is_file()
    info = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(final)], capture_output=True, text=True).stderr
    assert " 32 fps" in info  # stitched from the RIFE parts
    dur = fal_backend.probe_duration(final)
    assert abs(dur - 5 * n) < 1.0
    status = t2v.status_payload(t2v._load_job(job_id))
    assert status["state"] == "done" and status["backend"] == "fal"
    assert len(status["partUrls"]) == n
    assert status["falCostUsd"] > 0


# ---- lost / failed fal jobs give the credits back --------------------------------

def _status_setup(monkeypatch, job_id, code, body, state="video"):
    lost, refunds, updates = [], [], []
    monkeypatch.setattr(main, "_load_video", lambda uid, jid: {"id": jid, "mode": "video", "state": state, "url": None})

    async def fake_pod(method, path, **kw):
        return httpx.Response(code, json=body)

    monkeypatch.setattr(main, "pod_request", fake_pod)
    monkeypatch.setattr(main, "_fal_job_lost", lambda jid: lost.append(jid) or {"state": "error", "message": main.FAL_LOST_MESSAGE})
    monkeypatch.setattr(main, "_refund_fal_job", lambda jid: refunds.append(jid) or 0)
    monkeypatch.setattr(main, "_update_video_from_status", lambda jid, st: updates.append((jid, st.get("state"))))
    return lost, refunds, updates


def test_lost_fal_job_is_closed_and_refunded(monkeypatch):
    lost, refunds, _ = _status_setup(monkeypatch, "fal-x", 404, {"state": "error"})
    out = asyncio.run(main.status_for(1, "fal-x"))
    assert out["state"] == "error" and lost == ["fal-x"]


def test_lost_pod_job_is_not_refunded(monkeypatch):
    lost, refunds, _ = _status_setup(monkeypatch, "pod-x", 404, {"state": "error"})
    with pytest.raises(main.HTTPException):
        asyncio.run(main.status_for(1, "pod-x"))
    assert lost == [] and refunds == []


def test_failed_fal_job_is_refunded(monkeypatch):
    lost, refunds, updates = _status_setup(monkeypatch, "fal-y", 200, {"state": "error", "message": "Ошибка: fal 422"})
    out = asyncio.run(main.status_for(1, "fal-y"))
    assert out["state"] == "error" and refunds == ["fal-y"] and ("fal-y", "error") in updates


def test_fal_cost_goes_to_compute_cost(monkeypatch):
    log = []
    monkeypatch.setattr(main, "connect", lambda **kw: _Conn(log))
    main._update_video_from_status("fal-z", {"state": "done", "backend": "fal", "falCostUsd": 1.05, "elapsed_s": 600})
    update = [p for sql, p in log if sql.startswith("UPDATE videos SET state")][0]
    assert update[4] is None and update[5] == 1.05  # no GPU seconds, fal spend as the cost
