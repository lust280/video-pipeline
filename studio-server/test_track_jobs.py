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
