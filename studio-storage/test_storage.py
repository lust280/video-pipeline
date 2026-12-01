import pytest
from fastapi.testclient import TestClient

import app as storage

H = {"Authorization": "Bearer t0ken"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("STORAGE_TOKEN", "t0ken")
    return TestClient(storage.app)


def test_auth_required(client):
    assert client.get("/usage").status_code == 401
    assert client.get("/usage", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert client.get("/health").status_code == 200


def test_put_get_range_list_delete(client, tmp_path):
    data = bytes(range(256)) * 40
    assert client.put("/files/j1/final.mp4", content=data, headers=H).status_code == 201
    assert client.put("/files/j1/manifest.json", content=b"{}", headers=H).status_code == 201
    r = client.get("/files/j1/final.mp4", headers=H)
    assert r.status_code == 200 and r.content == data and r.headers["content-type"] == "video/mp4"
    r = client.get("/files/j1/final.mp4", headers={**H, "Range": "bytes=10-19"})
    assert r.status_code == 206 and r.content == data[10:20]
    assert r.headers["content-range"] == f"bytes 10-19/{len(data)}"
    assert client.head("/files/j1/final.mp4", headers=H).headers["content-length"] == str(len(data))
    listing = client.get("/files/j1", headers=H).json()
    assert listing["complete"] and listing["files"]["final.mp4"] == len(data)
    u = client.get("/usage", headers=H).json()
    assert u["jobs"] == 1 and u["mediaBytes"] == len(data) + 2
    assert client.get("/jobs", headers=H).json()["jobs"][0]["id"] == "j1"
    assert client.delete("/files/j1", headers=H).status_code == 204
    assert client.get("/files/j1/final.mp4", headers=H).status_code == 404


def test_rejects_traversal_and_full_disk(client, monkeypatch):
    assert client.get("/files/..%2F..%2Fetc/passwd", headers=H).status_code in {400, 404}
    assert client.put("/files/j1/..x", content=b"x", headers=H).status_code == 400
    monkeypatch.setenv("MIN_FREE_MB", str(10 ** 12))
    assert client.put("/files/j1/final.mp4", content=b"x", headers=H).status_code == 507
