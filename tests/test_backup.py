import json
from dataclasses import asdict
from zipfile import ZipFile

import pytest

from webapp.backup import export_jobs, restore_jobs
from webapp.config import get_settings
from webapp.jobs import DONE, RUNNING, Job, JobManager


def put_job(root, state=DONE):
    directory = root / "jobs" / "abc123"
    directory.mkdir(parents=True)
    job = Job(id="abc123", backend="vast", title="Original", state=state, video="output.mp4")
    (directory / "job.json").write_text(json.dumps(asdict(job)))
    (directory / "manifest.json").write_text('{"title":"Original"}')
    (directory / "reference-0.jpg").write_bytes(b"reference")
    (directory / "output.mp4").write_bytes(b"mp4 contents")
    return directory


def test_backup_restores_history_and_assets(tmp_path, monkeypatch):
    source, target, archive = tmp_path / "source", tmp_path / "target", tmp_path / "jobs.zip"
    original = put_job(source)
    assert export_jobs(source, archive) == 1
    assert restore_jobs(archive, target) == 1
    monkeypatch.setenv("OUTPUT_DIR", str(target))
    manager = JobManager(get_settings)
    assert [job["id"] for job in manager.list()] == ["abc123"]
    assert manager.video_path("abc123").read_bytes() == b"mp4 contents"
    for file in original.iterdir():
        assert (target / "jobs" / "abc123" / file.name).read_bytes() == file.read_bytes()
    with pytest.raises(FileExistsError):
        restore_jobs(archive, target)
    with pytest.raises(FileExistsError):
        export_jobs(source, archive)


def test_backup_rejects_running_job(tmp_path):
    put_job(tmp_path, RUNNING)
    with pytest.raises(ValueError, match="active"):
        export_jobs(tmp_path, tmp_path / "jobs.zip")


def test_restore_rejects_archive_path_escape(tmp_path):
    archive = tmp_path / "invalid.zip"
    with ZipFile(archive, "w") as bundle:
        bundle.writestr("../job.json", "{}")
    with pytest.raises(ValueError, match="Invalid archive entry"):
        restore_jobs(archive, tmp_path / "target")
