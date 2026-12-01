"""Director film quote, still prompts, and ffmpeg assembly plan.

The pod at POD_API_BASE was not readable from this environment (HTTP 403 on
GET / and GET /stills). Stills generation stays behind DIRECTOR_ENABLED until
the owner deploys studio-server/pod/stills_endpoint.py onto the pod.
"""

from __future__ import annotations

import os
from typing import Any

MIN_STILLS = 4
MAX_STILLS = 6
CLIP_SECONDS = 5
HOOK_SECONDS = 1.5
CLIP_SLOW = 1.15
FPS = 30
TARGET_SECONDS = 35.0
CLIP_USD = 0.09

STYLE_LOCK = (
    "Одна и та же комната и те же персонажи, тот же свет и объектив. "
    "Не меняй планировку, одежду и лица. Без текста в кадре."
)


def director_enabled() -> bool:
    return os.environ.get("DIRECTOR_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def postprocess_available() -> dict[str, Any]:
    """SeedVR2 upscale and RIFE interpolation are not wired.

    The pod API returned HTTP 403 to this environment, and /workspace/t2v/t2v.py
    is not in this repo, so it is not known whether those models are loaded.
    Leave this off until the owner confirms both models on the existing pod.
    """
    return {
        "available": False,
        "steps": ["seedvr2", "rife"],
        "reason": (
            "Апскейл SeedVR2 и интерполяция RIFE не включались: под не ответил на проверку, "
            "а код /workspace/t2v/t2v.py отсюда не виден. Не запускай их, пока не подтверждено, "
            "что обе модели уже есть на этом поде."
        ),
    }


def still_count(stages: list[Any] | None) -> int:
    count = len([step for step in (stages or []) if str(step).strip()])
    if count <= 0:
        count = 5
    return min(MAX_STILLS, max(MIN_STILLS, count))


def film_quote(stills: int) -> dict[str, Any]:
    frames = min(MAX_STILLS, max(MIN_STILLS, int(stills)))
    clips = frames - 1
    still_credits = frames
    clip_credits = clips
    credits = still_credits + clip_credits
    timeline = assembly_timeline(frames)
    return {
        "stills": frames,
        "clips": clips,
        "clipSeconds": CLIP_SECONDS,
        "stillCredits": still_credits,
        "clipCredits": clip_credits,
        "credits": credits,
        "estimatedClipUsd": round(clips * CLIP_USD, 2),
        "assemblySeconds": timeline["total"],
        "note": "1 кредит за каждый кадр и 1 кредит за каждый переход 5 с. Сборка ffmpeg кредиты не списывает.",
    }


def assembly_timeline(stills: int) -> dict[str, float]:
    frames = min(MAX_STILLS, max(MIN_STILLS, int(stills)))
    clips = frames - 1
    body = round(clips * CLIP_SECONDS * CLIP_SLOW, 2)
    remain = round(max(0.0, TARGET_SECONDS - HOOK_SECONDS - body), 2)
    before = round(remain * 0.4, 2)
    after = round(remain - before, 2)
    total = round(HOOK_SECONDS + before + body + after, 2)
    return {
        "hook": HOOK_SECONDS,
        "beforeHold": before,
        "clipOut": round(CLIP_SECONDS * CLIP_SLOW, 2),
        "clips": clips,
        "body": body,
        "afterHold": after,
        "total": total,
        "fps": FPS,
    }


def apply_director(plan: dict[str, Any]) -> dict[str, Any]:
    """Replace the per-clip price with the whole-film price. Generation mode stays video or transform."""
    out = dict(plan)
    quote = film_quote(still_count(out.get("stages")))
    out["pipeline"] = "director"
    out["stills"] = quote["stills"]
    out["clips"] = quote["clips"]
    out["credits"] = quote["credits"]
    out["film"] = quote
    out["director"] = {"available": director_enabled(), "mode": "director"}
    if out.get("mode") not in {"video", "transform"}:
        out["mode"] = "video"
    return out


def scene_lock(plan: dict[str, Any]) -> str:
    scene = plan.get("scene") if isinstance(plan.get("scene"), dict) else {}
    room = str(scene.get("room") or plan.get("room") or "").strip()
    character = str(scene.get("character") or plan.get("character") or "").strip()
    parts = [STYLE_LOCK]
    if room:
        parts.append(f"Комната: {room}.")
    if character:
        parts.append(f"Персонаж: {character}.")
    return " ".join(parts)


def still_url(payload: Any) -> str | None:
    """POST /stills returns an id. The image URL arrives on GET /stills/<id>."""
    if not isinstance(payload, dict):
        return None
    if payload.get("state") in {"error", "failed", "cancelled", "canceled"}:
        return None
    url = payload.get("url")
    return url if isinstance(url, str) and url.strip() else None


def allowed_still_reference(url: str | None, pod_base: str) -> str | None:
    """Only a still URL we got back from this pod. Client-supplied hosts are dropped."""
    if not url or not pod_base:
        return None
    prefix = pod_base.rstrip("/") + "/"
    text = str(url).strip()
    if text.startswith(prefix):
        return text
    return None


def scene_prompts(plan: dict[str, Any], seed: int) -> list[dict[str, Any]]:
    """One locked scene. Still 0 has no reference; each later still points at the previous index."""
    frames = still_count(plan.get("stages"))
    stages = [str(step).strip() for step in (plan.get("stages") or []) if str(step).strip()]
    while len(stages) < frames:
        stages.append(f"Кадр {len(stages) + 1}")
    stages = stages[:frames]
    base = str(plan.get("prompt") or plan.get("title") or "Сцена").strip()
    shared = f"{base} {scene_lock(plan)}".strip()
    prompts = []
    for index, stage in enumerate(stages):
        prompts.append({
            "index": index,
            "seed": int(seed),
            "prompt": f"{shared} Этап: {stage}.",
            "referenceIndex": None if index == 0 else index - 1,
            "referenceAssetId": (plan.get("scene") or {}).get("assetId") if index == 0 else None,
            "width": 1280,
            "height": 720,
        })
    return prompts


def ffmpeg_filter(stills: int) -> str:
    timeline = assembly_timeline(stills)
    # Input 0 is the BEFORE still, 1..clips are transition videos, last is the AFTER still.
    clips = timeline["clips"]
    parts = [
        f"[0:v]scale=1280:720,fps={FPS},tpad=stop_mode=clone:stop_duration={timeline['beforeHold']}[before]",
        f"[0:v]scale=1280:720,fps={FPS},trim=duration={timeline['hook']},setpts=PTS-STARTPTS[hook]",
    ]
    labels = []
    for index in range(clips):
        label = f"c{index}"
        parts.append(
            f"[{index + 1}:v]scale=1280:720,fps={FPS},setpts={CLIP_SLOW}*PTS[{label}]"
        )
        labels.append(f"[{label}]")
    after_index = clips + 1
    parts.append(
        f"[{after_index}:v]scale=1280:720,fps={FPS},loop=loop=-1:size=1:start=0,trim=duration={timeline['afterHold']},setpts=PTS-STARTPTS[after]"
    )
    chain = "[hook][before]" + "".join(labels) + "[after]"
    count = 2 + clips + 1
    parts.append(f"{chain}concat=n={count}:v=1:a=0[v]")
    return ";".join(parts)


def ffmpeg_binary() -> str:
    """Static ffmpeg shipped by imageio-ffmpeg. Render's Python image has no system ffmpeg."""
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def ffmpeg_command(inputs: list[str], output: str, stills: int) -> list[str]:
    command = [ffmpeg_binary(), "-y"]
    for path in inputs:
        command.extend(["-i", path])
    command.extend([
        "-filter_complex", ffmpeg_filter(stills),
        "-map", "[v]",
        "-r", str(FPS),
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        output,
    ])
    return command
