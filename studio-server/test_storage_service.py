"""API <-> studio-storage: archiving, moving the old disk over, serving."""
import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "studio-storage"))
import app as storage  # noqa: E402

import main  # noqa: E402
import media_store  # noqa: E402

POD = {
    "/media/j1/video.mp4": b"FINAL" * 100,
    "/media/j1/poster.jpg": b"JPG",
    "/media/j1/image.png": b"PNG",
    "/media/j1/part-1.mp4": b"P1",
    "/media/j1/part-2.mp4": b"P2",
}


def pod_transport(files, hits=None):
    def handler(request):
        if hits is not None:
            hits.append(request.url.path)
        return httpx.Response(200, content=files[request.url.path]) if request.url.path in files else httpx.Response(404)
    return httpx.MockTransport(handler)


async def url_for(path):
    return "https://pod.example" + path


@pytest.fixture
def remote(tmp_path, monkeypatch):
    store_dir = tmp_path / "storage"
    monkeypatch.setenv("STORAGE_DIR", str(store_dir))
    monkeypatch.setenv("STORAGE_TOKEN", "sekret")
    monkeypatch.setenv("STORAGE_URL", "http://studio-storage:10000")
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    for k in ("R2_ACCOUNT_ID", "R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"):
        monkeypatch.delenv(k, raising=False)
    real = media_store._remote_client
    monkeypatch.setattr(media_store, "_remote_client",
                        lambda transport=None: real(transport or httpx.ASGITransport(app=storage.app)))
    return store_dir


def test_finished_job_goes_to_storage_service(remote):
    result = asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD)))
    assert result["remote"] and result["parts"] == 2 and not result["disk"]
    assert (remote / "j1" / "final.mp4").read_bytes() == POD["/media/j1/video.mp4"]
    assert json.loads((remote / "j1" / "manifest.json").read_text())["complete"]
    hits = []
    again = asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD, hits)))
    assert again["complete"] and hits == []  # already stored: the pod is not asked


def test_storage_down_keeps_job_unarchived(remote, monkeypatch):
    def down(request):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(media_store, "_remote_client",
                        lambda transport=None: httpx.AsyncClient(transport=httpx.MockTransport(down)))
    assert asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD))) is None


def test_old_disk_moves_to_storage_without_the_pod(remote, tmp_path, monkeypatch):
    disk = tmp_path / "disk"
    monkeypatch.setenv("MEDIA_DIR", str(disk))
    monkeypatch.delenv("STORAGE_URL")
    asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD)))  # old: disk only
    (disk / "j1" / "poster.jpg").unlink()  # some jobs never had a poster
    manifest = json.loads((disk / "j1" / "manifest.json").read_text())
    manifest["files"].pop("poster.jpg")
    (disk / "j1" / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setenv("STORAGE_URL", "http://studio-storage:10000")
    report = asyncio.run(main._move_disk_to_storage())
    assert report == {"copied": ["j1"], "failed": []}
    stored = sorted(p.name for p in (remote / "j1").iterdir())
    assert stored == ["final.mp4", "first_frame.png", "manifest.json", "part-1.mp4", "part-2.mp4"]
    assert (disk / "j1" / "final.mp4").is_file()  # the old copy is never deleted here
    assert asyncio.run(main._move_disk_to_storage())["copied"] == ["j1"]  # idempotent


def test_media_is_streamed_from_storage_with_range(remote, monkeypatch):
    calls = []

    async def fake_proxy(request, source, ctype, disposition, filename, **kw):
        calls.append((source, ctype, kw))
        return "STREAM"

    monkeypatch.setattr(main, "_proxy_stream", fake_proxy)
    out = asyncio.run(main._stored_media(object(), "j1", "part-2", "inline", "x.mp4"))
    assert out == "STREAM"
    source, ctype, kw = calls[0]
    assert source == "http://studio-storage:10000/files/j1/part-2.mp4" and ctype == "video/mp4"
    assert kw["extra_headers"] == {"Authorization": "Bearer sekret"} and kw["missing_ok"]


def test_proxy_forwards_range_and_returns_none_when_missing(remote, monkeypatch):
    (remote / "j1").mkdir(parents=True)
    (remote / "j1" / "final.mp4").write_bytes(bytes(range(200)))
    real = httpx.AsyncClient
    monkeypatch.setattr(main.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.ASGITransport(app=storage.app), **{k: v for k, v in kw.items() if k != "transport"}))

    class Req:
        headers = {"range": "bytes=5-9"}

    async def go(name):
        res = await main._proxy_stream(Req(), f"http://studio-storage:10000/files/j1/{name}", "video/mp4", "inline", "f.mp4",
                                       extra_headers=media_store.remote_headers(), missing_ok=True)
        if res is None:
            return None
        body = b"".join([chunk async for chunk in res.body_iterator])
        return res.status_code, res.headers.get("content-range"), body

    assert asyncio.run(go("final.mp4")) == (206, "bytes 5-9/200", bytes(range(5, 10)))
    assert asyncio.run(go("missing.mp4")) is None
