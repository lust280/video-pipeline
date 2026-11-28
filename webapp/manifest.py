"""Manifest parsing and validation for the web app.

The web manifest is a small, human-editable JSON/YAML document:

    id, title, brief{prompt,length_s,aspect,fps,style}, transition{type,duration_s}, scenes[]

Each scene: id, stage, title, caption, duration_s, prompt.  `stage` selects the illustration used
by the CPU preview backend (old|demolition|painting|cabinets|island|reveal|generic).  `prompt` is the
text sent to the text-to-video workflow by the `vast` backend.

`to_director_manifest()` converts it to a manifest for the upstream `video-director` skill, so the same
brief can be run with the full agent pipeline (see README).
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

import yaml

WEBAPP_DIR = Path(__file__).resolve().parent
DEFAULT_MANIFEST_PATH = WEBAPP_DIR / "default_manifest.json"

STAGES = ("old", "demolition", "painting", "cabinets", "island", "reveal", "generic")
TRANSITIONS = (
    "fade", "wipeleft", "wiperight", "slideleft", "slideright", "slideup", "slidedown",
    "dissolve", "circleopen", "smoothleft", "smoothright", "fadeblack", "radial",
)
MIN_TOTAL_S, MAX_TOTAL_S = 3.0, 90.0
MAX_SCENES = 24


class ManifestError(ValueError):
    """Raised with a message that is safe to show to the user."""


def default_manifest() -> dict[str, Any]:
    return json.loads(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))


def parse_manifest(text: str) -> dict[str, Any]:
    """Accept JSON or YAML text. A plain sentence is treated as a one-line prompt and expanded."""
    text = (text or "").strip()
    if not text:
        raise ManifestError("The manifest / prompt is empty.")
    data: Any = None
    if text[0] in "{[":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ManifestError(f"Invalid JSON: {e.msg} (line {e.lineno}, column {e.colno}).") from e
    else:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise ManifestError(f"Invalid YAML: {e}") from e
    if isinstance(data, str):  # free-text prompt
        return expand_prompt(data)
    if not isinstance(data, dict):
        raise ManifestError("The manifest must be a JSON/YAML object (or a plain-text prompt).")
    return data


def expand_prompt(prompt: str) -> dict[str, Any]:
    """Turn a one-line prompt into the default kitchen manifest with the prompt as the brief."""
    m = default_manifest()
    m["brief"]["prompt"] = prompt.strip()
    m["title"] = prompt.strip()[:80]
    return m


def _num(v: Any, name: str, lo: float, hi: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ManifestError(f"{name} must be a number.") from None
    if not (lo <= f <= hi):
        raise ManifestError(f"{name} must be between {lo:g} and {hi:g}.")
    return f


def normalize(data: dict[str, Any]) -> dict[str, Any]:
    """Validate and fill defaults. Returns a new dict; raises ManifestError."""
    m = copy.deepcopy(data)
    brief = m.get("brief") or {}
    if not isinstance(brief, dict):
        raise ManifestError("'brief' must be an object.")
    scenes = m.get("scenes")
    if not isinstance(scenes, list) or not scenes:
        raise ManifestError("'scenes' must be a non-empty list.")
    if len(scenes) > MAX_SCENES:
        raise ManifestError(f"At most {MAX_SCENES} scenes are supported.")

    out_scenes = []
    seen = set()
    for i, s in enumerate(scenes, 1):
        if not isinstance(s, dict):
            raise ManifestError(f"Scene {i} must be an object.")
        sid = str(s.get("id") or f"s{i:02d}")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
            raise ManifestError(f"Scene {i}: id '{sid}' may only contain letters, digits, '-' and '_'.")
        if sid in seen:
            raise ManifestError(f"Duplicate scene id '{sid}'.")
        seen.add(sid)
        stage = str(s.get("stage") or "generic").lower()
        if stage not in STAGES:
            raise ManifestError(f"Scene {sid}: stage '{stage}' is not one of {', '.join(STAGES)}.")
        dur = _num(s.get("duration_s", 5), f"Scene {sid}: duration_s", 1.0, 30.0)
        title = str(s.get("title") or sid).strip()[:80]
        caption = str(s.get("caption") or "").strip()[:160]
        prompt = str(s.get("prompt") or caption or title).strip()
        out_scenes.append(
            {"id": sid, "stage": stage, "title": title, "caption": caption, "duration_s": dur, "prompt": prompt}
        )

    tr = m.get("transition") or {}
    if not isinstance(tr, dict):
        raise ManifestError("'transition' must be an object.")
    ttype = str(tr.get("type") or "fade")
    if ttype not in TRANSITIONS:
        raise ManifestError(f"transition.type must be one of: {', '.join(TRANSITIONS)}.")
    tdur = _num(tr.get("duration_s", 0.5), "transition.duration_s", 0.0, 2.0)
    min_dur = min(s["duration_s"] for s in out_scenes)
    if len(out_scenes) > 1 and tdur >= min_dur:
        raise ManifestError("transition.duration_s must be shorter than the shortest scene.")

    total = sum(s["duration_s"] for s in out_scenes)
    if not (MIN_TOTAL_S <= total <= MAX_TOTAL_S):
        raise ManifestError(f"Total duration is {total:g}s; it must be between {MIN_TOTAL_S:g}s and {MAX_TOTAL_S:g}s.")

    fps = int(_num(brief.get("fps", 24), "brief.fps", 12, 60))
    aspect = str(brief.get("aspect") or "9:16")
    if aspect not in ("9:16", "16:9", "1:1", "4:5"):
        raise ManifestError("brief.aspect must be one of 9:16, 16:9, 1:1, 4:5.")
    return {
        "id": re.sub(r"[^a-z0-9-]+", "-", str(m.get("id") or "video").lower()).strip("-") or "video",
        "title": str(m.get("title") or "Untitled")[:120],
        "brief": {
            "prompt": str(brief.get("prompt") or ""),
            "length_s": total,
            "aspect": aspect,
            "fps": fps,
            "style": str(brief.get("style") or ""),
        },
        "transition": {"type": ttype, "duration_s": tdur if len(out_scenes) > 1 else 0.0},
        "scenes": out_scenes,
    }


def load_and_normalize(text: str) -> dict[str, Any]:
    return normalize(parse_manifest(text))


ASPECT_SIZE = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080), "4:5": (1080, 1350)}


def to_director_manifest(m: dict[str, Any]) -> dict[str, Any]:
    """Build a `video-director` manifest (skills/video-director/references/manifest.schema.json).

    The skeleton comes from the upstream `story-short-30s` example so every required section exists;
    brief, bible and shots are replaced with the web manifest content. Validate with:
        python skills/video-director/scripts/direct.py validate <file>
    """
    from .config import REPO_ROOT

    ex_path = REPO_ROOT / "skills/video-director/references/examples/story-short-30s.manifest.json"
    ex = json.loads(ex_path.read_text(encoding="utf-8"))
    m = normalize(m) if "length_s" not in m.get("brief", {}) else m
    total = m["brief"]["length_s"]
    d = copy.deepcopy(ex)
    d["id"] = m["id"]
    d["created"] = "1970-01-01T00:00:00"
    d["brief"].update(
        {
            "prompt": m["brief"]["prompt"] or m["title"],
            "kind": "other",
            "length_s": total,
            "aspect": m["brief"]["aspect"],
            "fps": m["brief"]["fps"] if m["brief"]["fps"] in (24, 25, 30) else 24,
            "style": m["brief"]["style"] or "photoreal",
            "audio": {"narration": False, "music": False, "sfx": False, "lip_sync": False, "music_file": None, "language": "en"},
            "captions": "off",
            "deliverables": [m["brief"]["aspect"]],
            "defaults_used": ["created by video-pipeline web app"],
        }
    )
    d["target"] = {"kind": "local", "url": "http://127.0.0.1:8188", "gpu": "", "vram_gb": None, "budget": {"max_gpu_minutes": 90, "max_credits": None, "credit_unit": "", "deadline_minutes": None}}
    d["tier"] = "draft"
    d["tier_reason"] = "web app default; re-run `direct.py tier` against your server"
    d["bible"]["logline"] = m["brief"]["prompt"] or m["title"]
    d["bible"]["path"] = f"{m['id']}/bible.md"
    d["bible"]["cast"] = []
    d["bible"]["style"] = d["brief"]["style"]
    t = 0.0
    shots = []
    template = ex["shots"][0]
    prev = None
    for i, s in enumerate(m["scenes"]):
        shot = copy.deepcopy(template)
        shot.update(
            {
                "id": s["id"], "beat": f"{i + 1} {s['title']}", "start_s": round(t, 3),
                "duration_s": s["duration_s"], "type": "establishing" if i == 0 else "action",
                "framing": "wide", "camera": "static locked-off", "cast": [], "location": "kitchen",
                "narration": None, "sfx": None, "chain_from": None,
                "transition_in": "cut" if i == 0 else "xfade",
            }
        )
        shot["still"].update({"prompt": f"{d['brief']['style']}. {s['prompt']}", "status": "pending", "seed": None})
        shot["video"].update({"prompt": s["prompt"], "status": "pending", "seed": None})
        shot["status"] = "pending"
        shots.append(shot)
        prev = s
        t += s["duration_s"]
    d["shots"] = shots
    d["audio"] = {"sfx": []}
    d["post"] = []
    d["assembly"]["captions"] = "off"
    d["assembly"]["exports"] = [{"aspect": m["brief"]["aspect"], "method": "crop", "file": None}]
    d["gates"]["plan"] = "auto"
    d["log"] = []
    return d
