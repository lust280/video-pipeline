from fastapi.testclient import TestClient

import main
from main import merge_workspaces


def test_merge_keeps_both_devices_without_duplicates():
    base = [{"id": "c1", "title": "Кухня", "items": [{"id": "v1", "prompt": "было"}]}]
    extra = [{"id": "c1", "title": "", "items": [{"id": "v1", "prompt": "было"}, {"id": "v2", "prompt": "стало"}]}]
    other = [{"id": "c2", "title": "Фасад", "items": [{"id": "v3", "prompt": "дом"}]}]
    chats, drafts = merge_workspaces(base, {"new": "черновик"}, extra + other, {"new": "новее", "c2": "ещё"})
    by_id = {chat["id"]: chat for chat in chats}
    assert [item["id"] for item in by_id["c1"]["items"]] == ["v1", "v2"]
    assert by_id["c1"]["title"] == "Кухня"
    assert [item["id"] for item in by_id["c2"]["items"]] == ["v3"]
    assert drafts["new"] == "новее"
    assert drafts["c2"] == "ещё"


def test_workspace_is_private_to_the_signed_in_user(monkeypatch):
    saved = {}

    def load(uid):
        row = saved.get(uid)
        if not row:
            return [], {}, None
        return row["chats"], row["drafts"], row["updatedAt"]

    def store(uid, chats, drafts):
        stamp = "t" + str(len(saved) + saved.get(uid, {}).get("n", 0) + 1)
        saved[uid] = {"chats": chats, "drafts": drafts, "updatedAt": stamp, "n": saved.get(uid, {}).get("n", 0) + 1}
        return stamp

    monkeypatch.setattr(main, "_load_workspace", load)
    monkeypatch.setattr(main, "_save_workspace", store)
    monkeypatch.setattr(main, "require_user", lambda request: int(request.headers.get("x-user")))
    client = TestClient(main.app)
    first = client.put("/api/workspace", json={"chats": [{"id": "c1", "title": "Моё", "items": [{"id": "v1", "prompt": "кухня"}]}], "drafts": {"new": "текст"}}, headers={"x-user": "7"})
    assert first.status_code == 200
    assert first.json()["chats"][0]["title"] == "Моё"
    stamp = first.json()["updatedAt"]
    other = client.get("/api/workspace", headers={"x-user": "8"})
    assert other.json()["chats"] == [] and other.json()["drafts"] == {}
    stale = client.put("/api/workspace", json={"chats": [], "drafts": {}, "updatedAt": "old"}, headers={"x-user": "7"})
    assert stale.json()["conflict"] is True
    assert stale.json()["chats"][0]["id"] == "c1"
    fresh = client.put("/api/workspace", json={"chats": [{"id": "c1", "title": "Моё", "items": []}], "drafts": {}, "updatedAt": stamp}, headers={"x-user": "7"})
    assert fresh.json().get("conflict") is not True
    brought = client.post("/api/workspace/migrate", json={"chats": [{"id": "c1", "items": [{"id": "v1", "prompt": "кухня"}, {"id": "v9", "prompt": "ещё"}]}]}, headers={"x-user": "7"})
    assert [item["id"] for item in brought.json()["chats"][0]["items"]] == ["v1", "v9"]
    assert client.get("/api/workspace", headers={"x-user": "8"}).json()["chats"] == []
