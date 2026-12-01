from unittest.mock import MagicMock, Mock

from fastapi.testclient import TestClient

from webapp import main
from webapp.shared_manager import SharedJobManager


def test_delete_requires_owner_token(monkeypatch):
    monkeypatch.setenv("VIDEO_LIBRARY_TOKEN", "test-token")
    manager = SharedJobManager(Mock(), Mock())
    monkeypatch.setattr(main, "jobs", manager)
    manager.delete_completed_videos = Mock(return_value={"deleted": ["old"], "skipped": []})
    client = TestClient(main.app)
    denied = client.post("/api/library/delete", json={"ids": ["old"]})
    assert denied.status_code == 403
    manager.delete_completed_videos.assert_not_called()
    accepted = client.post("/api/library/delete", json={"ids": ["old"]},
                           headers={"X-Video-Library-Token": "test-token"})
    assert accepted.json() == {"deleted": ["old"], "skipped": []}
    manager.delete_completed_videos.assert_called_once_with(["old"])


def test_delete_removes_only_completed_matching_objects():
    queue, storage = MagicMock(), Mock()
    storage.key.side_effect = lambda id: f"jobs/{id}/output.mp4"
    db = MagicMock()
    queue._connect.return_value.__enter__.return_value = db
    db.execute.return_value.fetchone.side_effect = [
        {"state": "running", "video_key": None},
        {"state": "done", "video_key": "jobs/old/output.mp4"},
    ]
    manager = SharedJobManager(queue, storage)
    assert manager.delete_completed_videos(["active", "old", "old"]) == {
        "deleted": ["old"], "skipped": ["active"],
    }
    storage.client.delete_object.assert_called_once_with(
        Bucket=storage.bucket, Key="jobs/old/output.mp4")
