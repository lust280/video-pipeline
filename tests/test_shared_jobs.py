import os

import pytest

from webapp.shared_jobs import SharedJobs


@pytest.mark.skipif(not os.getenv("VIDEO_TEST_DATABASE_URL"), reason="requires a disposable PostgreSQL database")
def test_shared_worker_coordinates_two_instances():
    dsn = os.environ["VIDEO_TEST_DATABASE_URL"]
    first, second = SharedJobs(dsn), SharedJobs(dsn)
    first.initialise()
    first.enqueue("shared01", {"title": "test"}, {"message": "queued"})
    first.enqueue("shared02", {}, {})
    first.enqueue("shared03", {}, {})
    first.enqueue("shared04", {}, {})
    assert second.cancel("shared04")
    with first.worker() as worker:
        assert worker.claim()["id"] == "shared01"
        with second.worker() as competing:
            assert competing is None
        assert second.get("shared01")["state"] == "running"
        assert second.cancel("shared01")
        assert worker.progress("shared01", {"message": "stopping"})
        worker.finish("shared01", "cancelled", {})
        assert worker.claim()["id"] == "shared02"
        worker.finish("shared02", "done", {"message": "ready"}, "videos/shared02.mp4")
        assert worker.claim()["id"] == "shared03"
    with second.worker() as worker:
        assert worker.claim() is None
        assert first.get("shared03")["state"] == "error"
        assert first.get("shared04")["state"] == "cancelled"
    assert first.get("shared02")["video_key"] == "videos/shared02.mp4"


def test_shared_video_uses_private_signed_url(monkeypatch, tmp_path):
    from webapp.shared_video import SharedVideo

    store = SharedVideo("https://test.invalid", "media", "test-id", "test-secret")
    calls = []
    monkeypatch.setattr(store.client, "upload_file", lambda *args, **kwargs: calls.append((args, kwargs)))
    file = tmp_path / "output.mp4"
    file.write_bytes(b"fake video")
    key = store.save("abc123", file)
    assert calls[0][0] == (str(file), "media", key)
    assert calls[0][1]["ExtraArgs"] == {"ContentType": "video/mp4"}
    url = store.url("abc123", download=True)
    assert "X-Amz-Signature=" in url
    assert "video-pipeline-abc123.mp4" in url
    with pytest.raises(ValueError):
        store.url("../other")
