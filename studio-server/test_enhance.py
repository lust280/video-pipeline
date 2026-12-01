import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

import main


def run(coro):
    return asyncio.run(coro)


class Cursor:
    def __init__(self, state):
        self.state = state
        self.row = None
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        text = " ".join(sql.split())
        params = params or ()
        self.row = None
        self.rows = []
        state = self.state
        if "SELECT id, email, name, picture, credits" in text:
            self.row = (params[0], state["email"], "N", None, state["credits"])
        elif "SELECT credits, email FROM users" in text:
            self.row = (state["credits"], state["email"])
        elif "SELECT delta, reason FROM credit_ledger" in text:
            self.rows = list(state["ledger"])
        elif "UPDATE users SET credits = credits -" in text:
            state["credits"] -= int(params[0])
        elif "UPDATE users SET credits = credits +" in text:
            state["credits"] += int(params[0])
        elif "INSERT INTO credit_ledger" in text:
            state["ledger"].append((int(params[1]), params[2]))
        elif "INSERT INTO videos" in text:
            video = {
                "id": params[0],
                "prompt": params[2],
                "seconds": params[3],
                "mode": "enhance",
                "state": "queued",
                "url": None,
                "source_id": params[5],
                "credits_charged": params[6],
            }
            state["videos"][params[0]] = video
        elif "SELECT credits_charged FROM videos" in text:
            video = state["videos"].get(params[0])
            self.row = (video["credits_charged"],) if video else None
        elif "UPDATE videos" in text and "credits_charged = 0" in text:
            video = state["videos"].get(params[1])
            if video:
                video["state"] = "failed"
                video["credits_charged"] = 0
        else:
            raise AssertionError(text)

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class Conn:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return Cursor(self.state)


def install(monkeypatch, *, credits=10, seconds=5, email="buyer@example.com"):
    state = {"credits": credits, "email": email, "ledger": [], "videos": {}, "posts": [], "wakes": []}
    source = {
        "id": "src",
        "prompt": "Кухня",
        "seconds": seconds,
        "mode": "video",
        "state": "done",
        "url": "https://pod.example/media/src/video.mp4",
    }

    def load(uid, job_id):
        if job_id == "src":
            return dict(source)
        return state["videos"].get(job_id)

    async def pod(method, path, **kwargs):
        state["posts"].append((method, path, kwargs.get("json")))
        await asyncio.sleep(0.02)
        if state.get("pod_status"):
            return httpx.Response(state["pod_status"], json=state.get("pod_body") or {})
        if method == "GET" and path.startswith("/postprocess/"):
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1], "state": state.get("poll_state") or "done", "url": "/media/pp-job/video.mp4"})
        return httpx.Response(202, json={"id": "job-enh"})

    async def wake():
        state["wakes"].append(1)
        return {"state": "ready", "etaSeconds": 0}

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "connect", lambda transactional=False: Conn(state))
    monkeypatch.setattr(main, "_load_video", load)
    monkeypatch.setattr(main, "pod_request", pod)
    monkeypatch.setattr(main, "gpu_autosleep_enabled", lambda: state.get("autosleep", False))
    monkeypatch.setattr(main.gpu, "wake", wake)
    monkeypatch.setattr(main, "_schedule_archive", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "_save_pod_video", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "_update_video_from_status", lambda *args, **kwargs: None)
    main._ENHANCE_REQUESTS.clear()
    return state


def test_price_follows_source_length_not_toggles(monkeypatch):
    state = install(monkeypatch, credits=10, seconds=10)
    client = TestClient(main.app)
    both = client.post("/api/videos/src/enhance", json={"upscale": True, "interpolate": True, "client_request_id": "enhance-1"})
    assert both.status_code == 200
    assert both.json()["creditsCharged"] == 2
    assert both.json()["sourceId"] == "src"
    assert state["posts"][0][2] == {"id": "src", "upscale": True, "interpolate": True}
    state["posts"].clear()
    main._ENHANCE_REQUESTS.clear()
    state["credits"] = 10
    state["ledger"].clear()
    only = client.post("/api/videos/src/enhance", json={"upscale": False, "interpolate": True, "client_request_id": "enhance-2"})
    assert only.status_code == 200
    assert only.json()["creditsCharged"] == 2
    assert state["posts"][0][2]["upscale"] is False
    assert state["credits"] == 8


def test_short_balance_does_not_wake_or_call_the_pod(monkeypatch):
    state = install(monkeypatch, credits=0, seconds=5)
    state["autosleep"] = True
    response = TestClient(main.app).post("/api/videos/src/enhance", json={"client_request_id": "enhance-3"})
    assert response.status_code == 402
    assert response.json()["requiredCredits"] == 1
    assert state["wakes"] == []
    assert state["posts"] == []
    assert state["ledger"] == []


def test_rejected_job_refunds_the_debit(monkeypatch):
    state = install(monkeypatch, credits=4, seconds=5)
    state["pod_status"] = 502
    state["pod_body"] = {"message": "no"}
    response = TestClient(main.app).post("/api/videos/src/enhance", json={"client_request_id": "enhance-4"})
    assert response.status_code == 502
    assert state["credits"] == 4
    assert [item[1] for item in state["ledger"]] == ["enhance", "enhance_refund"]


def test_failed_poll_refunds_once(monkeypatch):
    state = install(monkeypatch, credits=3, seconds=5)
    client = TestClient(main.app)
    created = client.post("/api/videos/src/enhance", json={"client_request_id": "enhance-5"})
    assert created.status_code == 200
    assert state["credits"] == 2
    state["poll_state"] = "failed"
    status = client.get("/api/status/job-enh")
    assert status.status_code == 200
    assert status.json()["state"] == "failed"
    assert state["credits"] == 3
    again = client.get("/api/status/job-enh")
    assert again.status_code == 200
    assert state["credits"] == 3
    assert state["ledger"].count((1, "enhance_refund")) == 1


def test_retry_reuses_the_inflight_job(monkeypatch):
    state = install(monkeypatch, credits=6, seconds=5)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
            body = {"upscale": True, "interpolate": True, "client_request_id": "enhance-6"}
            first, second = await asyncio.gather(
                client.post("/api/videos/src/enhance", json=body),
                client.post("/api/videos/src/enhance", json=body),
            )
            return first.json(), second.json()

    a, b = run(go())
    assert a["id"] == b["id"] == "job-enh"
    assert state["credits"] == 5
    assert [item[1] for item in state["ledger"]] == ["enhance"]
    assert len(state["posts"]) == 1


def test_reenhance_uses_the_stable_pod_path():
    assert main._postprocess_target({
        "id": "abc",
        "mode": "enhance",
        "url": "https://old-pod-19123.proxy.runpod.net/media/pp-abc/video.mp4",
    }) == {"url": "/media/pp-abc/video.mp4"}
    assert main._postprocess_target({"id": "src", "mode": "video", "url": "https://pod/media/src/video.mp4"}) == {"id": "src"}


def test_asleep_enhance_reads_the_pp_folder(monkeypatch):
    monkeypatch.setattr(main, "require_user", lambda request: 7)

    async def no_copy(*args, **kwargs):
        return None

    async def asleep():
        return None

    async def proxy(request, source, content_type, disposition, filename):
        return main.Response(content=b"ok")

    keys = []
    monkeypatch.setattr(main, "_load_video", lambda uid, job_id: {
        "id": job_id, "mode": "enhance", "state": "done", "url": "https://old-pod/media/pp-job/video.mp4",
    })
    monkeypatch.setattr(main, "_stored_media", no_copy)
    monkeypatch.setattr(main, "gpu_autosleep_enabled", lambda: True)
    monkeypatch.setattr(main.gpu, "ready_base", asleep)
    monkeypatch.setattr(main, "presign_get", lambda key: keys.append(key) or "https://s3.example/file")
    monkeypatch.setattr(main, "_proxy_stream", proxy)
    response = TestClient(main.app).get("/api/media/job/video")
    assert response.status_code == 200
    assert keys == ["t2v/out/pp-job/final.mp4"]


def test_both_toggles_off_is_rejected(monkeypatch):
    state = install(monkeypatch, credits=5)
    response = TestClient(main.app).post(
        "/api/videos/src/enhance",
        json={"upscale": False, "interpolate": False, "client_request_id": "enhance-7"},
    )
    assert response.status_code == 400
    assert state["posts"] == []
    assert state["credits"] == 5
