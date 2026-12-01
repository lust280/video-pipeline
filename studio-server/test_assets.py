import base64

import pytest

import asyncio

from assets import parse_asset
from director import scene_prompts
from planner import create_plan


def png(n: int = 8) -> str:
    return "data:image/png;base64," + base64.b64encode(b"\x89PNG" + b"x" * n).decode()


def test_parse_asset_accepts_png():
    kind, name, content_type, data = parse_asset({"kind": "character", "name": "Хозяин", "dataUrl": png()})
    assert kind == "character"
    assert name == "Хозяин"
    assert content_type == "image/png"
    assert data.startswith(b"\x89PNG")


def test_parse_asset_rejects_bad_input():
    with pytest.raises(ValueError):
        parse_asset({"name": "A", "dataUrl": "data:text/plain;base64,YQ=="})
    with pytest.raises(ValueError):
        parse_asset({"kind": "video", "name": "A", "dataUrl": png()})
    with pytest.raises(ValueError):
        parse_asset({"kind": "logo", "name": "", "dataUrl": png()})


def test_first_still_can_reference_an_asset():
    prompts = scene_prompts({
        "prompt": "Кухня",
        "stages": ["a", "b", "c", "d"],
        "scene": {"room": "кухня", "character": "хозяин", "assetId": 12},
    }, seed=3)
    assert prompts[0]["referenceAssetId"] == 12
    assert all(item["referenceAssetId"] in {12, None} for item in prompts)
    assert prompts[1]["referenceAssetId"] is None
    plan = asyncio.run(create_plan(template_id="room", scene={"assetId": 4, "character": "хозяин"}))
    assert plan["scene"]["assetId"] == 4
    assert plan["scene"]["character"] == "хозяин"
