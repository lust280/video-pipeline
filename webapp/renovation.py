"""Reference frames and shot plan for a continuous, locked-camera renovation."""
from __future__ import annotations

import base64
import binascii
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from .manifest import ManifestError, normalize

REFERENCE_LABELS = (
    "Original kitchen", "Ready for demolition", "Stripped kitchen",
    "Prepared room", "Cabinets installed", "Island installed", "Finished kitchen",
)

ACTIONS = (
    ("Before", "Hold on the original kitchen. A worker enters, covers the floor and prepares tools. "
     "Keep the original fittings visible throughout this shot."),
    ("Demolition", "Workers visibly unscrew and lift away the old cabinet doors, remove the countertop, "
     "and carry the cabinets out. End on the stripped room."),
    ("Preparation", "Workers patch the walls, roll on primer and prepare the floor. "
     "Keep the walls and floor visibly mid-process until the work is done."),
    ("Cabinet installation", "Show workers lifting each base cabinet into position and fastening it. "
     "Show them raising the wall cabinets and seating the countertop. Keep hands and tools in view."),
    ("Island installation", "Show workers assemble the island base, lift the countertop onto it and "
     "hang the pendant lights. Show the work happening on camera."),
    ("Finished kitchen", "Workers remove the protective covers, wipe the counters and leave. "
     "End with a steady hold on the finished kitchen."),
)


def renovation_manifest(brief: str, duration: int) -> dict:
    if duration not in (36, 40, 45):
        raise ManifestError("Choose 36, 40 or 45 seconds.")
    if not brief.strip():
        raise ManifestError("Describe the renovation.")
    lengths = {36: (5, 7, 5, 8, 7, 4), 40: (6, 7, 6, 8, 8, 5), 45: (6, 8, 7, 9, 9, 6)}
    continuity = (
        "Photoreal renovation timelapse in the exact room shown in the reference frames. "
        "Fixed tripod, identical framing and focal length. Preserve window and door positions, "
        "wall geometry, floor perspective and room scale. Perform physical work on camera, "
        "step by step. Maintain continuity between the supplied first and last frames."
    )
    return normalize({
        "id": "kitchen-renovation",
        "title": brief.strip()[:120],
        "brief": {"prompt": brief, "aspect": "9:16", "fps": 24, "style": continuity},
        "transition": {"type": "fade", "duration_s": 0},
        "scenes": [
            {"id": f"s{i + 1:02}", "title": title, "duration_s": length,
             "prompt": f"{action} Overall renovation brief (apply only details relevant to this shot): {brief}"}
            for i, ((title, action), length) in enumerate(zip(ACTIONS, lengths[duration], strict=True))
        ],
    })


def fixed_camera_manifest(brief: str, actions: list[str]) -> dict:
    if not brief.strip() or len(actions) != 4 or any(not action.strip() for action in actions):
        raise ManifestError("Describe four consecutive renovation stages.")
    plan = normalize({
        "title": brief.strip()[:120],
        "brief": {"prompt": brief, "aspect": "9:16", "fps": 24,
                  "style": "Locked tripod. Identical framing, lighting and background. Subtle local motion."},
        "transition": {"duration_s": 0},
        "scenes": [{"title": f"Stage {i}", "duration_s": 2,
                    "prompt": f"{action} Maintain completed work and all permanent architecture. {brief}"}
                   for i, action in enumerate(actions, 1)],
    })
    plan["fixed_camera"] = True
    plan["existing_gpu_only"] = True
    return plan


def reference_frames(encoded: list[str], labels=REFERENCE_LABELS) -> list[bytes]:
    if len(encoded) != len(labels):
        raise ManifestError(f"Upload all {len(labels)} reference frames.")
    frames = []
    for label, value in zip(labels, encoded, strict=True):
        if len(value) > 1_400_000:
            raise ManifestError(f"{label}: image exceeds the upload limit.")
        try:
            data = base64.b64decode(value, validate=True)
            with Image.open(BytesIO(data)) as image:
                if image.format not in ("JPEG", "PNG", "WEBP") or image.width * image.height > 8_000_000:
                    raise ValueError("unsupported image")
                frame = ImageOps.fit(ImageOps.exif_transpose(image).convert("RGB"), (1080, 1920))
                jpeg = BytesIO()
                frame.save(jpeg, "JPEG", quality=92)
                frames.append(jpeg.getvalue())
        except (ValueError, OSError, binascii.Error, Image.DecompressionBombError) as exc:
            raise ManifestError(f"{label}: upload a valid JPEG, PNG or WebP image.") from exc
    return frames


def save_reference_frames(directory: Path, frames: list[bytes]) -> None:
    for i, frame in enumerate(frames):
        (directory / f"reference-{i}.jpg").write_bytes(frame)


def condition_workflow(workflow: dict, template: dict, start: str, end: str) -> None:
    """Apply the upstream two-pass start/end conditioning to the installed GGUF graph."""
    from copy import deepcopy

    # Node 404 already holds the GGUF graph's sigma schedule.
    for node in ("349", "350", "351", "357", "401", "402", "403", "460", "462", "463", "465"):
        workflow[node] = deepcopy(template[node])
    workflow["466"] = deepcopy(template["404"])
    workflow["401"]["inputs"]["image"] = start
    workflow["402"]["inputs"]["image"] = end
    for node in ("460", "463"):
        workflow[node]["inputs"]["image"] = ["466", 0]
    for node, key in (("340", "video_latent"), ("348", "samples"), ("374", "samples"),
                      ("377", "video_latent"), ("388", "positive"), ("388", "negative"),
                      ("391", "positive"), ("391", "negative")):
        workflow[node]["inputs"][key] = deepcopy(template[node]["inputs"][key])
