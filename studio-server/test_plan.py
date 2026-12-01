import asyncio
import os

import httpx
from fastapi.testclient import TestClient

import main
from main import credit_cost
from planner import TEMPLATES, create_plan, credits_for, snap_seconds


def test_plan_cost_matches_generation_rule():
    for seconds in (5, 10, 15, 30, 60):
        assert credits_for(seconds) == credit_cost(seconds)
        assert snap_seconds(seconds) == seconds
    assert snap_seconds(7) == 5
    assert snap_seconds(12) == 10
    assert snap_seconds("nope") == 10


def test_plan_without_llm_key(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)

    def fail(*args, **kwargs):
        raise AssertionError("template planner must not call the network")

    monkeypatch.setattr(httpx.AsyncClient, "post", fail)
    plan = asyncio.run(create_plan(idea="Сними ремонт комнаты на кухне"))
    assert plan["source"] == "template"
    assert plan["template"] == "room"
    assert plan["mode"] == "transform"
    assert plan["pipeline"] == "clip"
    assert plan["director"] == {"available": False, "mode": "director"}
    assert plan["credits"] == plan["clips"] == credit_cost(plan["seconds"])
    assert plan["frames"]["before"] and plan["frames"]["after"]
    assert len(plan["stages"]) >= 2

    door = asyncio.run(create_plan(template_id="door"))
    assert door["template"] == "door"
    assert door["seconds"] == 5
    assert door["credits"] == 1
    assert door["mode"] == "video"


def test_plan_uses_llm_when_key_is_set(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_MODEL", "cheap-test")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
    seen = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": """
                {"title":"Светлая кухня","seconds":15,"stages":["Было","Стало"],
                 "before":"Старая кухня","after":"Новая кухня",
                 "prompt":"Кухня до и после ремонта","mode":"director"}
            """}}]}

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, headers, json):
            seen["url"] = url
            seen["auth"] = headers["Authorization"]
            seen["model"] = json["model"]
            return Response()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    plan = asyncio.run(create_plan(idea="Обнови кухню"))
    assert seen["url"] == "https://llm.example/v1/chat/completions"
    assert seen["auth"] == "Bearer test-key"
    assert seen["model"] == "cheap-test"
    assert plan["source"] == "llm"
    assert plan["title"] == "Светлая кухня"
    assert plan["seconds"] == 15
    assert plan["credits"] == 3
    assert plan["mode"] == "transform"
    assert plan["pipeline"] == "clip"
    assert "test-key" not in str(plan)


def test_plan_falls_back_when_llm_fails(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test-key")

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, *args, **kwargs):
            raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    plan = asyncio.run(create_plan(idea="Реклама товара на столе"))
    assert plan["source"] == "template"
    assert plan["template"] == "product"
    assert plan["credits"] == credit_cost(plan["seconds"])


def test_plan_endpoint_does_not_bill(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("planning must not touch the database or the GPU")

    monkeypatch.setattr(main, "connect", unexpected)
    monkeypatch.setattr(main, "pod_request", unexpected)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    client = TestClient(main.app)
    assert client.post("/api/plan", json={"idea": "аноним"}).status_code == 401
    monkeypatch.setattr(main, "require_user", lambda request: 1)
    empty = client.post("/api/plan", json={})
    assert empty.status_code == 400
    listed = client.get("/api/plan/templates")
    assert listed.status_code == 200
    assert {item["id"] for item in listed.json()["templates"]} == set(TEMPLATES)
    made = client.post("/api/plan", json={"template": "facade", "idea": "серый дом", "seconds": 30})
    assert made.status_code == 200
    plan = made.json()["plan"]
    assert plan["mode"] == "transform"
    assert plan["credits"] == credit_cost(plan["seconds"])
    assert plan["pipeline"] == "clip"
    assert os.environ.get("LLM_API_KEY", "") != "sk-live"


TIMED_PROMPT = (
    "35-second vertical video.\n0-5s: wrecked house.\n5-10s: trash disappears.\n10-15s: new roof.\n"
    "15-20s: siding painted.\n20-25s: concrete driveway.\n25-30s: green lawn.\n30-35s: drone shot rises."
)


def test_timed_prompt_sets_length_and_35_is_not_snapped_to_30():
    from planner import timed_seconds
    assert timed_seconds(TIMED_PROMPT) == 35
    assert timed_seconds("0-5 с: а. 5-12 с: б.") == 15  # rounded up to 5
    assert timed_seconds("0-5s: a. 5-100s: b") == 0  # a 95 s stage is not a timeline stage
    assert timed_seconds("просто ремонт, 10-15 минут") == 0
    assert timed_seconds("0-90 s: a. 90-120 s: b") == 0
    assert timed_seconds("0-30s: a. 30-60s: b. 60-90s: c") == 60  # capped
    assert snap_seconds(35) == 35
    assert snap_seconds(25) == 25
    assert snap_seconds(7) == 5 and snap_seconds(12) == 10


def test_revision_context_does_not_lengthen_the_clip():
    from planner import generation_seconds, request_portion
    wrapped = "Requested change: make the door red\nVideo context: " + TIMED_PROMPT
    assert request_portion(wrapped) == "Requested change: make the door red"
    assert generation_seconds(5, wrapped) == 5
    assert generation_seconds(5, TIMED_PROMPT) == 35
    assert generation_seconds(10, TIMED_PROMPT, locked=True) == 10


def test_plan_follows_timed_prompt_even_when_ui_asked_for_30(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    plan = asyncio.run(create_plan(idea=TIMED_PROMPT, seconds=30))
    assert plan["seconds"] == 35
    assert plan["clips"] == plan["credits"] == credit_cost(35) == 7


def test_matched_template_keeps_final_camera_instruction():
    from planner import template_plan_for_idea

    idea = "Восстанови фасад дома. " + "Сохраняй окна и крыши соседей. " * 24 + "В конце облети готовый дом дроном."
    plan = template_plan_for_idea(idea)
    assert plan["template"] == "facade"
    assert plan["prompt"].startswith(idea)


def test_exterior_drone_reveal_does_not_select_door_template():
    from planner import template_plan_for_idea

    plan = template_plan_for_idea("Восстанови фасад, уложи дорожку к двери. Финал — пролёт дрона вокруг дома.")
    assert plan["template"] == "facade"
    assert template_plan_for_idea("Камера летит через дверной проём")["template"] == "door"
    assert template_plan_for_idea("Пролёт дрона над морем")["template"] is None


def test_short_idea_is_not_hidden_inside_a_longer_word():
    from planner import idea_missing_from_prompt
    assert idea_missing_from_prompt("сад", "Ремонт фасада дома")
    assert not idea_missing_from_prompt("Дом", "Покажи дом с улицы")
    assert not idea_missing_from_prompt("фасад", "Ремонт ФАСАД дома")


def test_llm_plan_keeps_user_camera_and_final_instructions(monkeypatch):
    import planner

    async def summarize(idea, fallback):
        return {**fallback, "prompt": "Общий план дома после ремонта.", "source": "llm"}

    monkeypatch.setattr(planner, "llm_plan", summarize)
    idea = "Восстанови фасад. Камера всё время неподвижна. В финале облети тот же дом дроном."
    plan = asyncio.run(planner.create_plan(idea=idea))
    assert plan["source"] == "llm"
    assert plan["prompt"].startswith(idea)
    assert "Общий план дома после ремонта." in plan["prompt"]
