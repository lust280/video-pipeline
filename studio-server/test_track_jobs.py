import asyncio

import main


def test_tracker_stores_a_job_that_finished_while_nobody_watched(monkeypatch):
    saved, updates, archived = [], [], []

    class Res:
        def __init__(self, code, payload):
            self.status_code, self._p, self.content = code, payload, b"x"

        def json(self):
            return self._p

    async def fake_pod(method, path, **kw):
        if path == "/status/j1":
            return Res(200, {"state": "done", "parts": 7})
        if path == "/video/j1":
            return Res(200, {"url": "/media/j1/video.mp4"})
        if path == "/status/j2":
            return Res(404, {})
        raise AssertionError(path)

    monkeypatch.setattr(main, "_running_jobs", lambda: [("j1", 5, "video"), ("j2", 5, "video")])
    monkeypatch.setattr(main, "pod_request", fake_pod)
    monkeypatch.setattr(main, "_update_video_from_status", lambda job, data: updates.append((job, data["state"])))
    monkeypatch.setattr(main, "_save_pod_video", lambda uid, job, data: saved.append((uid, job)))
    monkeypatch.setattr(main, "_schedule_archive", lambda job, parts, *, media_id=None: archived.append((job, parts)))
    assert asyncio.run(main._track_once()) == 2
    assert updates == []  # j1 is finalized when its file is saved; j2 remains unchanged.
    assert saved == [(5, "j1")] and archived == [("j1", 7)]


def test_tracker_ignores_a_sleeping_pod(monkeypatch):
    async def asleep(*a, **k):
        raise main.PodAsleep("asleep")

    monkeypatch.setattr(main, "_running_jobs", lambda: [("j1", 5, "video")])
    monkeypatch.setattr(main, "pod_request", asleep)
    assert asyncio.run(main._track_once()) == 1


def test_status_waits_for_the_mp4_before_reporting_done(monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "_load_video", lambda *args: {"mode": "video", "state": "running"})
    writes = []
    monkeypatch.setattr(main, "_save_pod_video", lambda *args: writes.append(args))
    monkeypatch.setattr(main, "_update_video_from_status", lambda *args: None)

    async def pod(method, path, **kwargs):
        data = {"state": "done"} if path.startswith("/status/") else {}
        return SimpleNamespace(status_code=200, content=b"x", json=lambda: data)

    monkeypatch.setattr(main, "pod_request", pod)
    client = TestClient(main.app)
    assert client.get("/api/status/job").json()["state"] == "finishing"
    assert client.get("/api/video/job").json() is None
    assert writes == []


def test_status_reports_done_when_the_file_is_already_stored(monkeypatch):
    from types import SimpleNamespace
    from fastapi.testclient import TestClient

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "_load_video", lambda *args: {"mode": "video", "state": "done", "url": "/api/media/job/video"})
    updates = []
    monkeypatch.setattr(main, "_update_video_from_status", lambda *args: updates.append(args))
    monkeypatch.setattr(main, "_save_pod_video", lambda *args: None)
    monkeypatch.setattr(main, "_schedule_archive", lambda *args, **kwargs: None)

    async def pod(method, path, **kwargs):
        data = {"state": "done"} if path.startswith("/status/") else {}
        return SimpleNamespace(status_code=200, content=b"x", json=lambda: data)

    monkeypatch.setattr(main, "pod_request", pod)
    assert TestClient(main.app).get("/api/status/job").json()["state"] == "done"
    assert updates == []
