from fastapi.testclient import TestClient

import main
from director import (
    CLIP_USD,
    allowed_still_reference,
    still_url,
    apply_director,
    postprocess_available,
    assembly_timeline,
    director_enabled,
    ffmpeg_command,
    ffmpeg_filter,
    film_quote,
    scene_prompts,
    still_count,
)
from planner import create_plan
import asyncio


def test_film_quote_and_timeline():
    assert still_count(["a", "b"]) == 4
    assert still_count(["a"] * 9) == 6
    quote = film_quote(5)
    assert quote["stills"] == 5
    assert quote["clips"] == 4
    assert quote["credits"] == 9
    assert quote["clipCredits"] == 4
    assert quote["stillCredits"] == 5
    assert quote["estimatedClipUsd"] == round(4 * CLIP_USD, 2)
    timeline = assembly_timeline(5)
    assert timeline["hook"] == 1.5
    assert 30 <= timeline["total"] <= 40
    assert "setpts=1.15*PTS" in ffmpeg_filter(5)
    command = ffmpeg_command(["before.png", "c0.mp4", "c1.mp4", "c2.mp4", "c3.mp4", "after.png"], "out.mp4", 5)
    from director import ffmpeg_binary
    import os
    import subprocess
    binary = ffmpeg_binary()
    assert os.path.isfile(binary)
    assert command[0] == binary
    version = subprocess.run([binary, "-version"], capture_output=True, text=True, timeout=20)
    assert version.returncode == 0
    assert "ffmpeg version" in version.stdout.lower()
    assert "-r" in command and "30" in command
    assert director_enabled() is False
    assert postprocess_available()["available"] is False


def test_scene_prompts_share_seed_and_chain():
    prompts = scene_prompts({
        "prompt": "Кухня",
        "stages": ["a", "b", "c", "d", "e"],
        "scene": {"room": "кухня с окном", "character": "тот же хозяин"},
    }, seed=42)
    assert len(prompts) == 5
    assert all(item["seed"] == 42 for item in prompts)
    assert prompts[0]["referenceIndex"] is None
    assert [item["referenceIndex"] for item in prompts[1:]] == [0, 1, 2, 3]
    assert all("Кухня" in item["prompt"] for item in prompts)
    assert all("кухня с окном" in item["prompt"] and "тот же хозяин" in item["prompt"] for item in prompts)
    assert len({item["prompt"].split("Этап:")[0] for item in prompts}) == 1
    assert all(item["width"] == 1280 and item["height"] == 720 for item in prompts)


def test_director_plan_keeps_generation_mode():
    plan = asyncio.run(create_plan(template_id="room", pipeline="director"))
    assert plan["pipeline"] == "director"
    assert plan["mode"] == "transform"
    assert plan["credits"] == film_quote(plan["stills"])["credits"]
    assert plan["director"]["mode"] == "director"
    assert plan["director"]["available"] is False
    priced = apply_director({"title": "X", "prompt": "X", "stages": ["a", "b", "c", "d"], "mode": "video"})
    assert priced["credits"] == 7


def test_director_still_stays_off_without_flag(monkeypatch):
    monkeypatch.delenv("DIRECTOR_ENABLED", raising=False)
    monkeypatch.setattr(main, "require_user", lambda request: 1)

    def unexpected(*args, **kwargs):
        raise AssertionError("a disabled director must not call the pod or the database")

    monkeypatch.setattr(main, "pod_request", unexpected)
    monkeypatch.setattr(main, "connect", unexpected)
    client = TestClient(main.app)
    status = client.get("/api/director")
    assert status.status_code == 200
    assert status.json()["available"] is False
    assert status.json()["quote"]["credits"] == 9
    denied = client.post("/api/director/stills", json={"plan": {"stages": ["a", "b", "c", "d"]}, "seed": 7})
    assert denied.status_code == 503
    assert allowed_still_reference("http://evil.test/still.png", "https://pod.example") is None
    assert allowed_still_reference("https://pod.example/media/a.png", "https://pod.example") == "https://pod.example/media/a.png"
    assert still_url({"id": "job"}) is None
    assert still_url({"state": "done", "url": "https://pod.example/a.png"}) == "https://pod.example/a.png"
    assert still_url({"state": "error", "url": "https://pod.example/a.png"}) is None
