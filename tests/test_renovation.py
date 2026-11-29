import base64
from io import BytesIO
import subprocess

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from webapp.assemble import ffmpeg_cmd, join_cut_clips, run
from webapp.comfy import load_workflow
from webapp.config import REPO_ROOT, get_settings
from webapp.main import app
from webapp.manifest import ManifestError
from webapp.preview import find_ffmpeg
from webapp.renovation import condition_workflow, reference_frames, renovation_manifest


@pytest.mark.parametrize("duration", [36, 40, 45])
def test_renovation_plan(duration):
    manifest = renovation_manifest("Keep the window fixed and install oak cabinets.", duration)
    assert len(manifest["scenes"]) == 6
    assert sum(scene["duration_s"] for scene in manifest["scenes"]) == duration
    assert manifest["transition"]["duration_s"] == 0
    assert "fastening" in manifest["scenes"][3]["prompt"]


def test_reference_frames_validate_and_normalise():
    data = BytesIO()
    Image.new("RGB", (120, 200)).save(data, "PNG")
    encoded = base64.b64encode(data.getvalue()).decode()
    images = reference_frames([encoded] * 7)
    assert len(images) == 7
    with Image.open(BytesIO(images[0])) as image:
        assert image.size == (1080, 1920)
        assert image.format == "JPEG"
    with pytest.raises(ManifestError, match="Original kitchen"):
        reference_frames(["not base64"] * 7)


def test_bad_upload_does_not_start_a_job():
    response = TestClient(app).post("/api/renovation-jobs", json={
        "brief": "Install oak cabinets.", "duration": 36, "frames": ["bad"] * 7,
    })
    assert response.status_code == 400


def test_reference_graph_preserves_gguf_and_connects_both_images():
    graph = load_workflow(REPO_ROOT / "webapp/workflows/ltx25_t2v_gguf.api.json")
    template = load_workflow(REPO_ROOT / "skills/ltx25-image-to-video/workflows/ltx25_start_frame_i2v.api.json")
    sigma = graph["404"]
    condition_workflow(graph, template, "before.jpg", "after.jpg")
    assert graph["384"]["class_type"] == "UnetLoaderGGUF"
    assert graph["404"] == sigma
    assert graph["401"]["inputs"]["image"] == "before.jpg"
    assert graph["402"]["inputs"]["image"] == "after.jpg"
    assert graph["374"]["inputs"]["samples"] == ["465", 2]
    for node in graph.values():
        for link in node["inputs"].values():
            if isinstance(link, list) and len(link) == 2 and isinstance(link[0], str):
                assert link[0] in graph


def test_concat_writes_full_length_mp4(tmp_path):
    ffmpeg = find_ffmpeg(get_settings())
    clip = tmp_path / "norm_00.mp4"
    run(ffmpeg_cmd(ffmpeg, "-f", "lavfi", "-i", "color=black:s=64x96:r=24",
                   "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                   "-t", "6", "-c:v", "libx264", "-c:a", "aac", str(clip)))
    mp4 = join_cut_clips(ffmpeg, [clip] * 6, tmp_path / "output.mp4", tmp_path)
    probe = subprocess.run([ffmpeg, "-hide_banner", "-i", str(mp4)],
                           capture_output=True, text=True)
    assert "Duration: 00:00:36." in probe.stderr


@pytest.mark.parametrize("brief, expected", [
    ("36 секунд, ремонт кухни. Рабочие устанавливают остров.", "Рабочие"),
    ("40 seconds, a perfume ad. Then show the glass bottle rotating.", "glass bottle"),
    ("45 seconds, a girl finds a fox. Then they walk through a forest.", "fox"),
])
def test_universal_plan_keeps_requested_subject_and_duration(monkeypatch, brief, expected):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    response = TestClient(app).post("/api/video-plan", json={"manifest": brief})
    assert response.status_code == 200
    result = response.json()
    assert result["method"] == "local"
    plan = result["plan"]
    assert plan["brief"]["length_s"] == int(brief[:2])
    assert all(scene["stage"] == "generic" for scene in plan["scenes"])
    assert any(expected in scene["prompt"] for scene in plan["scenes"])


def test_explicit_russian_scene_lines_keep_their_timing(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    response = TestClient(app).post("/api/video-plan", json={
        "manifest": "16:9\nСцена 1 (0–6 с): Лиса идёт по лесу.\nСцена 2 (6–12 с): Лиса садится."
    })
    result = response.json()
    assert result["method"] == "supplied"
    assert result["plan"]["brief"]["length_s"] == 12
    assert result["plan"]["brief"]["aspect"] == "16:9"


def test_optional_model_planner_preserves_original_brief_and_new_location(monkeypatch):
    import json
    from webapp import planner

    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            content = {"title": "Fox story", "brief": {"aspect": "9:16"}, "scenes": [
                {"title": "Forest", "prompt": "A fox crosses a forest", "duration_s": 6},
                {"title": "Town", "prompt": "A girl opens a door", "duration_s": 6, "continue_previous": False},
            ]}
            return {"choices": [{"message": {"content": json.dumps(content)}}]}

    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    monkeypatch.setattr(planner.requests, "post", lambda *args, **kwargs: Response())
    plan, method = planner.plan_video("Лиса в лесу, затем девочка в городе, 12 секунд.")
    assert method == "model"
    assert plan["brief"]["prompt"].startswith("Лиса")
    assert plan["scenes"][1]["continue_previous"] is False
    assert plan["scenes"][1]["prompt"] == "A girl opens a door"


def test_timed_scene_keeps_separate_before_action_after():
    from webapp.manifest import load_and_normalize

    plan = load_and_normalize("Same kitchen, 9:16.\n"
                              "Scene 1 (0-6s): Before: bare island base | Action: lower the slab | After: slab fitted")
    scene = plan["scenes"][0]
    assert (scene["before"], scene["action"], scene["after"]) == ("bare island base", "lower the slab", "slab fitted")
    assert scene["prompt"].endswith("lower the slab")


def test_soundtrack_replaces_audio_and_keeps_video_duration(tmp_path):
    from webapp.soundtrack import add_soundtrack

    ffmpeg = find_ffmpeg(get_settings())
    src, out = tmp_path / "silent.mp4", tmp_path / "finished.mp4"
    run(ffmpeg_cmd(ffmpeg, "-f", "lavfi", "-i", "color=s=64x96:r=24:d=3",
                   "-c:v", "libx264", str(src)))
    add_soundtrack(ffmpeg, src, out, 3)
    probe = subprocess.run([ffmpeg, "-hide_banner", "-i", str(out)], capture_output=True, text=True)
    assert "Duration: 00:00:03.00" in probe.stderr
    assert "Video: h264" in probe.stderr and "Audio: aac" in probe.stderr
    decoded = subprocess.run([ffmpeg, "-v", "error", "-i", str(out), "-vn",
                              "-ac", "1", "-ar", "22050", "-f", "s16le", "pipe:1"],
                             check=True, capture_output=True).stdout
    assert all(any(decoded[offset:offset + 22050]) for offset in (0, 22050, 44100, 66150, 88200))
