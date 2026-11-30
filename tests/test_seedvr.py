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
