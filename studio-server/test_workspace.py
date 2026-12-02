from fastapi.testclient import TestClient

import main
from main import merge_workspaces


def test_missing_workspace_has_no_stamp_so_the_first_save_can_land():
    chats, drafts, stamp = main._opened_workspace(None)
    assert chats == [] and drafts == {} and stamp is None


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


def _memory_workspace(monkeypatch):
    saved = {}

    def load(uid):
        row = saved.get(uid)
        if not row:
            return [], {}, None
        return row["chats"], row["drafts"], row["updatedAt"]

    def edit(uid, editor):
        row = saved.get(uid) or {"chats": [], "drafts": {}, "updatedAt": None, "n": 0}
        replacement = editor(list(row["chats"]), dict(row["drafts"]), row["updatedAt"])
        if replacement is None:
            saved[uid] = row
            return row["chats"], row["drafts"], row["updatedAt"]
        chats, drafts = replacement
        stamp = "t" + str(row.get("n", 0) + 1)
        saved[uid] = {"chats": chats, "drafts": drafts, "updatedAt": stamp, "n": row.get("n", 0) + 1}
        return chats, drafts, stamp

    monkeypatch.setattr(main, "_load_workspace", load)
    monkeypatch.setattr(main, "_edit_workspace", edit)
    return saved


def test_workspace_is_private_to_the_signed_in_user(monkeypatch):
    _memory_workspace(monkeypatch)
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


def test_remembered_job_keeps_chats_already_saved(monkeypatch):
    saved = _memory_workspace(monkeypatch)
    main.remember_workspace_job(7, "a", "первый ролик", 5, "video")
    main.remember_workspace_job(7, "b", "второй ролик", 10, "transform")
    main.remember_workspace_job(7, "a", "первый ролик", 5, "video")
    assert [chat["id"] for chat in saved[7]["chats"]] == ["b", "a"]
    assert saved[7]["chats"][0]["items"][0]["mode"] == "transform"
