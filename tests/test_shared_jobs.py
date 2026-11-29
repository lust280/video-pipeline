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


@pytest.mark.skipif(not os.getenv("VIDEO_TEST_DATABASE_URL"), reason="requires a disposable PostgreSQL database")
def test_job_can_render_on_one_instance_and_download_from_another(monkeypatch, tmp_path):
    import time

    from psycopg import connect
    from uuid import uuid4

    from webapp import shared_manager
    from webapp.config import get_settings

    class Videos:
        @staticmethod
        def key(job_id):
            return f"video-studio/jobs/{job_id}/output.mp4"

        def save(self, job_id, source):
            assert source.read_bytes() == b"rendered clip"
            return self.key(job_id)

        def url(self, job_id, download):
            return f"https://media.invalid/{self.key(job_id)}?download={int(download)}"

    def render(manifest, output, settings, progress, cancel):
        progress(0.5, "Rendering")
        output.write_bytes(b"rendered clip")

    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(shared_manager, "render_preview", render)
    dsn = os.environ["VIDEO_TEST_DATABASE_URL"]
    from psycopg.conninfo import make_conninfo
    from psycopg import sql
    schema = "test_video_" + uuid4().hex
    with connect(dsn, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    scoped_dsn = make_conninfo(dsn, options=f"-c search_path={schema}")
    first = shared_manager.SharedJobManager(SharedJobs(scoped_dsn), Videos(), settings_fn=get_settings)
    second = shared_manager.SharedJobManager(SharedJobs(scoped_dsn), Videos(), settings_fn=get_settings)
    first.start()
    try:
        job = second.create("A test video in 6 seconds.", "preview")
        deadline = time.monotonic() + 10
        while second.get(job.id).state != "done" and time.monotonic() < deadline:
            time.sleep(0.1)
        assert second.get(job.id).state == "done"
        assert any(item["id"] == job.id for item in second.list())
        assert second.video_url(job.id, True).endswith("?download=1")
    finally:
        first.stop()
        with connect(dsn, autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
