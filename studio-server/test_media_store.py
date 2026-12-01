import asyncio
import json

import httpx
from fastapi.testclient import TestClient

import main
import media_store


def pod_transport(files, hits=None):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if hits is not None:
            hits.append(path)
        if path in files:
            return httpx.Response(200, content=files[path])
        return httpx.Response(404, json={"error": "not found"})
    return httpx.MockTransport(handler)


async def url_for(path):
    return "https://pod-19123.proxy.runpod.net" + path


def test_archive_copies_final_parts_and_frame(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    files = {
        "/media/j1/video.mp4": b"FINAL",
        "/media/j1/poster.jpg": b"JPG",
        "/media/j1/image.png": b"PNG",
        "/media/j1/part-1.mp4": b"P1",
        "/media/j1/part-2.mp4": b"P2",
    }
    hits = []
    result = asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(files, hits)))
    assert result["complete"] and result["parts"] == 2
    assert (tmp_path / "j1" / "final.mp4").read_bytes() == b"FINAL"
    assert (tmp_path / "j1" / "first_frame.png").read_bytes() == b"PNG"
    assert media_store.local_file("j1", "part-2").read_bytes() == b"P2"
    assert media_store.local_file("j1", "download").name == "final.mp4"
    assert json.loads((tmp_path / "j1" / "manifest.json").read_text())["bytes"] == 15
    # download.mp4 is the same file as video.mp4, fetched once
    assert hits.count("/media/j1/download.mp4") == 0
    # idempotent: a second run touches nothing
    hits.clear()
    asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(files, hits)))
    assert hits == []


def test_archive_waits_for_final_and_pod(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    assert asyncio.run(media_store.archive_job("j2", url_for, transport=pod_transport({}))) is None

    async def asleep(path):
        return None
    assert asyncio.run(media_store.archive_job("j2", asleep)) is None
    assert media_store.manifest("j2") is None


def test_rejects_bad_ids_and_kinds(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    assert media_store.job_dir("../etc") is None
    assert media_store.local_file("j1", "../../x") is None
    assert media_store.local_file("j1", "part-0") is None


def test_disabled_without_media_dir(monkeypatch):
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    assert media_store.enabled() is False
    assert media_store.local_file("j1", "video") is None


def _stored(tmp_path):
    folder = tmp_path / "j1"
    folder.mkdir()
    (folder / "final.mp4").write_bytes(b"0123456789")
    (folder / "part-1.mp4").write_bytes(b"PART")
    (folder / "manifest.json").write_text(json.dumps({"complete": True}))


def test_media_served_from_disk_without_pod(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    _stored(tmp_path)

    def unexpected(*args, **kwargs):
        raise AssertionError("pod must not be called")

    monkeypatch.setattr(main, "require_user", lambda request: 1)
    monkeypatch.setattr(main, "_load_video", lambda uid, job_id: {"id": job_id, "state": "done", "url": "https://old-19123.proxy.runpod.net/media/j1/video.mp4"})
    monkeypatch.setattr(main, "_owns", lambda uid, job_id: True)
    monkeypatch.setattr(main, "_proxy_stream", unexpected)
    client = TestClient(main.app)
    res = client.get("/api/media/j1/video")
    assert res.status_code == 200 and res.content == b"0123456789"
    assert res.headers["content-type"] == "video/mp4"
    ranged = client.get("/api/media/j1/video", headers={"Range": "bytes=2-4"})
    assert ranged.status_code == 206 and ranged.content == b"234"
    dl = client.get("/api/media/j1/download")
    assert "attachment" in dl.headers["content-disposition"]
    part = client.get("/api/media/j1/part/1")
    assert part.status_code == 200 and part.content == b"PART"


def test_media_falls_back_to_pod_when_not_stored(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    seen = {}

    async def fake_proxy(request, source, content_type, disposition, filename):
        seen["source"] = source
        return main.Response(content=b"POD", media_type=content_type)

    monkeypatch.setattr(main, "require_user", lambda request: 1)
    monkeypatch.setattr(main, "_load_video", lambda uid, job_id: {"id": job_id, "state": "done", "url": "/media/j9/video.mp4"})
    monkeypatch.setattr(main, "_proxy_stream", fake_proxy)
    res = TestClient(main.app).get("/api/media/j9/video")
    assert res.content == b"POD"
    assert seen["source"].endswith("/media/j9/video.mp4")
