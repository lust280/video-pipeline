import asyncio
import json
import threading

import httpx
import pytest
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


# ---------------------------------------------------------------- R2 backend

import io

from botocore.exceptions import ClientError


class FakeS3:
    """Minimal in-memory stand-in for the boto3 S3 client."""

    def __init__(self):
        self.objects = {}
        self.uploads = []

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
        return {"ContentLength": len(self.objects[Key])}

    def upload_file(self, filename, bucket, key, ExtraArgs=None):
        self.uploads.append((key, (ExtraArgs or {}).get("ContentType")))
        with open(filename, "rb") as fh:
            self.objects[key] = fh.read()

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def list_objects_v2(self, Bucket, Prefix, ContinuationToken=None):
        items = [{"Key": k, "Size": len(v)} for k, v in sorted(self.objects.items()) if k.startswith(Prefix)]
        return {"Contents": items, "IsTruncated": False}

    def delete_objects(self, Bucket, Delete):
        for item in Delete["Objects"]:
            self.objects.pop(item["Key"], None)

    def generate_presigned_url(self, op, Params, ExpiresIn):
        return f"https://r2.example/{Params['Bucket']}/{Params['Key']}?exp={ExpiresIn}"


def fake_r2(**kw):
    s3 = FakeS3()
    return media_store.R2Store(endpoint="https://acc.r2.cloudflarestorage.com", access_key="k", secret_key="s",
                               bucket="shared-bucket", client=s3, **kw), s3


POD_FILES = {
    "/media/j1/video.mp4": b"FINAL",
    "/media/j1/poster.jpg": b"JPG",
    "/media/j1/image.png": b"PNG",
    "/media/j1/part-1.mp4": b"P1",
    "/media/j1/part-2.mp4": b"P2",
}


def test_r2_archive_uploads_under_video_prefix_without_disk(tmp_path, monkeypatch):
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    store, s3 = fake_r2()
    result = asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD_FILES), r2=store))
    assert result["r2"] and result["parts"] == 2 and result["bytes"] == 15
    assert sorted(s3.objects) == [
        "video/j1/final.mp4", "video/j1/first_frame.png", "video/j1/manifest.json",
        "video/j1/part-1.mp4", "video/j1/part-2.mp4", "video/j1/poster.jpg"]
    assert ("video/j1/final.mp4", "video/mp4") in s3.uploads
    assert all(key.startswith("video/") for key in s3.objects)
    # manifest is the last object written
    assert list(s3.objects)[-1] == "video/j1/manifest.json"
    # second run: everything is there, the pod is not asked again
    hits = []
    again = asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD_FILES, hits), r2=store))
    assert again["complete"] and hits == []


def test_r2_archive_resumes_and_skips_uploaded_files(monkeypatch):
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    store, s3 = fake_r2()
    s3.objects["video/j1/final.mp4"] = b"FINAL"  # uploaded by an interrupted earlier run, no manifest yet
    asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD_FILES), r2=store))
    assert "video/j1/final.mp4" not in [key for key, _ in s3.uploads]
    assert "video/j1/manifest.json" in s3.objects


def test_r2_archive_without_final_leaves_no_manifest(monkeypatch):
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    store, s3 = fake_r2()
    assert asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport({}), r2=store)) is None
    assert "video/j1/manifest.json" not in s3.objects


def test_r2_quota_guard(monkeypatch):
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    monkeypatch.setenv("R2_MAX_VIDEO_GB", "0.000000001")
    store, s3 = fake_r2()
    s3.objects["video/old/final.mp4"] = b"x" * 100
    assert asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD_FILES), r2=store)) is None
    assert s3.uploads == []


def test_r2_disk_and_r2_together(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    store, s3 = fake_r2()
    result = asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD_FILES), r2=store))
    assert result["disk"] and result["r2"]
    assert (tmp_path / "j1" / "final.mp4").read_bytes() == b"FINAL"
    assert s3.objects["video/j1/final.mp4"] == b"FINAL"


def test_r2_env_and_keys(monkeypatch):
    for name in ("R2_ACCOUNT_ID", "R2_ENDPOINT", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET", "R2_PUBLIC_BASE"):
        monkeypatch.delenv(name, raising=False)
    assert media_store.r2_enabled() is False
    monkeypatch.setenv("R2_ACCOUNT_ID", "acc")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "YOUR_R2_ACCESS_KEY_ID")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "YOUR_R2_SECRET_ACCESS_KEY")
    assert media_store.r2_enabled() is False  # bucket missing
    monkeypatch.setenv("R2_BUCKET", "shared-bucket")
    store = media_store.r2_store()
    assert store.endpoint == "https://acc.r2.cloudflarestorage.com"
    assert media_store.r2_key("j1", "image") == "video/j1/first_frame.png"
    assert media_store.r2_key("j1", "part-3") == "video/j1/part-3.mp4"
    assert media_store.r2_key("../x", "video") is None and media_store.r2_key("j1", "evil") is None


def test_real_presign_is_sigv4_path_style_with_response_headers():
    store = media_store.R2Store(endpoint="https://acc.r2.cloudflarestorage.com", access_key="AK", secret_key="SK", bucket="shared-bucket")
    url = store.presign("video/j1/final.mp4", content_type="video/mp4", disposition='attachment; filename="j1.mp4"')
    assert url.startswith("https://acc.r2.cloudflarestorage.com/shared-bucket/video/j1/final.mp4?")
    assert "X-Amz-Algorithm=AWS4-HMAC-SHA256" in url and "X-Amz-Signature=" in url
    assert "response-content-disposition=attachment" in url and "response-content-type=video%2Fmp4" in url


def test_media_redirects_to_presigned_r2_url(monkeypatch):
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    store, _ = fake_r2()
    monkeypatch.setattr(media_store, "r2_store", lambda: store)
    monkeypatch.setattr(main, "require_user", lambda request: 1)
    monkeypatch.setattr(main, "_load_video", lambda uid, job_id: {"id": job_id, "state": "done", "url": "x"})
    monkeypatch.setattr(main, "_owns", lambda uid, job_id: True)
    monkeypatch.setattr(main, "_r2_info", lambda job_id: {"parts": 2})

    async def no_pod(*a, **k):
        raise AssertionError("pod must not be called")

    monkeypatch.setattr(main, "_proxy_stream", no_pod)
    client = TestClient(main.app, follow_redirects=False)
    res = client.get("/api/media/j1/video")
    assert res.status_code == 302
    assert res.headers["location"].startswith("https://r2.example/shared-bucket/video/j1/final.mp4")
    assert client.get("/api/media/j1/poster").headers["location"].endswith("poster.jpg?exp=900")
    assert client.get("/api/media/j1/part/2").status_code == 302


def test_media_part_beyond_stored_parts_and_unmarked_job_fall_back_to_pod(monkeypatch):
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    store, _ = fake_r2()
    monkeypatch.setattr(media_store, "r2_store", lambda: store)
    monkeypatch.setattr(main, "require_user", lambda request: 1)
    monkeypatch.setattr(main, "_owns", lambda uid, job_id: True)
    monkeypatch.setattr(main, "_load_video", lambda uid, job_id: {"id": job_id, "state": "done", "url": "/media/j1/video.mp4"})
    seen = []

    async def fake_proxy(request, source, content_type, disposition, filename):
        seen.append(source)
        return main.Response(content=b"POD")

    async def pod_url(path):
        return "https://pod-19123.proxy.runpod.net" + path

    monkeypatch.setattr(main, "_proxy_stream", fake_proxy)
    monkeypatch.setattr(main, "_pod_media_url", pod_url)
    client = TestClient(main.app, follow_redirects=False)
    monkeypatch.setattr(main, "_r2_info", lambda job_id: {"parts": 1})
    assert client.get("/api/media/j1/part/2").content == b"POD"
    monkeypatch.setattr(main, "_r2_info", lambda job_id: None)  # not marked copied in the DB
    assert client.get("/api/media/j1/video").content == b"POD"
    assert len(seen) == 2


def test_r2_serve_proxy_mode_streams(monkeypatch):
    monkeypatch.delenv("MEDIA_DIR", raising=False)
    monkeypatch.setenv("R2_SERVE", "proxy")
    store, _ = fake_r2()
    monkeypatch.setattr(media_store, "r2_store", lambda: store)
    monkeypatch.setattr(main, "require_user", lambda request: 1)
    monkeypatch.setattr(main, "_load_video", lambda uid, job_id: {"id": job_id, "state": "done", "url": "x"})
    monkeypatch.setattr(main, "_r2_info", lambda job_id: {"parts": 0})
    seen = []

    async def fake_proxy(request, source, content_type, disposition, filename):
        seen.append(source)
        return main.Response(content=b"R2")

    monkeypatch.setattr(main, "_proxy_stream", fake_proxy)
    assert TestClient(main.app).get("/api/media/j1/video").content == b"R2"
    assert seen[0].startswith("https://r2.example/shared-bucket/video/j1/final.mp4")


def test_cancelled_archive_does_not_write_a_manifest(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    calls = []

    async def tracking(path):
        calls.append(path)
        return "https://pod" + path

    files = {
        "/media/j1/video.mp4": b"FINAL",
        "/media/j1/poster.jpg": b"JPG",
        "/media/j1/image.png": b"PNG",
    }
    result = asyncio.run(media_store.archive_job(
        "j1", tracking, transport=pod_transport(files), cancelled=lambda: len(calls) > 1,
    ))
    assert result is None
    assert not (tmp_path / "j1" / "manifest.json").exists()


def test_delete_waits_for_an_upload_the_cancel_did_not_stop():
    import threading

    started = threading.Event()
    release = threading.Event()
    order = []

    def upload(*_args):
        order.append("upload-start")
        started.set()
        assert release.wait(timeout=2)
        order.append("upload-end")

    async def go():
        work = asyncio.create_task(media_store._r2_write("j-race", upload))
        while not started.is_set():
            await asyncio.sleep(0.01)
        work.cancel()
        with pytest.raises(asyncio.CancelledError):
            await work
        order.append("cancelled")
        assert "upload-end" not in order
        release.set()
        await media_store.wait_writes("j-race")
        order.append("deleted")

    try:
        asyncio.run(go())
    finally:
        release.set()
        media_store._r2_writes.pop("j-race", None)
    assert order.index("upload-end") < order.index("deleted")


def test_forget_cancels_a_running_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    started = asyncio.Event()
    release = asyncio.Event()
    marked = []

    async def fake_archive(job_id, url_for, *, parts=None, transport=None, r2=None, cancelled=None):
        started.set()
        await release.wait()
        if cancelled and cancelled():
            return None
        return {"complete": True, "disk": True, "r2": False, "bytes": 3, "parts": 0}

    monkeypatch.setattr(media_store, "archive_job", fake_archive)
    archiver = media_store.Archiver()

    async def go():
        archiver.schedule("jdrop", url_for, on_done=lambda job_id, result: marked.append(job_id))
        await started.wait()
        task = archiver.forget("jdrop")
        release.set()
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
        archiver.schedule("jdrop", url_for, on_done=lambda job_id, result: marked.append("again"))
        await asyncio.sleep(0)
        return marked

    assert asyncio.run(go()) == []
    assert "jdrop" not in archiver._finished


def test_delete_prefix_only_touches_the_job(monkeypatch):
    store, s3 = fake_r2()
    s3.objects.update({"video/j1/final.mp4": b"a", "video/j10/final.mp4": b"b", "media/site/photo.webp": b"c"})
    assert store.delete_prefix(media_store.r2_prefix("j1")) == 1
    assert sorted(s3.objects) == ["media/site/photo.webp", "video/j10/final.mp4"]


def test_videos_move_from_r2_to_disk_even_when_pod_is_gone(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path))
    store, s3 = fake_r2()
    # job fully stored in R2 earlier, disk empty
    asyncio.run(media_store.archive_job("j1", url_for, transport=pod_transport(POD_FILES), r2=store))
    for child in (tmp_path / "j1").iterdir():
        child.unlink()
    (tmp_path / "j1").rmdir()
    assert media_store.local_file("j1", "video") is None

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "r2.example":
            key = request.url.path.split("/", 2)[2]
            return httpx.Response(200, content=s3.objects[key]) if key in s3.objects else httpx.Response(404)
        raise AssertionError("pod must not be asked: " + str(request.url))

    result = asyncio.run(media_store.archive_job("j1", url_for, transport=httpx.MockTransport(handler), r2=store))
    assert result["complete"] and result["parts"] == 2
    assert (tmp_path / "j1" / "final.mp4").read_bytes() == b"FINAL"
    assert (tmp_path / "j1" / "part-2.mp4").read_bytes() == b"P2"
    assert media_store.manifest("j1")["complete"]
    # and with R2 switched off afterwards the disk copy is served on its own
    monkeypatch.setattr(media_store, "r2_store", lambda: None)
    assert media_store.local_file("j1", "part-1").read_bytes() == b"P1"
