"""Pod stills endpoint to paste into /workspace/t2v/t2v.py.

This file is not running on the pod. GET https://4x64rlqm554zsm-19123.proxy.runpod.net/stills
returned HTTP 403 from the studio environment, so the route was not verified and
this process must not restart the pod.

Contract the studio server calls when DIRECTOR_ENABLED=1:

    POST /stills
    {
      "prompt": "shared scene + stage",
      "seed": 12345,
      "reference": null or "https://.../previous.png",
      "width": 1280,
      "height": 720
    }
    -> {"id": "<job>"}

    GET /stills/<id>
    -> {"state": "done", "url": "https://.../still.png"}

Wire `render_still` to the FLUX still path already on the pod. Prefer img2img
or IP-Adapter from `reference` when that pipeline exists. If it does not, keep
the same prompt and seed for every still (the studio server already sends one
shared seed and the locked scene text).

Do not handle mode=transform here. Transitions stay on the existing route:

    POST /generate {"prompt", "seconds": 5, "mode": "transform", "before": "<still url>", "after": "<next still url>"}

Deploy only when the pod queue is empty:

    bash /workspace/t2v/start_api.sh

Do not pkill the API.
"""

from __future__ import annotations

import uuid
from typing import Any

STILLS: dict[str, dict[str, Any]] = {}


def render_still(prompt: str, seed: int, reference: str | None, width: int, height: int) -> str:
    """Replace this body with the pod's FLUX call. Return a URL the studio can fetch."""
    raise NotImplementedError(
        "Connect this function to the pod FLUX still pipeline before enabling DIRECTOR_ENABLED."
    )


def mount_stills(app) -> None:
    @app.post("/stills")
    def create_still(body: dict) -> dict[str, str]:
        job_id = uuid.uuid4().hex
        url = render_still(
            str(body.get("prompt") or ""),
            int(body.get("seed") or 0),
            body.get("reference"),
            int(body.get("width") or 1280),
            int(body.get("height") or 720),
        )
        STILLS[job_id] = {"state": "done", "url": url}
        return {"id": job_id}

    @app.get("/stills/{job_id}")
    def read_still(job_id: str) -> dict[str, str]:
        return STILLS.get(job_id) or {"state": "error", "url": ""}
