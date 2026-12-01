"""Multi-part (>5 s) job planner for t2v.py: stage plan, global "house lock",
exterior-aware first frame, chained-frame colour anchor, soft ending.

No network, no keys. If t2v.py has a hosted LLM configured (LLM_API_URL +
LLM_API_KEY, default placeholder YOUR_LLM_API_KEY) the caller may pass an
`llm` callable(system, user)->str to get a better English plan; otherwise a
deterministic heuristic is used. Everything here is optional: build_plan()
returns None when the prompt does not look like a staged story, and t2v.py
then behaves exactly as before.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

# ---------------------------------------------------------------- settings
DEFAULT_NEW_ROOF = os.environ.get(
    "T2V_DEFAULT_NEW_ROOF",
    "new roof of uniform deep terracotta-red clay tiles, same color on every frame",
)
OLD_ROOF = "old worn faded gray roof covering with patches and moss"
FACADE_DEFAULT = "warm light cream-beige"
ANCHOR_ON = os.environ.get("T2V_CHAIN_ANCHOR", "1") not in ("0", "false", "no")
SOFT_END_S = float(os.environ.get("T2V_SOFT_END_S", "0.9"))

OUTDOOR_SUFFIX = (
    "candid smartphone photo taken outdoors, natural daylight, realistic textures, "
    "no studio lighting, no CGI look, vertical 9:16 photograph, 720x1280, no text, no watermark"
)
EXTERIOR_RE = re.compile(
    r"(дом\b|дома\b|домик|фасад|крыш|улиц|двор|сад\b|участ|клумб|газон|exterior|facade|"
    r"house|street|garden|roof|lawn|outdoor|building)", re.I)
FINAL_RE = re.compile(
    r"(последн\w+\s+\d|в конце ролика|дрон|облет|облёт|drone|orbit|fly\s*around|last\s+\d+\s*(?:s|sec))", re.I)
RULE_RE = re.compile(
    r"(камер|оставь запас|сохраня|всё уже сделанное|все уже сделанное|каждый этап|"
    r"camera|keep the|stays in place|preserve)", re.I)
ORDER_RE = re.compile(
    r"^(сначала|затем|после этого|потом|далее|в конце|наконец|first|then|next|after that|finally)\b", re.I)

# stage detectors -> (key, regex, [beat for first half, beat for second half], done-state text)
# Each beat gives the workers ONE concrete, repeated, visible action (no idle walking).
STAGES = [
    ("clear", r"мусор|заросл|расчищ|trash|debris|overgrown|clear",
     ["two workers in orange vests carry black trash bags and old furniture from the porch and throw them into a big dumpster at the curb, "
      "a third worker clips the overgrown bushes with hedge shears",
      "workers rake the weeds and throw the last debris into the dumpster; by the end the entrance and beds are clear"],
     "yard cleared of trash and weeds"),
    ("roof", r"кров|крыш|roof",
     ["roofers kneeling on the roof rip off the old shingles and slide them down a chute into the dumpster, a worker on a ladder passes up bundles",
      "roofers kneeling on the roof hammer and nail the new roof tiles row by row from the eaves upward; by the end the whole roof is covered"],
     "new roof finished"),
    ("facade", r"фасад|штукатур|покрас|facade|paint|plaster",
     ["two workers on a scaffold scrape the peeling paint and smooth plaster on the wall with trowels, keeping the original windows and porch",
      "workers roll warm light cream paint onto the wall from top to bottom with long paint rollers; by the end the whole facade is painted"],
     "facade repaired and painted warm light cream-beige"),
    ("path", r"дорожк|плитк|камен|path|walkway|paving",
     ["workers kneel and lay gray stone slabs one by one along the path from the sidewalk to the front door, tapping each with a rubber mallet",
      "workers lay the last stones and sweep sand into the joints with brooms; by the end the stone path is complete"],
     "new stone path finished"),
    ("plants", r"цвет|куст|клумб|газон|plant|flower|lawn|garden",
     ["workers kneel at both flower beds and plant bright red, yellow and pink flowers and green shrubs along both sides of the path",
      "one worker waters the fresh bright flowers with a hose while another mows the lawn; by the end the garden is neat with bright flowers in bloom"],
     "bright flowers, shrubs and tidy lawn finished"),
]
WORKER_RULE = (
    "each worker stays at his own spot and repeats ONE concrete action, no idle walking back and forth, "
    "no standing around, workers fully visible"
)
CAMERA_LOCK = (
    "fixed camera: same wide frontal view from across the street, slightly above eye level, "
    "the whole house, path from sidewalk to porch, both flower beds and neighbouring houses fully in frame with margin; "
    "no zoom, no pan; house shape, windows, porch and plot boundary never change"
)
WAN_NEG_EXTRA = (
    ", roof color changing, flickering roof color, repainting the roof again, "
    "house changing shape, windows moving, camera zoom, jump cut, morphing, workers walking back and forth idle, "
    "people standing around doing nothing"
)
# Put on every clip EXCEPT the last drone shot. Wan treats "do not show: drone..."
# in the *positive* prompt as something to generate, so the ban belongs in the negative.
WAN_NEG_AERIAL = (
    ", drone, aerial shot, bird's-eye, overhead camera, camera rising, "
    "camera pulling back, crane shot, orbit, flyover, camera tilt"
)
WAN_NEG_CLIP1 = (
    WAN_NEG_AERIAL + ", camera movement, zoom, finished house, new roof, green lawn, "
    "fresh paint, clean driveway, pushing in, pullback"
)


def is_exterior(text: str) -> bool:
    return bool(EXTERIOR_RE.search(text or ""))


def outdoor_suffix() -> str:
    return OUTDOOR_SUFFIX


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?…])\s+|\n+", (text or "").strip())
    return [p.strip() for p in parts if p.strip()]


_DETECT_ORDER = ["clear", "roof", "facade", "plants", "path"]  # plants before path: "цветы ... по обе стороны дорожки"
_PLANTS_RX = r"высажива|цветы|цветов|куст|газон|plant|flower|lawn"


def _stage_key(sentence: str):
    rx_by_key = {k: rx for k, rx, _a, _d in STAGES}
    rx_by_key["plants"] = _PLANTS_RX
    for key in _DETECT_ORDER:
        if re.search(rx_by_key[key], sentence, re.I):
            return key
    return None


def _color_from_prompt(text: str) -> tuple[str, str]:
    """(roof_text, facade_text). Prompt rarely names a roof colour -> fixed default so it cannot drift."""
    roof = DEFAULT_NEW_ROOF
    m = re.search(r"(красн\w+|тёмн\w+|темн\w+|сер\w+|коричнев\w+|зелён\w+|зелен\w+|черн\w+|чёрн\w+)\s+(?:черепиц|крыш|кровл)", text, re.I)
    if m:
        w = m.group(1).lower()
        en = ("red" if w.startswith("красн") else "dark charcoal" if w.startswith(("тём", "тем", "чер", "чёр"))
              else "gray" if w.startswith("сер") else "brown" if w.startswith("коричн") else "green")
        roof = f"new roof of uniform {en} tiles, same color on every frame"
    facade = FACADE_DEFAULT
    if re.search(r"белый|белоснеж|white", text, re.I) and not re.search(r"светл", text, re.I):
        facade = "clean white"
    return roof, facade


def parse_story(prompt: str) -> dict:
    sents = _sentences(prompt)
    fi = next((i for i, s in enumerate(sents) if FINAL_RE.search(s) and not re.search(r"первые секунды", s, re.I)), None)
    final = sents[fi:] if fi is not None else []
    body = sents[:fi] if fi is not None else sents
    stages: dict[str, str] = {}
    order: list[str] = []
    lead, rules = [], []
    started = False
    for s in body:
        key = _stage_key(s) if (ORDER_RE.match(s) or started) else None
        if ORDER_RE.match(s) and key:
            started = True
        if key and started:
            # sentence listing several things (path + plants) keeps only first key to preserve order
            if key not in stages:
                stages[key] = s
                order.append(key)
        elif RULE_RE.search(s):
            rules.append(s)
        elif not started:
            lead.append(s)
    # "Сначала бригада вывозит мусор и убирает заросли." -> already captured as clear
    return {"lead": lead, "rules": rules, "stages": stages, "order": order, "final": final}


def _alloc(n_stage_clips: int, n_stages: int) -> list[int]:
    base, extra = divmod(n_stage_clips, n_stages)
    return [base + (1 if i < extra else 0) for i in range(n_stages)]


def _before_image_prompt(prompt: str, story: dict) -> str:
    low = prompt.lower()
    bits = ["wide shot from across the street at slightly above eye level of a neglected two-storey house in the center"
            if "двухэтаж" in low else "wide shot from across the street of a neglected house in the center"]
    if re.search(r"облуп|обшарп|peeling", low):
        bits.append("peeling worn facade")
    if re.search(r"стар\w+ крыш|old roof", low):
        bits.append(OLD_ROOF)
    if "треснув" in low:
        bits.append("cracked walkway")
    if "заросш" in low or "клумб" in low:
        bits.append("overgrown flower beds on both sides")
    if "сосед" in low:
        bits.append("neat well-kept neighbouring houses on both sides")
    bits.append("workers already carrying out trash and clearing the entrance")
    bits.append("the whole roof, facade, path and both flower beds fully in frame with margin around the edges")
    return ", ".join(bits) + ". " + OUTDOOR_SUFFIX


def build_plan(prompt: str, n_clips: int, style: str = "real", llm=None) -> dict | None:
    """Return None for non-staged prompts. Else dict with image_prompt, negative_image,
    clip_prompts[n_clips], wan_negative_extra, stage_of_clip[n_clips], lock, soft_end.
    Timed prompts ('0-5s: ...') win over the keyword stage heuristic."""
    n_clips = int(n_clips)
    if n_clips >= 2:
        timed = build_timed_plan(prompt, n_clips)
        if timed:
            return timed
    if n_clips < 6 or not is_exterior(prompt):
        return None
    story = parse_story(prompt)
    order = [k for k in [s[0] for s in STAGES] if k in story["stages"]]
    if len(order) < 2:
        return None
    n_final = 2 if (n_clips >= 8 and story["final"]) else (1 if story["final"] and n_clips >= 4 else 0)
    alloc = _alloc(n_clips - n_final, len(order))  # n_clips>=6 -> >=4 stage clips; extra stages are dropped below
    order = order[: max(2, sum(1 for a in alloc if a > 0))]
    alloc = [a for a in alloc if a > 0]
    roof, facade = _color_from_prompt(prompt)
    info = {k: (a, d) for k, _, a, d in STAGES}
    done_text = {
        "clear": info["clear"][1], "roof": roof.replace("new roof of", "new roof of"),
        "facade": f"facade repaired and painted {facade}", "path": info["path"][1], "plants": info["plants"][1],
    }
    lock = (
        f"HOUSE LOCK (identical on every frame): two-storey house; roof color after re-roofing: {roof}; "
        f"old roof before re-roofing: {OLD_ROOF}; facade after painting: {facade}; "
        "original windows and porch unchanged; neighbouring houses unchanged"
    )
    clip_prompts, stage_of_clip = [], []
    done: list[str] = []
    for si, key in enumerate(order):
        n = alloc[si]
        for j in range(n):
            half = "work starts" if j == 0 and n > 1 else "work is completed by the end of this clip"
            if n == 1:
                half = "work happens and is completed by the end of the clip"
            before_state = "already finished and unchanged: " + "; ".join(done) if done else "the house is still neglected"
            if "roof" not in [k for k in order[:si]] and key != "roof":
                before_state += f"; roof still: {OLD_ROOF}"
            action = info[key][0][0 if j < max(1, n // 2) else 1] if len(info[key][0]) > 1 else info[key][0][0]
            if key == "roof" and j >= max(1, n // 2):
                action += f"; the NEW roof color is {roof.split(',')[0].replace('new roof of ', '')} and never changes"
            p = (f"{CAMERA_LOCK}. {lock}. Stage {si+1} of {len(order)}: {action}. ({half}). "
                 f"{before_state}. Do not redo earlier stages, do not repaint finished work. "
                 "Natural realistic motion, locked-off camera, no jump cuts.")
            clip_prompts.append(p)
            stage_of_clip.append(key)
        done.append(done_text[key])
    all_done = "; ".join(done)
    drone = [
        ("single smooth aerial drone shot of the fully FINISHED restored house, no workers on the roof or ladders. "
         "Starts from the wide frontal view, rises slowly and begins a wide arc to the left around the house, "
         "revealing roof and the left side, steady even speed, no cuts, no dissolves, no jumps."),
        ("continuation of the same smooth aerial drone orbit: keeps arcing around the finished house showing the "
         "side, the path and both flower beds, steady even speed, then slows down and settles on a wide hero view of "
         "the whole restored house and plot in warm daylight, the camera comes to a gentle stop."),
    ][: n_final] if n_final == 2 else (["smooth aerial drone orbit of the finished house ending on a wide hero view, gentle stop."] if n_final else [])
    for k, d in enumerate(drone):
        clip_prompts.append(f"{lock}. Everything finished and unchanged: {all_done}. {d} Natural realistic daylight, no workers' roof work.")
        stage_of_clip.append("drone")
    return {
        "image_prompt": _before_image_prompt(prompt, story),
        "negative_image": "interior, indoor room, " + "CGI, 3d render, cartoon, illustration, studio lighting, oversaturated, text, watermark",
        "clip_prompts": clip_prompts,
        "stage_of_clip": stage_of_clip,
        "wan_negative_extra": WAN_NEG_EXTRA,
        "lock": lock,
        "stages": order,
        "alloc": alloc,
        "n_final": n_final,
        "soft_end": bool(n_final),
        "source": "heuristic",
    }


# ------------------------------------------------------------- image helpers
def anchor_chain_frame(frame: Path, anchor: Path) -> bool:
    """Gently cap saturation/contrast compounding in chained start frames
    (compare against an anchor frame from clip 1). Returns True if modified."""
    if not ANCHOR_ON:
        return False
    try:
        from PIL import Image, ImageEnhance, ImageStat
        a, f = Image.open(anchor).convert("RGB"), Image.open(frame).convert("RGB")
        def sat(im): return ImageStat.Stat(im.convert("HSV").split()[1]).mean[0]
        def con(im): return ImageStat.Stat(im.convert("L")).stddev[0]
        out, changed = f, False
        rs = sat(f) / max(1.0, sat(a))
        if rs > 1.08:
            out = ImageEnhance.Color(out).enhance(max(0.75, 1.08 / rs)); changed = True
        rc = con(out) / max(1.0, con(a))
        if rc > 1.10:
            out = ImageEnhance.Contrast(out).enhance(max(0.8, 1.10 / rc)); changed = True
        if changed:
            out.save(frame)
        return changed
    except Exception:
        return False


def soft_ending(video: Path, secs: float = SOFT_END_S) -> bool:
    """Fade the last `secs` to black (re-encode into temp, then replace)."""
    try:
        d = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
            capture_output=True, text=True, check=True).stdout.strip())
        tmp = video.with_name(video.stem + "_fade.mp4")
        has_a = bool(subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(video)],
            capture_output=True, text=True).stdout.strip())
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video),
               "-vf", f"fade=t=out:st={max(0.0, d - secs):.3f}:d={secs}", "-c:v", "libx264", "-crf", "18",
               "-preset", "medium", "-pix_fmt", "yuv420p"]
        cmd += (["-af", f"afade=t=out:st={max(0.0, d - secs):.3f}:d={secs}", "-c:a", "aac"] if has_a else ["-an"])
        cmd.append(str(tmp))
        subprocess.run(cmd, check=True)
        tmp.replace(video)
        return True
    except Exception:
        return False


# ------------------------------------------------------------ timed prompts
# "0-5 s: ...", "0–5с — ...", "5-10 сек: ...", "(10-15s) ...", "30–35: ..."
TIMED_RE = re.compile(
    r"(?:^|\n|[;.]\s|\(|\s)(\d{1,3})\s*(?:с|s|сек\w*|sec\w*)?\s*[-–—]\s*(\d{1,3})\s*(?:с|s|сек\w*|sec\w*)?\s*\)?\s*[:—–-]\s*",
    re.I)
NO_PEOPLE_RE = re.compile(r"(без людей|без рабочих|никаких людей|no people|no humans|no workers|людей нет)", re.I)
DRONE_RE = re.compile(r"(дрон|drone|aerial|облет|облёт|с высоты)", re.I)


def parse_timed_segments(prompt: str) -> tuple[str, list[dict]]:
    """Split '0-5s: A. 5-10s: B ...' into (header_text, [{start,end,text}]) ordered by start."""
    text = prompt or ""
    marks = [(m.start(), m.end(), int(m.group(1)), int(m.group(2))) for m in TIMED_RE.finditer(text)]
    marks = [m for m in marks if m[3] > m[2] and m[3] - m[2] <= 30]
    if len(marks) < 2:
        return text, []
    header = text[: marks[0][0]].strip()
    segs = []
    for k, (s0, e0, a, b) in enumerate(marks):
        end = marks[k + 1][0] if k + 1 < len(marks) else len(text)
        body = text[e0:end].strip(" \n;.,")
        segs.append({"start": a, "end": b, "text": body})
    segs.sort(key=lambda d: d["start"])
    # lines after the last segment's first line are global notes (style etc.), not part of the drone/last stage
    last = segs[-1]["text"].split("\n")
    if len(last) > 1:
        segs[-1]["text"] = last[0].strip(" ;.,")
        tail = " ".join(x.strip() for x in last[1:] if x.strip())
        header = (header + " " + tail).strip() if tail else header
    return header, segs


def build_timed_plan(prompt: str, n_clips: int, clip_s: float = 5.0) -> dict | None:
    """Each 5 s clip gets ONLY its own time segment; earlier segments are listed as finished and
    frozen, later ones as 'not yet'. This is the core fix: the whole prompt is never copied."""
    header, segs = parse_timed_segments(prompt)
    if not segs:
        return None
    no_people = bool(NO_PEOPLE_RE.search(prompt))
    clips, seg_of_clip = [], []
    total = int(n_clips) * clip_s
    scale = segs[-1]["end"] / total if segs[-1]["end"] > total else 1.0  # prompt longer than ordered video: squeeze, keep the ending
    for i in range(int(n_clips)):
        t0, t1 = i * clip_s * scale, (i + 1) * clip_s * scale
        best = max(range(len(segs)), key=lambda k: min(t1, segs[k]["end"]) - max(t0, segs[k]["start"]))
        seg_of_clip.append(best)
    for i, k in enumerate(seg_of_clip):
        seg = segs[k]
        # segment 0 that starts at 0 s is the START STATE, not a change
        start_state = segs[0]["text"] if segs[0]["start"] == 0 and k > 0 else ""
        done = [s["text"] for s in segs[(1 if start_state else 0):k]]
        later = [s["text"] for s in segs[k + 1:]]
        first_of_seg = i == 0 or seg_of_clip[i - 1] != k
        drone = bool(DRONE_RE.search(seg["text"]))
        parts = []
        if drone:
            # Last shot may keep style notes from the header (daylight, no people).
            if header:
                parts.append(header)
            parts.append("FINAL SHOT. Real aerial drone shot: the camera rises up and pulls back smoothly over the finished house, "
                         "revealing the roof, yard and street from above; nothing on the house changes. " + seg["text"])
        elif k == 0 and seg["start"] == 0:
            # Do NOT paste the story header ("restores itself") or a "NOT YET" list of later
            # stages. Wan I2V will generate whatever is written in the positive prompt,
            # including text after "do not show".
            parts.append(
                f"Locked tripod, eye-level front camera, no movement, no push-in, no pull-back, no tilt. "
                f"THIS PART (0-{seg['end']} s) is the STARTING STATE only, almost a still photograph: "
                f"{seg['text']}. Nothing is repaired, cleaned, painted, or replaced. "
                f"The camera must not rise, pull back, orbit, or fly. No drone, no aerial, no bird's-eye view."
            )
        else:
            # Short geometry lock, not the "restores itself" story header.
            parts.append("Fixed eye-level front camera, same framing as the previous frame, same house geometry, photorealistic natural daylight.")
            parts.append(f"THIS PART ({seg['start']}-{seg['end']} s) shows ONLY this change, completed by the end of the part: {seg['text']}")
            parts.append("Only the element named above changes; everything else stays pixel-identical.")
        # Do not dump the full wrecked start-state on later clips — that caused elements to revert.
        if done:
            parts.append("ALREADY DONE and must stay exactly as is, never reverted or redone: " + " | ".join(done))
        if later and not drone and not (k == 0 and seg['start'] == 0):
            later_labels = []
            for t in later:
                if DRONE_RE.search(t):
                    later_labels.append("any drone or aerial camera move")
                else:
                    later_labels.append(t.split(".")[0].strip()[:120])
            parts.append("Later stages are not in this part: " + " | ".join(later_labels))
        if no_people:
            parts.append("No people, no workers, no figures anywhere.")
        if not first_of_seg and not drone:
            parts.append("Continue and finish the same change; do not start anything else.")
        clips.append(". ".join(p.rstrip(" .") for p in parts) + ".")
    neg_extra = ", element reverting, undoing finished work, repainting, change outside the named element, grass on driveway, flowers on path"
    if no_people:
        neg_extra += ", people, person, worker, workers, human figure, crowd"
    clip_negatives = []
    for i, k in enumerate(seg_of_clip):
        if DRONE_RE.search(segs[k]["text"]):
            clip_negatives.append("")
        elif k == 0 and segs[k]["start"] == 0:
            clip_negatives.append(WAN_NEG_CLIP1)
        else:
            clip_negatives.append(WAN_NEG_AERIAL)
    first = segs[0]["text"]
    return {
        "image_prompt": ((header + " ") if header else "") + first + ". " + (OUTDOOR_SUFFIX if is_exterior(prompt) else ""),
        "negative_image": ("people, person, worker, " if no_people else "") + "CGI, 3d render, cartoon, text, watermark"
                          + (", interior, indoor room" if is_exterior(prompt) else ""),
        "clip_prompts": clips,
        "clip_negatives": clip_negatives,
        "stage_of_clip": [f"{segs[k]['start']}-{segs[k]['end']}" for k in seg_of_clip],
        "wan_negative_extra": WAN_NEG_EXTRA + neg_extra,
        "lock": header,
        "stages": [f"{s['start']}-{s['end']}" for s in segs],
        "alloc": [seg_of_clip.count(k) for k in range(len(segs))],
        "n_final": sum(1 for k in seg_of_clip if DRONE_RE.search(segs[k]["text"])),
        "soft_end": True,
        "source": "timed",
    }
