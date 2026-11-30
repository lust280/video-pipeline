import base64
from io import BytesIO

from PIL import Image
import pytest

from webapp.manifest import ManifestError
from webapp.renovation import transition_plan


def sample_frame(color):
    data = BytesIO()
    Image.new("RGB", (192, 108), color).save(data, "PNG")
    return base64.b64encode(data.getvalue()).decode()


def test_kandinsky_preserves_frame_order_and_builds_eight_transitions():
    frames = [sample_frame((i * 25, 30, 70)) for i in range(9)]
    actions = [f"Step {i}" for i in range(8)]
    plan, images = transition_plan("Renovate the bakery", frames, actions)

    assert plan["brief"]["length_s"] == 40
    assert [scene["duration_s"] for scene in plan["scenes"]] == [5] * 8
    for i, scene in enumerate(plan["scenes"]):
        assert scene["prompt"].endswith(actions[i])
    for i, frame in enumerate(images):
        with Image.open(BytesIO(frame)) as image:
            assert image.size == (1080, 1920)
            assert abs(image.getpixel((540, 960))[0] - i * 25) <= 3


def test_kandinsky_rejects_mismatched_transition_actions():
    frame = sample_frame((0, 0, 0))
    with pytest.raises(ManifestError, match="one action per transition"):
        transition_plan("Renovate the bakery", [frame, frame], ["first", "extra"])
