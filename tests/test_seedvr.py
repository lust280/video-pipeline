from fractions import Fraction

import pytest

from webapp.assemble import RenderError
from webapp.comfy import load_workflow
from webapp.seedvr import WORKFLOW, graph_for


def worker_info():
    nodes = {entry["class_type"]: {"input": {"required": {}}}
             for entry in load_workflow(WORKFLOW).values()}
    nodes["UNETLoader"]["input"]["required"]["unet_name"] = [["seedvr2_3b_int8_convrot.safetensors"]]
    nodes["VAELoader"]["input"]["required"]["vae_name"] = [["seedvr2_ema_vae_fp16.safetensors"]]
    nodes.update({"RIFE VFI": {"input": {"required": {"dtype": []}}}, "VHS_VideoCombine": {}})
    return nodes


def test_upscale_graph_uses_rife_and_lossless_output():
    graph = graph_for("shot.mkv", "result", 1080, 3, Fraction(24), worker_info())
    assert graph["1"]["inputs"]["file"] == "shot.mkv"
    assert graph["111"]["inputs"]["resize_type.height"] == 1920
    assert graph["131"]["inputs"]["frames"] == ["113", 0]
    assert "torch_compile" not in graph["131"]["inputs"]
    assert graph["132"]["inputs"]["frame_rate"] == 72
    assert graph["132"]["inputs"]["format"] == "video/ffv1-mkv"
    assert "130" not in graph


def test_upscale_checks_worker_before_submitting():
    info = worker_info()
    del info["RIFE VFI"]
    with pytest.raises(RenderError, match="RIFE VFI"):
        graph_for("shot.mkv", "result", 2160, 2, Fraction(30), info)


def test_window_cores_cover_source_once():
    from webapp.seedvr import windows

    for frame_count in (1, 8, 17, 18, 25, 26, 60, 1140):
        layout = list(windows(frame_count, 25, 8))
        indexes = []
        for window in layout:
            assert window.keep_from >= 0
            assert window.keep_from + window.keep_count <= window.read <= 25
            first = window.start + window.keep_from
            indexes.extend(range(first, first + window.keep_count))
        assert indexes == list(range(frame_count))


@pytest.mark.parametrize("field,replacement", [("fps", 60), ("width", 2160), ("chunk_size", 33),
                                               ("overlap", 4), ("source_sha256", "new")])
def test_state_invalidates_when_plan_changes(tmp_path, field, replacement):
    from webapp.seedvr import checkpoint_state, write_state

    path = tmp_path / "state.json"
    plan = {"fps": 30, "width": 1080, "chunk_size": 25, "overlap": 8, "source_sha256": "old"}
    state = checkpoint_state(path, plan)
    state["chunks"]["0"] = 25
    write_state(path, state)
    assert checkpoint_state(path, plan)["chunks"] == {"0": 25}
    assert checkpoint_state(path, {**plan, field: replacement})["chunks"] == {}


def test_unreachable_comfy_rejected(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from webapp import seedvr
    from webapp.comfy import ComfyError

    settings = SimpleNamespace(comfy_url_ok=lambda: True, comfyui_url="http://example.invalid:8188",
                               comfyui_token="", comfy_verify_tls=True, comfy_ready_timeout_s=121)
    client = Mock()
    client.wait_ready.side_effect = ComfyError("endpoint unavailable")
    monkeypatch.setattr(seedvr, "ComfyClient", lambda *args: client)
    with pytest.raises(RenderError, match="COMFY_READY_TIMEOUT_S"):
        seedvr.get_comfy(settings)
    client.wait_ready.assert_called_once_with(121, None)


def test_restore_reuses_remote_checkpoint_and_rejects_truncated_chunk(tmp_path, monkeypatch):
    import shutil
    import subprocess
    from types import SimpleNamespace

    from webapp import seedvr

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe are required")

    source = tmp_path / "source.mp4"
    # Distinct luma in every frame exposes a dropped, repeated or misplaced frame.
    gray = bytes(v for index in range(61) for v in [20 + index * 3] * (18 * 32))
    subprocess.run([ffmpeg, "-v", "error", "-f", "rawvideo", "-pix_fmt", "gray",
                    "-s", "18x32", "-r", "30", "-i", "-", "-c:v", "libx264",
                    "-pix_fmt", "yuv420p", "-crf", "0", str(source)],
                   input=gray, check=True)

    class Storage:
        def __init__(self):
            self.data = {}

        def load(self, key, index, destination):
            contents = self.data.get((key, index))
            if contents is None:
                return False
            destination.write_bytes(contents)
            return True

        def save(self, key, index, source):
            self.data[key, index] = source.read_bytes()

    class Worker:
        base = "http://localhost"
        s = None

        def object_info(self):
            return {}

        def post(self, url, files, data, timeout):
            name, stream, _ = files["image"]
            self.input = stream.read()
            self.name = name.removesuffix(".mkv")
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"name": name})

        def submit(self, graph):
            return "fake"

        def wait(self, *args):
            return {"outputs": {"132": {"gifs": [
                {"filename": self.name + ".mkv", "subfolder": "", "type": "temp"},
            ]}}}

        def _get(self, *args, **kwargs):
            from contextlib import nullcontext
            return nullcontext(SimpleNamespace(
                raise_for_status=lambda: None,
                iter_content=lambda _: [self.input if len(calls) != 2 else self.input[:300]],
            ))

    worker = Worker()
    worker.s = worker
    calls = []

    def graph(name, *args):
        if name != "probe.mp4":
            calls.append(name)
        return {}

    monkeypatch.setattr(seedvr, "graph_for", graph)
    monkeypatch.setattr(seedvr, "get_comfy", lambda *args: worker)
    monkeypatch.setattr(seedvr, "find_ffmpeg", lambda settings: ffmpeg)
    settings = SimpleNamespace(shot_timeout_s=60)
    storage = Storage()
    first = tmp_path / "first"
    first.mkdir()
    with pytest.raises(RenderError, match="chunk 2"):
        seedvr.restore(source, first / "out.mp4", settings, "first", 1080, 30,
                       lambda *args: None, lambda: False, storage=storage)
    assert (first / "source-1.mkv").exists()
    assert (first / "enhanced-1.mkv.part").exists()
    assert len(storage.data) == 1

    retry = tmp_path / "retry"
    retry.mkdir()
    result = retry / "out.mp4"
    seedvr.restore(source, result, settings, "retry", 1080, 30,
                   lambda *args: None, lambda: False, storage=storage)
    assert [name.split("-")[2] for name in calls] == ["0", "1", "1", "2", "3"]
    assert len(set(calls)) == len(calls)
    assert seedvr.decoded_frames(result) == 61

    def luma(path):
        frames = subprocess.check_output([ffmpeg, "-v", "error", "-i", str(path),
                                         "-f", "rawvideo", "-pix_fmt", "gray", "-"])
        return [frames[i] for i in range(0, len(frames), 18 * 32)]

    assert len(luma(result)) == len(luma(source))
    assert max(abs(a - b) for a, b in zip(luma(result), luma(source), strict=True)) <= 2

    def no_gpu(*args):
        pytest.fail("A fully checkpointed job should assemble without contacting a GPU")

    monkeypatch.setattr(seedvr, "get_comfy", no_gpu)
    seedvr.restore(source, result, settings, "retry", 1080, 30,
                   lambda *args: None, lambda: False)
    assert seedvr.decoded_frames(result) == 61
