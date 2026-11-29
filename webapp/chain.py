"""Locked-camera scene chaining: text-to-video for scene 1, then image-to-video from the last frame."""
from __future__ import annotations

CONSISTENCY_PREFIX = (
    "The exact same kitchen and room throughout, same layout, same window and door positions, "
    "same floor and walls, identical camera position and focal length, fixed locked tripod, "
    "static camera, no pan, no tilt, no zoom, no camera movement, photorealistic, "
    "no people, no faces, no hands, no workers. "
)

NEGATIVE_PROMPT = (
    "camera movement, camera pan, camera tilt, zoom, handheld, dolly, orbit, tracking shot, "
    "different room, different kitchen, layout change, wall moving, window moving, "
    "morphing, warping, melting, people, person, human, man, woman, child, worker, "
    "hands, face, body, crowd, cartoon, anime, pc game, console game, video game, "
    "childish, ugly, blurry, distorted, watermark, text, subtitles"
)

I2V_NODES = ("LoadImage", "LTXVPreprocess", "LTXVImgToVideoInplace")


def scene_prompt(brief: dict, scene: dict, *, chained: bool = False, index: int = 0) -> str:
    """Build the positive prompt. Chained scenes (index > 0) stress continuity from the start frame."""
    body = ((f"{brief.get('style')}. " if brief.get("style") else "") + (scene.get("prompt") or "")).strip()
    if chained and index > 0:
        lead = (
            "Continue from the start frame of this exact kitchen. "
            "Change only what this shot describes. Keep the room, window, and camera locked. "
        )
        return f"{CONSISTENCY_PREFIX}{lead}{body}".strip()
    return f"{CONSISTENCY_PREFIX}{body}".strip()
