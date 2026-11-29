"""Generate short local LTX still passes, then use them as video anchors."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Callable

from .assemble import RenderError, extract_last_frame
from .comfy import ComfyClient, set_inputs


def render_storyboard(
    comfy: ComfyClient, base: dict, image_to_video: dict, scenes: list[dict], brief: dict,
    ffmpeg: str, work: Path, job_id: str, width: int, height: int, timeout: float,
    cancelled: Callable[[], bool], progress: Callable[[float, str], None],
) -> list[tuple[str, str]]:
    """Produce a start and end reference per scene, sharing boundaries across continuous shots."""
    references = []
    previous = None
    count = len(scenes) + 1 + sum(not scene["continue_previous"] for scene in scenes[1:])
    completed = 0

    def still(text: str, anchor: str | None) -> str:
        nonlocal completed
        if cancelled():
            raise RenderError("cancelled")
        progress(0.10 + 0.15 * completed / count, f"Creating reference image {completed + 1}/{count}")
        graph = copy.deepcopy(image_to_video if anchor else base)
        inputs = {
            "900.string_a": text, "356.width": width, "356.height": height, "356.length": 9,
            "366.frames_number": 9, "373.text": "visible filming equipment, accidental camera movement, morphing, duplicate objects", "338.noise_seed": 12000 + completed, "339.noise_seed": 22000 + completed,
        }
        if anchor:
            inputs["401.image"] = anchor
        output = comfy.wait(comfy.submit(set_inputs(graph, inputs)), timeout, cancelled)
        directory = work / f"reference_{completed:02d}"
        directory.mkdir()
        clip = comfy.download_video(output, directory)
        frame = extract_last_frame(ffmpeg, clip, directory / "anchor.jpg", width * 2, height * 2, cancelled)
        uploaded = comfy.upload_image(frame, f"vp-{job_id}-auto-{completed:02d}.jpg")
        completed += 1
        return uploaded

    context = f"Story context: {brief['prompt']} Style: {brief['style']}."
    for scene in scenes:
        action = scene.get("action") or scene["prompt"]
        before = scene.get("before") or f"The moment just before the action begins: {action}"
        after = scene.get("after") or f"The visible result after the action is complete: {action}"
        start = previous if scene["continue_previous"] else None
        if start is None:
            start = still(f"Show a stationary establishing image. Required starting state: {before}. {context}", None)
        end = still(
            f"Required completed visual state: {after}. "
            "Preserve the viewpoint, setting geometry and subject identity from the reference "
            f"unless the scene explicitly calls for a change. {context}",
            start,
        )
        references.append((start, end))
        previous = end
    return references
