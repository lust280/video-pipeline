"""Generate a shared room composition and edit it into seven renovation states."""
from __future__ import annotations

import base64
import os
from typing import Callable

import requests

from .assemble import RenderError
from .manifest import ManifestError
from .renovation import reference_frames

STATES = (
    "Before work: dated cabinets and counters, worn floor, open center, no island.",
    "Ready for demolition: original cabinets and counters still in place, floor protection and tools laid out, no island.",
    "After demolition: cabinets and counters removed, exposed wall surfaces, cleanup underway, no island.",
    "Prepared for installation: patched and painted walls, finished flooring, no cabinets, no island.",
    "Cabinet installation complete: perimeter cabinets and counters in place, center completely clear for the island.",
    "Island freshly installed: same cabinets and same finished island as the reference, minor protective coverings and tools.",
    "Finished reveal: spacious renovated kitchen with the requested finishes and a correctly sized island with visible walkways.",
)


def image_api_key() -> str:
    return os.environ.get("VIDEO_IMAGE_API_KEY", "").strip()


def generate_references(brief: str, progress: Callable[[float, str], None],
                        cancelled: Callable[[], bool]) -> list[bytes]:
    key = image_api_key()
    if not key:
        raise ManifestError("Automatic reference images are not configured.")
    headers = {"Authorization": f"Bearer {key}"}
    settings = {"model": "gpt-image-1", "size": "1024x1536", "quality": "medium", "output_format": "jpeg"}
    layout = ("Vertical photoreal architectural photograph, single wide stationary view from the doorway. "
              "Fit the window, doorway, room corners and clear island walkways inside the central 9:16 crop. "
              "No people, text, tripod or filming equipment in these reference stills. ")
    root = "https://api.openai.com/v1/images"
    try:
        if cancelled():
            raise RenderError("cancelled")
        progress(0.0, "Creating the finished kitchen reference (1/7)")
        response = requests.post(f"{root}/generations", headers=headers, timeout=(10, 180),
                                 json={**settings, "prompt": f"{layout}{STATES[-1]} Design brief: {brief}"})
        response.raise_for_status()
        final = response.json()["data"][0]["b64_json"]
        # Validate the anchor before using it as the basis of six edits.
        anchor = base64.b64decode(final, validate=True)
        frames = []
        for index, state in enumerate(STATES[:-1], 2):
            if cancelled():
                raise RenderError("cancelled")
            progress((index - 1) / 7, f"Editing the shared kitchen reference ({index}/7)")
            response = requests.post(
                f"{root}/edits", headers=headers, timeout=(10, 180),
                files={"image": ("finished.jpg", anchor, "image/jpeg")},
                data={**settings, "input_fidelity": "high", "prompt": (
                    f"{layout} Edit this exact kitchen to the following renovation state. "
                    "Preserve the camera position, field of view, window, doors, room dimensions and wall geometry. "
                    f"Change only the construction state: {state} Finished design brief: {brief}"
                )},
            )
            response.raise_for_status()
            frames.append(response.json()["data"][0]["b64_json"])
        if cancelled():
            raise RenderError("cancelled")
        return reference_frames([*frames, final], max_encoded_size=8_000_000)
    except requests.HTTPError as exc:
        raise ManifestError(f"Reference image service returned HTTP {exc.response.status_code}.") from exc
    except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as exc:
        raise ManifestError("Could not generate the reference images. The GPU render was not started.") from exc
