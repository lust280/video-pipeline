"""«Разбор → Сборка» (teardown → rebuild): a one-line request becomes a short vertical video.

The look comes from six finished stills of ONE room shot from ONE fixed camera, not from a long
text prompt. Each transition is generated between two exact frames, so the room never drifts:

  1. plan     the request ("tiny cafe", "маленькая ванная") becomes 6 still prompts + 5 clip prompts.
              Built-in room templates; an OpenAI-compatible LLM (LLM_API_KEY) may write them instead.
  2. stills   k1 from text (Grok Imagine image on fal), k2..k6 each an EDIT of the previous still:
              wrecked -> mid-demolition -> empty shell -> finishes -> furniture -> styled dusk reveal.
              An uploaded photo can replace k1.
  3. clips    5 first+last-frame clips k_N -> k_N+1 (Grok Imagine Video 1.5 FLF on fal by default,
              xAI direct when XAI_API_KEY is set, or Wan 2.2 turbo FLF).
  4. reveal   slow push-in on k6 (ffmpeg, free) or a Wan image-to-video clip.
  5. assembly hook (finished room + caption) -> BEFORE -> clips -> AFTER -> loop tail, clip sound
              and optional music (REBUILD_MUSIC_URL).

Config (env, all optional):
  REBUILD_CLIP_MODEL      grok (default) | wan
  REBUILD_GROK_RESOLUTION 480p (default on fal) | 720p | 1080p. With XAI_API_KEY the default is 720p.
  REBUILD_CLIP_SECONDS    seconds per transition, default "3,3,3,4,3" (grok). Wan clips are always 5 s.
  REBUILD_REVEAL          still (default, free push-in) | wan ($0.10 Wan turbo image-to-video)
  REBUILD_MAX_USD         refuse to start above this estimate (default 2.0)
  REBUILD_MUSIC_URL       optional https URL(s) of royalty-free music, comma separated; one is picked
  XAI_API_KEY             optional. Clips go to api.x.ai directly ($0.08/s per xAI docs). YOUR_XAI_API_KEY in examples.
"""

from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

import httpx

MODE = "rebuild"
N_STILLS = 6
N_CLIPS = 5
CREDIT_SECONDS = 25  # billed like a 25 s video (5 credits)

GROK_IMAGE = "xai/grok-imagine-image"
GROK_EDIT = "xai/grok-imagine-image/edit"
GROK_VIDEO = "xai/grok-imagine-video/v1.5/image-to-video"
WAN_TURBO = "fal-ai/wan/v2.2-a14b/image-to-video/turbo"
XAI_BASE = "https://api.x.ai/v1"
XAI_VIDEO_MODEL = "grok-imagine-video-1.5"

# List prices, Dec 2026 (fal model pages, docs.x.ai/developers/models).
PRICE_IMAGE = 0.02
PRICE_EDIT = 0.022
PRICE_GROK_S = {"480p": 0.08, "720p": 0.14, "1080p": 0.25}
PRICE_GROK_INPUT_IMAGE = 0.01
PRICE_XAI_S = 0.08
PRICE_WAN_CLIP = 0.10

W, H, FPS = 720, 1280, 30
STAGE_RU = ["было", "снос", "голые стены", "отделка", "мебель", "финал"]
CLIP_RU = ["снос", "черновая", "отделка", "мебель", "свет"]

ROOT = Path(__file__).resolve().parent
FONT = ROOT.parent / "webapp" / "assets" / "fonts" / "DejaVuSans-Bold.ttf"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


# ---- plan --------------------------------------------------------------------------------------

ROOMS: list[dict[str, Any]] = [
    {
        "keys": r"caf[eé]|coffee|кафе|кофейн|кофе",
        "caption": "CAFE",
        "name": "narrow old neighborhood cafe, about 3 m wide and 6 m deep",
        "layout": "Back wall: one tall arched window. Left: long worn wooden counter with a dusty espresso machine, cracked pastry display and a blank frame. Right: three small old tables with mismatched chairs.",
        "shabby": "peeling yellowed paint, water stains, cracked brown floor tiles, a bare bulb, stained drop ceiling with missing panels, cobwebs",
        "demolition": "all furniture gone, plaster smashed off to red brick, drop ceiling torn down to the joists, floor tiles broken into rubble",
        "shell": "rubble gone, fresh light-grey skim plaster, new white plasterboard ceiling with wires hanging at three pendant points, smooth grey concrete screed floor",
        "finishes": "creamy limewash walls, sage-green fluted wainscot with brass trim, oak herringbone parquet, three brass and glass globe pendants (switched off), fluted light-oak counter with a white marble top on the left",
        "furniture": "espresso machine, pastry dome and cups on the counter, two floating oak shelves with jars, a sage-green bench on the right, three marble bistro tables with bentwood chairs, an olive tree in the back corner",
        "lights": "the globe pendants glowing amber and LED strips under the shelves",
        "styling": "flowers on the tables, latte-art cups, croissants, a cushion on the bench, steam rising from the cups",
        "c1": "counter, espresso machine, pastry case, tables and chairs break apart and collapse, ceiling panels fall to the joists, plaster crumbles to brick, tiles shatter into rubble",
        "c3": "herringbone boards click in row by row, sage fluted panels slide onto the walls with brass trim, the walls turn limewash, three globe pendants lower from the ceiling, the fluted oak counter assembles and the marble top settles",
        "c4": "shelves snap on and fill with jars, the espresso machine slides on, the pastry dome lands, the bench assembles, tables and chairs glide in, the olive tree grows",
        "c5": "pendants switch on one by one, under-shelf lights fade on, vases, lattes and croissants appear, the cushion settles, steam rises",
    },
    {
        "keys": r"bath|shower|wc|toilet|ванн|душ|санузел|туалет",
        "caption": "BATHROOM",
        "name": "tiny 2 x 2 m old bathroom",
        "layout": "Back wall: a small frosted window above an old bathtub that runs along the back wall. Left: pedestal sink with a mirror cabinet. Right: toilet.",
        "shabby": "cracked yellowed tiles, black mould in the grout, rusty exposed pipes, a stained bathtub, peeling ceiling paint, a bare bulb, chipped floor tiles",
        "demolition": "sink, toilet and bathtub removed, tiles smashed off down to bare concrete and brick, old pipes cut, broken tile rubble on the floor",
        "shell": "rubble gone, walls rendered smooth and sealed with grey waterproofing, new pipe stubs and a floor drain in place, a new white ceiling with recessed light housings, a level screed floor",
        "finishes": "large warm-white marble-look porcelain tiles on the walls, a fluted sage-green feature panel on the back wall, black-and-white terrazzo floor, recessed ceiling spots (switched off), brushed brass trim",
        "furniture": "a walk-in glass shower with a brushed-brass rain shower where the tub was, a floating oak vanity with a white vessel basin and brass tap on the left, a round backlit mirror, a wall-hung white toilet on the right, a brass heated towel rail with towels, a small plant on the window sill",
        "lights": "the backlit mirror and the ceiling spots",
        "styling": "neatly folded towels, a eucalyptus bunch at the shower, lit candles, soap bottles, soft steam on the glass",
        "c1": "sink, toilet and bathtub crack apart and drop away, tiles burst off the walls, pipes snap, rubble piles on the floor",
        "c3": "tiles click onto the walls row by row, the fluted green panel slides into place, terrazzo floor tiles lay down one by one, brass trim snaps on, ceiling spots pop into place",
        "c4": "the glass shower panel slides in, the rain shower and taps appear, the oak vanity snaps onto the wall and the basin lands on top, the mirror appears, the toilet clicks on, the towel rail and towels appear, the plant pops onto the sill",
        "c5": "the mirror light and the ceiling spots switch on one by one, candles light up, steam drifts across the glass",
    },
    {
        "keys": r"kitchen|кухн",
        "caption": "KITCHEN",
        "name": "small old galley kitchen",
        "layout": "Back wall: one window over the sink. Left: a run of old cabinets with a stove. Right: a narrow counter and an old fridge.",
        "shabby": "greasy yellowed cabinet doors hanging off their hinges, cracked laminate counters, stained tiles, worn linoleum, a fluorescent tube, peeling paint",
        "demolition": "cabinets, stove and fridge torn out, tiles and plaster smashed off to brick, ceiling opened to the joists, broken rubble on the floor",
        "shell": "rubble gone, fresh light-grey plaster, a new white ceiling with wires for three pendants, new plumbing and electrical stubs, a smooth concrete screed floor",
        "finishes": "matte white walls, glossy green zellige tile backsplash, wide oak plank floor, three ribbed glass pendants (switched off), brushed brass rails",
        "furniture": "deep forest-green shaker cabinets on both sides, a white quartz counter, a brass tap over a ceramic sink under the window, a built-in oven, open oak shelves with plates, a slim integrated fridge, two leather bar stools",
        "lights": "the ribbed pendants and LED strips under the shelves",
        "styling": "a bowl of lemons, herbs on the window sill, a stack of ceramic plates, a wooden board with bread, steam from a kettle",
        "c1": "cabinets rip off the walls and collapse, the stove and fridge tip away, tiles crack and fall, the ceiling opens to the joists, rubble piles on the floor",
        "c3": "oak planks click into place row by row, green zellige tiles appear one by one along the backsplash, the walls turn crisp white, three pendants lower from the ceiling, brass rails snap on",
        "c4": "green cabinets slide in one after another, the quartz counter drops onto them, the sink and brass tap appear, the oven slides in, shelves snap on and fill with plates, bar stools glide in",
        "c5": "pendants switch on one by one, under-shelf lights fade on, lemons, herbs and bread appear, the kettle starts steaming",
    },
    {
        "keys": r"bedroom|спальн|детск|kids room|nursery",
        "caption": "BEDROOM",
        "name": "small old bedroom",
        "layout": "Back wall: one window with a radiator under it. Left: an old wardrobe. Right: a sagging single bed.",
        "shabby": "torn faded wallpaper, water stains, a stained carpet, a broken wardrobe door, a bare bulb, cracked ceiling plaster",
        "demolition": "furniture gone, wallpaper and plaster stripped to brick, carpet ripped up to old boards, ceiling cracked open, rubble and dust on the floor",
        "shell": "rubble gone, fresh light-grey skim plaster, a new smooth white ceiling with one pendant point, a level screed floor, a new radiator",
        "finishes": "warm greige limewash walls, a tall fluted oak headboard wall panel on the back wall, wide light-oak plank floor, a paper lantern pendant (switched off), linen curtains",
        "furniture": "a low oak double bed with white and terracotta linen, two floating nightstands with ceramic lamps, a built-in oak wardrobe on the left, a wool rug, a reading chair by the window",
        "lights": "the paper lantern and the bedside lamps",
        "styling": "a throw blanket, pillows, books on the nightstand, a vase with dried flowers, a plant in the corner",
        "c1": "the wardrobe and bed break apart and collapse, wallpaper and plaster peel and crumble to brick, carpet rips away, dust fills the window light",
        "c3": "oak planks click in row by row, the fluted headboard panel slides onto the wall, the walls turn limewash, the lantern lowers from the ceiling, curtains unfold",
        "c4": "the bed frame assembles and the mattress drops in, linen spreads across it, nightstands snap onto the wall, lamps appear, the wardrobe builds itself, the rug unrolls, the chair glides in",
        "c5": "the lantern and lamps switch on, pillows plump up, a throw drapes over the bed, flowers and books appear",
    },
    {
        "keys": r"living|lounge|гостин|зал\b|комнат",
        "caption": "LIVING ROOM",
        "name": "small old living room",
        "layout": "Back wall: one wide window. Left: an old sofa against the wall. Right: a TV cabinet and a bookshelf.",
        "shabby": "peeling wallpaper, water stains, a worn stained carpet, a broken sofa, a bare bulb, cracked ceiling",
        "demolition": "furniture gone, wallpaper and plaster smashed to brick, carpet torn up, ceiling opened to the joists, rubble on the floor",
        "shell": "rubble gone, fresh light-grey plaster, a new white ceiling with wires for lights, a smooth concrete screed floor",
        "finishes": "warm white walls with a fluted oak media wall on the right, oak herringbone floor, a sculptural paper pendant (switched off), sheer linen curtains",
        "furniture": "a boucle sofa on the left, a round travertine coffee table, a wool rug, an armchair, low oak media cabinet with a TV on the fluted wall, built-in shelves with books and ceramics, a tall fiddle-leaf plant",
        "lights": "the pendant, a floor lamp and LED strips in the shelves",
        "styling": "cushions and a throw on the sofa, a vase with branches, books, candles on the coffee table",
        "c1": "sofa, cabinet and shelves break apart and collapse, wallpaper and plaster crumble to brick, carpet rips away, the ceiling falls to the joists",
        "c3": "herringbone boards click in row by row, fluted oak panels slide onto the right wall, the walls turn warm white, the pendant lowers, curtains unfold",
        "c4": "the sofa assembles, the rug unrolls, the coffee table lands, the armchair glides in, the media cabinet slides in and the TV appears, shelves fill with books, the plant grows",
        "c5": "the pendant, floor lamp and shelf lights switch on one by one, cushions and throw appear, candles light",
    },
    {
        "keys": r"bakery|shop|store|boutique|barber|salon|пекарн|магазин|бутик|барбер|парикмахер|салон|лавк",
        "caption": "SHOP",
        "name": "tiny old street shop, about 3 m wide",
        "layout": "Back wall: a door and a small window. Left: an old glass counter. Right: empty wall shelves.",
        "shabby": "peeling paint, water stains, cracked floor tiles, a broken glass counter, dusty shelves, a flickering tube light, stained ceiling",
        "demolition": "counter and shelves torn out, plaster smashed off to brick, ceiling opened to the joists, floor tiles broken into rubble",
        "shell": "rubble gone, fresh light-grey plaster, a new white ceiling with three light points, a smooth concrete screed floor",
        "finishes": "warm white walls, terracotta tile floor, a fluted oak counter front with a stone top on the left, three brass pendants (switched off), oak slat wall on the right",
        "furniture": "glass display shelves with products, a vintage cash register, wicker baskets, oak wall shelves full of neatly styled goods, a small bench by the window, a big plant",
        "lights": "the brass pendants and shelf lights",
        "styling": "fresh flowers, neatly arranged products, a chalkboard-free price card holder, warm glow on the goods",
        "c1": "the counter and shelves break apart and collapse, plaster crumbles to brick, the ceiling drops to the joists, tiles shatter",
        "c3": "terracotta tiles lay down one by one, oak slats click onto the right wall, the counter assembles and the stone top lands, pendants lower from the ceiling",
        "c4": "shelves snap on and fill with goods one by one, the register appears, baskets drop in, the bench assembles, the plant grows",
        "c5": "pendants and shelf lights switch on one by one, flowers appear, warm light spreads over the goods",
    },
]

GENERIC = {
    "caption": "ROOM",
    "layout": "Back wall: one window. The main fixtures of this kind of room stand along the left and right walls.",
    "shabby": "peeling paint, water stains, cracked worn floor, broken old fixtures, a bare bulb, stained cracked ceiling, cobwebs",
    "demolition": "all fixtures and furniture gone, plaster smashed off to brick, ceiling opened to the joists, floor broken into rubble",
    "shell": "rubble gone, fresh light-grey plaster, a new smooth white ceiling with light points, a level concrete screed floor",
    "finishes": "warm limewash walls, oak plank floor, fluted wood panels on one wall, elegant pendant lights (switched off), brushed brass details",
    "furniture": "beautiful new furniture and fixtures typical for this room, arranged neatly along the same walls as before, a plant in the corner",
    "lights": "the pendants and accent lights",
    "styling": "tasteful decor, flowers, warm textiles, small details that make it feel lived in",
    "c1": "every old fixture breaks apart and collapses, plaster crumbles to brick, the ceiling drops to the joists, the floor shatters into rubble",
    "c3": "floor boards click in row by row, panels slide onto the walls, the walls turn limewash, pendants lower from the ceiling, brass trim snaps on",
    "c4": "furniture and fixtures pop in one after another and click into place, decor appears piece by piece, the plant grows",
    "c5": "lights switch on one by one, flowers and textiles appear",
}

FIELDS = ("caption", "name", "layout", "shabby", "demolition", "shell", "finishes", "furniture",
          "lights", "styling", "c1", "c3", "c4", "c5")

_TINY = re.compile(r"tiny|small|mini|little|крошечн|маленьк|мини|небольш|узк", re.I)


def match_room(request: str) -> dict[str, Any] | None:
    text = (request or "").lower()
    for room in ROOMS:
        if re.search(room["keys"], text, re.I):
            return room
    return None


def _clean_caption(text: str) -> str:
    text = re.sub(r"[^0-9A-Za-zА-Яа-яЁё \-]+", " ", text or "")
    return re.sub(r"\s+", " ", text).strip().upper()[:22]


def template_fields(request: str) -> dict[str, str]:
    room = match_room(request)
    if room:
        fields = {k: room[k] for k in FIELDS}
    else:
        subject = re.sub(r"\s+", " ", request or "").strip()[:160] or "small room"
        fields = dict(GENERIC)
        fields["name"] = f"old neglected {subject}"
        fields["caption"] = _clean_caption(subject) or "ROOM"
    tiny = bool(_TINY.search(request or ""))
    if tiny and not fields["caption"].startswith("TINY"):
        fields["caption"] = ("TINY " + fields["caption"])[:22]
    return fields


def build_plan(fields: dict[str, str], *, source: str = "template", photo: bool = False) -> dict[str, Any]:
    """Six still prompts (k1 text, k2..k6 edits of the previous still) and five clip prompts."""
    f = fields
    keep = "Keep exactly the same camera position, framing, lens, perspective, room size, walls and window."
    none = "No people, no hands, no text, no logos, no watermark."
    k1 = (f"Photorealistic vertical 9:16 interior photo, eye-level wide shot from the doorway looking straight into a {f['name']}, "
          f"one-point perspective, fixed camera. {f['layout']} Shabby and neglected: {f['shabby']}. {none} 24mm lens, natural light.")
    if photo:
        k1 = (f"Edit this photo into a shabby neglected version of the same room. {keep} "
              f"Make it worn out: {f['shabby']}. {none} Photorealistic.")
    stills = [
        k1,
        f"Edit this photo. {keep} Show the room mid-demolition: {f['demolition']}. Dust hanging in the window light. {none} Photorealistic.",
        f"Edit this photo. {keep} Clean empty shell ready for finishing: {f['shell']}. Bright even daylight, nothing else in the room. {none} Photorealistic.",
        f"Edit this photo. {keep} Add the new finishes only: {f['finishes']}. No furniture and no decor yet. {none} Photorealistic.",
        f"Edit this photo. {keep} Keep every finish exactly as it is. Furnish the room: {f['furniture']}. Daylight, lights off. {none} Photorealistic.",
        f"Edit this photo. {keep} Same layout and furniture, nothing moved. Golden-hour dusk light through the window, {f['lights']} glowing warm. "
        f"Styled details: {f['styling']}. Magazine-quality interior photo. {none}",
    ]
    lock = "Locked-off static camera, no camera movement."
    sound = "Sound: satisfying renovation ASMR effects that match the action, no music, no voices."
    clips = [
        f"{lock} Time-lapse demolition: {f['c1']}, dust in the window light. The window and walls stay fixed. {none} {sound}",
        f"{lock} Rubble is swept away, fresh grey plaster spreads and smooths over the walls, the ceiling closes with plasterboard, "
        f"a smooth screed flows across the floor. Geometry stays fixed. {none} {sound}",
        f"{lock} Piece by piece: {f['c3']}. Precise and satisfying, one element after another. {none} {sound}",
        f"{lock} Stop-motion furnishing, items pop in one after another: {f['c4']}. Each object lands with a small bounce. {none} {sound}",
        f"Very slow push-in. Daylight warms to golden hour, {f['c5']}. {none} {sound}",
    ]
    reveal = ("Slow dolly push-in toward the window, warm glow, gentle light flicker, steam and dust motes in the air; "
              "nothing appears or disappears. " + none)
    return {"source": source, "caption": f["caption"], "fields": dict(f), "stills": stills, "clips": clips, "reveal": reveal}


def llm_fields(request: str, base: dict[str, str]) -> dict[str, str] | None:
    """Ask an OpenAI-compatible model to rewrite the template fields for this request. None on any problem."""
    key = _env("LLM_API_KEY")
    if not key:
        return None
    model = _env("LLM_MODEL", "gpt-4o-mini") or "gpt-4o-mini"
    url = _env("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
    example = template_fields("tiny cafe")
    system = (
        "You write interior renovation stages for a 'teardown -> rebuild' short video of ONE room seen from ONE fixed camera. "
        "Return only JSON with exactly these string keys: " + ", ".join(FIELDS) + ". "
        "English, concrete visible objects, no people, keep every element on the same wall in every stage. "
        "caption: 1-3 uppercase English words. Example for 'tiny cafe': " + json.dumps(example, ensure_ascii=False)
    )
    try:
        with httpx.Client(timeout=25.0) as client:
            res = client.post(url, headers={"Authorization": "Bearer " + key}, json={
                "model": model, "temperature": 0.4,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": request}],
            })
        res.raise_for_status()
        content = res.json()["choices"][0]["message"]["content"]
        raw = content[content.find("{"): content.rfind("}") + 1]
        data = json.loads(raw)
    except Exception:
        return None
    out = {}
    for k in FIELDS:
        v = data.get(k) if isinstance(data, dict) else None
        if not isinstance(v, str) or not v.strip() or len(v) > 700:
            return None
        out[k] = re.sub(r"\s+", " ", v).strip()
    out["caption"] = _clean_caption(out["caption"]) or base["caption"]
    return out


def make_plan(request: str, *, photo: bool = False, use_llm: bool = True) -> dict[str, Any]:
    base = template_fields(request)
    if use_llm and not match_room(request):
        fields = llm_fields(request, base)
        if fields:
            return build_plan(fields, source="llm", photo=photo)
    return build_plan(base, source="template", photo=photo)


# ---- cost ----------------------------------------------------------------------------------------

def clip_model() -> str:
    return "wan" if _env("REBUILD_CLIP_MODEL").lower() == "wan" else "grok"


def xai_direct() -> bool:
    return clip_model() == "grok" and bool(_env("XAI_API_KEY"))


def grok_resolution() -> str:
    value = _env("REBUILD_GROK_RESOLUTION").lower()
    if value in PRICE_GROK_S:
        return value
    return "720p" if xai_direct() else "480p"


def clip_seconds() -> list[int]:
    if clip_model() == "wan":
        return [5] * N_CLIPS
    raw = _env("REBUILD_CLIP_SECONDS", "3,3,3,4,3")
    try:
        vals = [max(2, min(10, int(x))) for x in raw.split(",") if x.strip()]
    except ValueError:
        vals = []
    if len(vals) != N_CLIPS:
        vals = [3, 3, 3, 4, 3]
    return vals


def reveal_mode() -> str:
    return "wan" if _env("REBUILD_REVEAL").lower() == "wan" else "still"


def estimate_cost(photo: bool = False) -> dict[str, Any]:
    stills = (0.0 if photo else PRICE_IMAGE) + (N_STILLS - 1 + (1 if photo else 0)) * PRICE_EDIT
    secs = clip_seconds()
    if clip_model() == "wan":
        clips = N_CLIPS * PRICE_WAN_CLIP
        label = "Wan 2.2 turbo FLF 720p (fal)"
    elif xai_direct():
        clips = sum(secs) * PRICE_XAI_S
        label = f"Grok Imagine Video 1.5 FLF {grok_resolution()} (xAI)"
    else:
        clips = sum(secs) * PRICE_GROK_S[grok_resolution()] + N_CLIPS * 2 * PRICE_GROK_INPUT_IMAGE
        label = f"Grok Imagine Video 1.5 FLF {grok_resolution()} (fal)"
    reveal = PRICE_WAN_CLIP if reveal_mode() == "wan" else 0.0
    total = round(stills + clips + reveal, 3)
    return {"stills": round(stills, 3), "clips": round(clips, 3), "reveal": reveal, "total": total,
            "clipModel": label, "clipSeconds": secs}


def max_usd() -> float:
    try:
        return float(_env("REBUILD_MAX_USD", "2.0") or 2.0)
    except ValueError:
        return 2.0


# ---- media helpers ---------------------------------------------------------------------------------

def _ff(ffmpeg: str, *args: str, timeout: int = 600) -> None:
    r = subprocess.run([ffmpeg, "-y", "-hide_banner", "-loglevel", "error", *args],
                       capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg: " + (r.stderr or "")[-400:])


def has_audio(ffmpeg: str, path: Path) -> bool:
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=30)
    return "Audio:" in (r.stderr or "")


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\u2019").replace("%", "\\%")


def _caption_filters(lines: list[str], y_frac: float, size: int) -> str:
    if not FONT.is_file():
        return ""
    out = []
    for i, line in enumerate(lines):
        out.append(
            f"drawtext=fontfile='{FONT}':text='{_esc(line)}':fontsize={size}:fontcolor=white:"
            f"bordercolor=black:borderw={max(4, size // 12)}:x=(w-tw)/2:y=h*{y_frac}+{i * int(size * 1.25)}"
        )
    return ("," + ",".join(out)) if out else ""


SCALE = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1,format=yuv420p"
VENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p", "-threads", "2"]
AENC = ["-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2"]


def still_segment(ffmpeg: str, img: Path, dest: Path, seconds: float, text: str = "", zoom: bool = False) -> Path:
    vf = SCALE
    if zoom:
        frames = int(seconds * FPS)
        vf = (f"scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,crop={W * 2}:{H * 2},"
              f"zoompan=z='min(zoom+0.0009,1.10)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={frames}:s={W}x{H}:fps={FPS},"
              "setsar=1,format=yuv420p")
    vf += text
    _ff(ffmpeg, "-loop", "1", "-t", f"{seconds:.2f}", "-i", str(img),
        "-f", "lavfi", "-t", f"{seconds:.2f}", "-i", "anullsrc=r=48000:cl=stereo",
        "-vf", vf, *VENC, *AENC, "-shortest", "-movflags", "+faststart", str(dest))
    return dest


def clip_segment(ffmpeg: str, src: Path, dest: Path, text: str = "") -> Path:
    if has_audio(ffmpeg, src):
        _ff(ffmpeg, "-i", str(src), "-vf", SCALE + text, "-af", "aresample=48000,volume=0.9",
            *VENC, *AENC, "-movflags", "+faststart", str(dest))
    else:
        _ff(ffmpeg, "-i", str(src), "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
            "-map", "0:v", "-map", "1:a", "-vf", SCALE + text, *VENC, *AENC, "-shortest",
            "-movflags", "+faststart", str(dest))
    return dest


def concat_segments(ffmpeg: str, segments: list[Path], dest: Path) -> Path:
    lst = dest.with_suffix(".txt")
    lst.write_text("".join(f"file '{p}'\n" for p in segments))
    _ff(ffmpeg, "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", "-movflags", "+faststart", str(dest))
    return dest


def add_music(ffmpeg: str, video: Path, music: Path, dest: Path, duration: float) -> Path:
    fade = max(0.0, duration - 1.5)
    _ff(ffmpeg, "-i", str(video), "-stream_loop", "-1", "-i", str(music), "-filter_complex",
        f"[1:a]atrim=0:{duration:.2f},asetpts=PTS-STARTPTS,afade=t=in:d=1.0,afade=t=out:st={fade:.2f}:d=1.5,volume=0.55[m];"
        f"[0:a]volume=1.0[c];[c][m]amix=inputs=2:duration=first:dropout_transition=0,volume=1.6[a]",
        "-map", "0:v", "-map", "[a]", "-c:v", "copy", *AENC, "-movflags", "+faststart", str(dest))
    return dest


def contact_sheet(ffmpeg: str, video: Path, dest: Path, duration: float) -> None:
    step = max(0.5, duration / 16.0)
    _ff(ffmpeg, "-i", str(video), "-vf", f"fps=1/{step:.3f},scale=180:-1,tile=8x2", "-frames:v", "1", str(dest))


# ---- providers -----------------------------------------------------------------------------------

def data_uri(path: Path) -> str:
    import base64

    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _first_image_url(result: dict[str, Any]) -> str:
    images = result.get("images") or []
    if not images or not isinstance(images[0], dict) or not images[0].get("url"):
        raise RuntimeError("генератор картинок не вернул кадр")
    return images[0]["url"]


def _video_url(result: dict[str, Any]) -> str:
    url = (result.get("video") or {}).get("url") if isinstance(result.get("video"), dict) else None
    if not url:
        raise RuntimeError("генератор видео не вернул ролик")
    return url


class XaiVideo:
    """api.x.ai video generations (first + last frame). Used only when XAI_API_KEY is set."""

    def __init__(self, transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep):
        self._transport = transport
        self._sleep = sleep

    def _headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + _env("XAI_API_KEY"), "Content-Type": "application/json"}

    def run(self, payload: dict[str, Any], *, should_cancel=None, on_wait=None, timeout: float = 900.0) -> str:
        with httpx.Client(timeout=60.0, transport=self._transport) as client:
            res = client.post(XAI_BASE + "/videos/generations", json=payload, headers=self._headers())
            if res.status_code >= 400:
                raise RuntimeError(f"xAI {res.status_code}: {res.text[:200]}")
            rid = res.json().get("request_id")
            if not rid:
                raise RuntimeError("xAI did not return a request id")
            started = time.monotonic()
            while True:
                if should_cancel and should_cancel():
                    raise _Canceled()
                if on_wait:
                    on_wait()
                st = client.get(f"{XAI_BASE}/videos/{rid}", headers=self._headers())
                data = st.json() if st.status_code < 500 else {}
                state = str(data.get("status") or "").lower()
                if state == "done":
                    return _video_url(data)
                if state in {"failed", "expired", "error"}:
                    raise RuntimeError(f"xAI video {state}: {str(data.get('error') or '')[:200]}")
                if time.monotonic() - started > timeout:
                    raise RuntimeError("xAI video timed out")
                self._sleep(4.0)


class _Canceled(Exception):
    pass


# ---- the job -------------------------------------------------------------------------------------

def _pick_music(work: Path, fal) -> Path | None:
    urls = [u.strip() for u in _env("REBUILD_MUSIC_URL").split(",") if u.strip().startswith("https://")]
    if not urls:
        return None
    dest = work / "music.mp3"
    try:
        fal.download(random.choice(urls), dest)
        return dest if dest.is_file() and dest.stat().st_size > 10_000 else None
    except Exception:
        return None


def run_job(t2v, fal, job: dict, *, ffmpeg: str | None = None, xai: XaiVideo | None = None) -> dict:
    """Run one «Разбор → Сборка» job inside the fal t2v process. Returns the final job record."""
    jid = job["id"]
    prompt = str(job.get("prompt") or "").strip() or "tiny cafe"
    ffmpeg = ffmpeg or shutil.which("ffmpeg") or "ffmpeg"
    work = Path(t2v.OUT_DIR) / jid
    work.mkdir(parents=True, exist_ok=True)
    photo = Path(job["image"]) if job.get("image") and Path(job["image"]).is_file() else None
    cost = {"usd": 0.0}
    lock = threading.Lock()
    state: dict[str, Any] = {"stillUrls": [], "partUrls": [], "part": 0}
    t2v.set_current_job_id(jid)

    def add_cost(usd: float) -> None:
        with lock:
            cost["usd"] = round(cost["usd"] + usd, 4)

    def cancelled() -> bool:
        return t2v.is_canceled(jid)

    def check() -> None:
        if cancelled():
            raise t2v.JobCanceled(jid)

    def beat() -> None:
        t2v.set_current_job_id(jid)
        try:
            t2v.heartbeat_job()
        except Exception:
            pass

    def status(st: str, pct: int, message: str, eta: int, **extra) -> dict:
        with lock:
            snap = {"stillUrls": list(state["stillUrls"]), "partUrls": list(state["partUrls"]), "part": state["part"]}
        return t2v.set_job_status(
            jid, st, pct, eta, mode=MODE, message=message, prompt=prompt, seconds=CREDIT_SECONDS,
            parts=N_CLIPS, rebuildCostUsd=cost["usd"], **snap, **extra,
        )

    est = estimate_cost(photo=bool(photo))
    if est["total"] > max_usd():
        raise RuntimeError(f"оценка ${est['total']} выше лимита REBUILD_MAX_USD=${max_usd()}")
    t0 = time.time()
    status("scene", 2, "Придумываю 6 этапов ремонта", 420)
    plan = make_plan(prompt, photo=bool(photo))
    (work / "rebuild_plan.json").write_text(json.dumps({**plan, "estimate": est}, ensure_ascii=False, indent=2))
    t2v.log(f"[{jid}] REBUILD plan={plan['source']} caption={plan['caption']} est=${est['total']} clips={est['clipModel']}")

    # 1. stills: k1 from text (or the uploaded photo edited), k2..k6 each an edit of the previous still
    stills: list[Path] = []
    for i, still_prompt in enumerate(plan["stills"]):
        check()
        status("image", 5 + i * 5, f"Рисую кадр {i + 1} из 6: {STAGE_RU[i]}", 360 - i * 15)
        dest = work / f"still-{i + 1}.jpg"
        if i == 0 and not photo:
            result = fal.run(GROK_IMAGE, {"prompt": still_prompt, "aspect_ratio": "9:16", "num_images": 1,
                                          "output_format": "jpeg"}, should_cancel=cancelled, on_wait=beat, timeout=300)
            add_cost(PRICE_IMAGE)
        else:
            src = stills[-1] if stills else photo
            result = fal.run(GROK_EDIT, {"prompt": still_prompt, "image_urls": [data_uri(src)], "num_images": 1,
                                         "output_format": "jpeg"}, should_cancel=cancelled, on_wait=beat, timeout=300)
            add_cost(PRICE_EDIT)
        fal.download(_first_image_url(result), dest)
        stills.append(dest)
        with lock:
            state["stillUrls"].append(t2v.public_url(f"/media/{jid}/still-{i + 1}.jpg"))
    try:
        _ff(ffmpeg, "-i", str(stills[-1]), str(work / "first_frame.png"))
    except Exception:
        pass

    # 2. five first+last-frame clips, two at a time (fal concurrency)
    secs = est["clipSeconds"]
    model = clip_model()
    res = grok_resolution()
    xai = xai or (XaiVideo() if xai_direct() else None)
    raw: dict[int, Path] = {}
    status("video", 36, "Оживляю переходы между кадрами (5 штук)", 300)

    def one_clip(n: int) -> Path:
        t2v.set_current_job_id(jid)
        a, b = stills[n], stills[n + 1]
        text = plan["clips"][n]
        dest = work / f"clip-{n + 1}_raw.mp4"
        for attempt in range(2):
            try:
                if model == "wan":
                    result = fal.run(WAN_TURBO, {
                        "image_url": data_uri(a), "end_image_url": data_uri(b), "prompt": text.split(" Sound:")[0],
                        "resolution": "720p", "aspect_ratio": "auto", "video_quality": "high",
                        "enable_safety_checker": False,
                    }, should_cancel=cancelled, on_wait=beat, timeout=900)
                    url = _video_url(result)
                    add_cost(PRICE_WAN_CLIP)
                elif xai is not None:
                    url = xai.run({"model": XAI_VIDEO_MODEL, "prompt": text, "image": {"url": data_uri(a)},
                                   "last_frame": {"url": data_uri(b)}, "duration": secs[n], "resolution": res},
                                  should_cancel=cancelled, on_wait=beat)
                    add_cost(secs[n] * PRICE_XAI_S)
                else:
                    result = fal.run(GROK_VIDEO, {
                        "prompt": text, "image_url": data_uri(a), "end_image_url": data_uri(b),
                        "duration": secs[n], "resolution": res, "generate_audio": True,
                    }, should_cancel=cancelled, on_wait=beat, timeout=900)
                    url = _video_url(result)
                    add_cost(secs[n] * PRICE_GROK_S[res] + 2 * PRICE_GROK_INPUT_IMAGE)
                fal.download(url, dest)
                return dest
            except _Canceled:
                raise t2v.JobCanceled(jid)
            except t2v.JobCanceled:
                raise
            except Exception as exc:
                if attempt == 1 or cancelled() or "отказал" in str(exc):
                    raise
                t2v.log(f"[{jid}] clip {n + 1} failed, retrying once: {exc}")
        raise RuntimeError("clip failed")

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="rebuild-clip") as pool:
        futures = {pool.submit(one_clip, n): n for n in range(N_CLIPS)}
        for fut in as_completed(futures):
            n = futures[fut]
            raw[n] = fut.result()
            part = work / f"part-{n + 1}.mp4"
            clip_segment(ffmpeg, raw[n], part)
            with lock:
                ready = 0
                while ready < N_CLIPS and ready in raw and (work / f"part-{ready + 1}.mp4").is_file():
                    ready += 1
                state["partUrls"] = [t2v.public_url(f"/media/{jid}/part-{i + 1}.mp4") for i in range(ready)]
                state["part"] = ready
                done = len(raw)
            status("video", 36 + done * 10, f"Оживляю переходы: готово {done} из 5 ({CLIP_RU[n]})", max(30, (N_CLIPS - done) * 60))
    check()

    # 3. reveal + assembly
    status("finishing", 88, "Собираю ролик: заставка, «до», переходы, «после», петля", 60)
    caption = plan["caption"]
    hook = _caption_filters(["WATCH THIS", caption, "TRANSFORM"], 0.36, 70 if len(caption) <= 14 else 56)
    segs = [
        still_segment(ffmpeg, stills[-1], work / "seg-0-hook.mp4", 1.5, hook),
        still_segment(ffmpeg, stills[0], work / "seg-1-before.mp4", 1.5, _caption_filters(["BEFORE"], 0.08, 64)),
    ]
    segs += [work / f"part-{n + 1}.mp4" for n in range(N_CLIPS)]
    after = _caption_filters(["AFTER"], 0.08, 64)
    if reveal_mode() == "wan":
        try:
            result = fal.run(WAN_TURBO, {"image_url": data_uri(stills[-1]), "prompt": plan["reveal"], "resolution": "720p",
                                         "aspect_ratio": "auto", "video_quality": "high", "enable_safety_checker": False},
                             should_cancel=cancelled, on_wait=beat, timeout=900)
            add_cost(PRICE_WAN_CLIP)
            rv = work / "reveal_raw.mp4"
            fal.download(_video_url(result), rv)
            segs.append(clip_segment(ffmpeg, rv, work / "seg-7-after.mp4", after))
        except t2v.JobCanceled:
            raise
        except Exception as exc:
            t2v.log(f"[{jid}] reveal clip failed, using a push-in: {exc}")
            segs.append(still_segment(ffmpeg, stills[-1], work / "seg-7-after.mp4", 3.0, after, zoom=True))
    else:
        segs.append(still_segment(ffmpeg, stills[-1], work / "seg-7-after.mp4", 3.0, after, zoom=True))
    segs.append(still_segment(ffmpeg, stills[-1], work / "seg-8-loop.mp4", 1.5, hook))
    check()
    joined = concat_segments(ffmpeg, segs, work / "joined.mp4")
    final = work / "final.mp4"
    duration = t2v._probe_duration_s(joined) if hasattr(t2v, "_probe_duration_s") else 0.0
    music = _pick_music(work, fal)
    if music and duration:
        try:
            add_music(ffmpeg, joined, music, final, duration)
        except Exception as exc:
            t2v.log(f"[{jid}] music skipped: {exc}")
            shutil.copy2(joined, final)
    else:
        shutil.copy2(joined, final)
    try:
        contact_sheet(ffmpeg, final, work / "contact_sheet.jpg", duration or 24.0)
    except Exception:
        pass
    try:
        t2v.ensure_poster(jid, final)
    except Exception:
        pass
    total = round(time.time() - t0, 1)
    t2v.log(f"[{jid}] REBUILD DONE in {total}s cost=${cost['usd']} -> {final}")
    rec = status("done", 100, "Готово", 0, paths={"final": str(final), "stills": [str(s) for s in stills],
                                                  "contact_sheet": str(work / "contact_sheet.jpg")},
                 timings_s={"total": total}, rebuildPlan=plan["source"], rebuildModel=est["clipModel"])
    return rec
