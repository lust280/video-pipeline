import asyncio

import httpx
import pytest
from fastapi.responses import JSONResponse

import main


def run(coro):
    return asyncio.run(coro)


async def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")


def test_double_tap_creates_one_job(monkeypatch):
    calls = []

    async def fake_impl(uid, body):
        calls.append(body["client_request_id"])
        await asyncio.sleep(0.05)
        return {"id": "job-1", "credits": 9}

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "_generate_impl", fake_impl)
    main._GENERATE_REQUESTS.clear()

    async def go():
        async with await _client() as client:
            body = {"prompt": "x", "seconds": 5, "client_request_id": "abcdefgh-1"}
            a, b = await asyncio.gather(client.post("/api/generate", json=body), client.post("/api/generate", json=body))
            c = await client.post("/api/generate", json={**body, "client_request_id": "abcdefgh-2"})
            return a.json(), b.json(), c.json()

    a, b, c = run(go())
    assert a == b == c == {"id": "job-1", "credits": 9}
    assert calls == ["abcdefgh-1", "abcdefgh-2"]


def test_failed_generate_can_be_retried_with_same_id(monkeypatch):
    results = [JSONResponse(status_code=402, content={"message": "no credits"}), {"id": "job-2"}]

    async def fake_impl(uid, body):
        return results.pop(0)

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "_generate_impl", fake_impl)
    main._GENERATE_REQUESTS.clear()

    async def go():
        async with await _client() as client:
            body = {"prompt": "x", "client_request_id": "abcdefgh-3"}
            first = await client.post("/api/generate", json=body)
            second = await client.post("/api/generate", json=body)
            return first.status_code, second.json()

    assert run(go()) == (402, {"id": "job-2"})


@pytest.mark.parametrize(
    "pod_status,pod_body,expected",
    [
        (200, {"state": "canceled"}, 200),
        (404, {"detail": "Not Found"}, 501),   # pod without /cancel
        (405, {"detail": "Method Not Allowed"}, 501),
        (409, {"detail": "done"}, 409),
        (404, {"detail": "unknown job"}, 404),
    ],
)
def test_cancel_maps_pod_answers(monkeypatch, pod_status, pod_body, expected):
    async def fake_pod(method, path, **kwargs):
        assert (method, path) == ("POST", "/cancel/job-1")
        return httpx.Response(pod_status, json=pod_body)

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "_owns", lambda uid, job_id: True)
    monkeypatch.setattr(main, "pod_request", fake_pod)
    monkeypatch.setattr(main, "_update_video_from_status", lambda job_id, status: None)

    async def go():
        async with await _client() as client:
            return await client.post("/api/cancel/job-1")

    assert run(go()).status_code == expected


def test_cancel_rejects_foreign_job(monkeypatch):
    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "_owns", lambda uid, job_id: False)

    async def go():
        async with await _client() as client:
            return await client.post("/api/cancel/job-1")

    assert run(go()).status_code == 404


def test_status_exposes_one_url_per_scene_and_keeps_heartbeat(monkeypatch):
    async def fake_pod(method, path, **kwargs):
        return httpx.Response(200, json={
            "state": "generating", "updated_at": "2026-12-01T18:00:00Z", "eta_s": 100,
            "partUrls": ["https://pod/media/j/part-1.mp4", "https://pod/media/j/part-2.mp4"],
        })

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "_owns", lambda uid, job_id: True)
    monkeypatch.setattr(main, "pod_request", fake_pod)
    monkeypatch.setattr(main, "_update_video_from_status", lambda job_id, status: None)

    async def go():
        async with await _client() as client:
            return (await client.get("/api/status/j")).json()

    data = run(go())
    assert data["partUrls"] == ["/api/media/j/part/1", "/api/media/j/part/2"]
    assert data["updated_at"] == "2026-12-01T18:00:00Z"
