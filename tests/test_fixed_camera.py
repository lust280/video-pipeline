from unittest.mock import Mock

from fastapi.testclient import TestClient

from webapp import main
from webapp.renovation import fixed_camera_manifest
from webapp.shared_manager import SharedJobManager


def test_fixed_camera_plan_uses_only_an_existing_gpu():
    plan = fixed_camera_manifest("Repair the café floor", ["clear", "prepare", "lay", "finish"])
    assert plan["fixed_camera"] and plan["existing_gpu_only"]
    assert plan["transition"]["duration_s"] == 0
    assert [scene["duration_s"] for scene in plan["scenes"]] == [2, 2, 2, 2]


def test_hd_checkbox_payload_reaches_shared_queue(monkeypatch):
    jobs = SharedJobManager(Mock(), Mock())
    monkeypatch.setattr(main, "jobs", jobs)
    monkeypatch.setattr(main, "seedvr_enabled", lambda settings: True)
    enqueue = Mock()
    enqueue.return_value.public.return_value = {"id": "fixed-test"}
    monkeypatch.setattr(jobs, "create_fixed_camera", enqueue)
    actions = ["clear", "prepare", "lay", "finish"]
    response = TestClient(main.app).post("/api/fixed-camera-jobs", json={
        "brief": "Repair the floor", "actions": actions, "frames": ["frame"] * 5, "width": 1080,
    })
    assert response.status_code == 202
    assert response.json()["id"] == "fixed-test"
    enqueue.assert_called_once_with("Repair the floor", actions, ["frame"] * 5, 1080)
