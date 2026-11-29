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
