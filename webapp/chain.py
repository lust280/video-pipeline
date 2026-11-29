"""Locked-camera scene chaining: text-to-video for scene 1, then image-to-video from the last frame."""
from __future__ import annotations

NEGATIVE_PROMPT = "warping, unintended morphing, blurry, distorted, watermark, unintended text, visible filming equipment"

I2V_NODES = ("LoadImage", "LTXVPreprocess", "LTXVImgToVideoInplace")


def scene_prompt(brief: dict, scene: dict, *, chained: bool = False, index: int = 0) -> str:
    """Build the positive prompt. Chained scenes (index > 0) stress continuity from the start frame."""
    body = ((f"{brief.get('style')}. " if brief.get("style") else "") + (scene.get("prompt") or "")).strip()
    if chained and index > 0:
        return ("Continue from the supplied frame. Preserve the subjects and details that the scene "
                "does not ask to change. " + body).strip()
    return body
