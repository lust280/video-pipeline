"""CPU-only preview backend: a storyboard video rendered with Pillow + ffmpeg (no GPU, no API keys).

Each scene becomes a title card (flat illustration of the kitchen at that renovation stage, scene title,
caption, step dots). ffmpeg adds a slow zoom per scene, cross-fades between scenes (xfade) and one
global progress bar, then encodes H.264 yuv420p with +faststart so browsers can stream it.
"""
from __future__ import annotations

import shutil
import textwrap
from pathlib import Path
from typing import Callable

from PIL import Image, ImageDraw, ImageFont

from .assemble import RenderError, ffmpeg_cmd, join_clips, run as _run, x264
from .config import Settings, WEBAPP_DIR
from .manifest import ASPECT_SIZE

FONT_DIR = WEBAPP_DIR / "assets" / "fonts"
ProgressFn = Callable[[float, str], None]
CancelFn = Callable[[], bool]


def find_ffmpeg(settings: Settings | None = None) -> str:
    """imageio-ffmpeg ships a static ffmpeg binary, so no system package is needed on Render."""
    if settings and settings.ffmpeg_bin:
        return settings.ffmpeg_bin
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        found = shutil.which("ffmpeg")
        if found:
            return found
    raise RenderError("ffmpeg not found. Install requirements.txt (imageio-ffmpeg) or set FFMPEG_BIN.")


def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    p = FONT_DIR / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")
    try:
        return ImageFont.truetype(str(p), size)
    except OSError:
        return ImageFont.load_default(size)


# ---------------------------------------------------------------- illustration
PALETTE = {
    "old": ((92, 74, 52), (36, 28, 22), (230, 205, 150)),
    "demolition": ((116, 70, 44), (40, 28, 26), (255, 176, 90)),
    "painting": ((64, 112, 126), (22, 38, 52), (200, 235, 240)),
    "cabinets": ((70, 112, 96), (20, 40, 38), (220, 240, 225)),
    "island": ((88, 112, 88), (26, 40, 32), (240, 232, 200)),
    "reveal": ((214, 160, 82), (60, 38, 40), (255, 244, 214)),
    "generic": ((70, 84, 120), (22, 26, 44), (230, 235, 250)),
}


def _gradient(size: tuple[int, int], top: tuple, bottom: tuple) -> Image.Image:
    w, h = size
    col = Image.linear_gradient("L").resize((1, h))  # 0..255 top->bottom
    mask = col.resize((w, h))
    return Image.composite(Image.new("RGB", size, bottom), Image.new("RGB", size, top), mask)


def _rr(d: ImageDraw.ImageDraw, box, r, fill, outline=None, width=1):
    d.rounded_rectangle(box, radius=r, fill=fill, outline=outline, width=width)


def draw_kitchen(d: ImageDraw.ImageDraw, box: tuple[int, int, int, int], stage: str) -> None:
    """A flat kitchen elevation inside `box`, state depending on the renovation stage."""
    x0, y0, x1, y1 = box
    w, h = x1 - x0, y1 - y0
    floor_y = y0 + int(h * 0.74)

    def X(f):
        return x0 + int(w * f)

    def Y(f):
        return y0 + int(h * f)

    wall = {
        "old": (214, 190, 128), "demolition": (150, 146, 140), "painting": (236, 232, 222),
        "cabinets": (238, 234, 224), "island": (238, 234, 224), "reveal": (250, 244, 232),
    }.get(stage, (225, 225, 230))
    floor = {
        "old": (120, 104, 84), "demolition": (110, 108, 106), "painting": (176, 156, 128),
        "cabinets": (190, 160, 120), "island": (190, 160, 120), "reveal": (206, 168, 120),
    }.get(stage, (150, 150, 150))
    _rr(d, box, 28, wall)
    d.rectangle((x0, floor_y, x1, y1), fill=floor)
    # floor boards / tiles
    for i in range(1, 8):
        xx = x0 + i * w // 8
        d.line((xx, floor_y, xx - (w // 20) + i * w // 80, y1), fill=tuple(max(0, c - 22) for c in floor), width=3)

    # window
    wx0, wy0, wx1, wy1 = X(0.40), Y(0.10), X(0.62), Y(0.46)
    sky = (255, 236, 190) if stage in ("reveal", "island") else (190, 214, 232)
    d.rectangle((wx0 - 10, wy0 - 10, wx1 + 10, wy1 + 10), fill=(250, 250, 250) if stage != "old" else (200, 180, 140))
    d.rectangle((wx0, wy0, wx1, wy1), fill=sky)
    d.line(((wx0 + wx1) // 2, wy0, (wx0 + wx1) // 2, wy1), fill=(245, 245, 245), width=8)
    d.line((wx0, (wy0 + wy1) // 2, wx1, (wy0 + wy1) // 2), fill=(245, 245, 245), width=8)

    if stage == "old":
        cab, cab2 = (92, 60, 38), (70, 46, 30)
        _cabinet_row(d, X(0.04), Y(0.14), X(0.36), Y(0.40), 2, cab, cab2, (190, 160, 90))
        _cabinet_row(d, X(0.66), Y(0.14), X(0.96), Y(0.40), 2, cab, cab2, (190, 160, 90))
        _cabinet_row(d, X(0.04), Y(0.54), X(0.96), floor_y - 4, 6, cab, cab2, (190, 160, 90))
        d.rectangle((X(0.03), Y(0.50), X(0.97), Y(0.54)), fill=(150, 126, 96))
        for fx, fy in ((0.12, 0.62), (0.52, 0.66), (0.80, 0.6)):  # stains / wear
            d.ellipse((X(fx), Y(fy), X(fx) + 40, Y(fy) + 22), fill=(60, 40, 26))
        for k in range(6):
            d.line((X(0.05 + k * 0.17), Y(0.02), X(0.07 + k * 0.17), Y(0.1)), fill=(160, 134, 90), width=3)  # peeling
    elif stage == "demolition":
        for i in range(10):  # studs
            xx = X(0.03 + i * 0.1)
            d.rectangle((xx, Y(0.02), xx + 22, floor_y), fill=(190, 150, 96))
        d.rectangle((X(0.03), Y(0.30), X(0.97), Y(0.34)), fill=(170, 130, 84))
        _cabinet_row(d, X(0.04), Y(0.54), X(0.30), floor_y - 4, 2, (92, 60, 38), (70, 46, 30), (190, 160, 90))
        for (a, b, c_) in ((0.36, 0.70, 0.12), (0.52, 0.76, 0.16), (0.70, 0.72, 0.10), (0.80, 0.80, 0.14)):  # rubble
            d.polygon([(X(a), Y(b) + 60), (X(a) + 40, Y(b) - 10), (X(a + c_), Y(b) + 60)], fill=(96, 84, 74))
            d.rectangle((X(a) + 20, Y(b) + 30, X(a) + 80, Y(b) + 60), fill=(132, 96, 64))
        for k in range(14):  # dust
            d.ellipse((X(0.1 + k * 0.06), Y(0.18 + (k % 4) * 0.1), X(0.1 + k * 0.06) + 14, Y(0.18 + (k % 4) * 0.1) + 14), fill=(220, 210, 196))
        for i in range(0, 12):  # hazard tape
            xa = X(0.03 + i * 0.08)
            d.polygon([(xa, Y(0.88)), (xa + 40, Y(0.88)), (xa + 70, Y(0.94)), (xa + 30, Y(0.94))], fill=(250, 204, 40) if i % 2 == 0 else (30, 30, 30))
    elif stage == "painting":
        d.rectangle((X(0.0), Y(0.0), X(0.5), floor_y), fill=(236, 232, 222))  # fresh paint half
        d.rectangle((X(0.5), Y(0.0), X(1.0), floor_y), fill=(176, 172, 164))
        d.rectangle((X(0.49), Y(0.0), X(0.51), floor_y), fill=(250, 250, 250))
        d.rectangle((wx0 - 10, wy0 - 10, wx1 + 10, wy1 + 10), fill=(250, 250, 250))
        d.rectangle((wx0, wy0, wx1, wy1), fill=sky)
        _rr(d, (X(0.54), Y(0.34), X(0.78), Y(0.40)), 10, (60, 140, 170))  # roller
        d.line((X(0.78), Y(0.37), X(0.86), Y(0.37)), fill=(70, 70, 70), width=8)
        d.line((X(0.86), Y(0.37), X(0.86), Y(0.58)), fill=(70, 70, 70), width=8)
        _rr(d, (X(0.10), Y(0.70), X(0.24), floor_y + 30), 8, (240, 240, 240), (150, 150, 150), 4)  # paint bucket
        d.rectangle((X(0.10), Y(0.70), X(0.24), Y(0.74)), fill=(60, 140, 170))
        d.rectangle((X(0.03), floor_y - 40, X(0.97), floor_y - 30), fill=(220, 200, 120))  # tape
    else:  # cabinets / island / reveal
        cab = (126, 160, 134) if stage != "reveal" else (112, 150, 124)
        cab2 = (98, 132, 108)
        hw = (200, 170, 90)
        _cabinet_row(d, X(0.04), Y(0.12), X(0.36), Y(0.42), 2, cab, cab2, hw)
        _cabinet_row(d, X(0.68), Y(0.12), X(0.96), Y(0.42), 2, cab, cab2, hw)
        _cabinet_row(d, X(0.04), Y(0.54), X(0.96), floor_y - 4, 6, cab, cab2, hw)
        d.rectangle((X(0.03), Y(0.50), X(0.97), Y(0.54)), fill=(246, 246, 244))  # quartz counter
        d.rectangle((X(0.12), Y(0.12), X(0.30), Y(0.20)), fill=(60, 60, 64))  # hood
        _rr(d, (X(0.36), Y(0.60), X(0.52), floor_y - 12), 8, (70, 72, 78))  # oven
        d.rectangle((X(0.38), Y(0.64), X(0.50), Y(0.70)), fill=(30, 30, 34))
        if stage in ("island", "reveal"):
            ix0, ix1, iy0, iy1 = X(0.16), X(0.84), Y(0.74), Y(0.94)
            _rr(d, (ix0, iy0, ix1, iy1), 10, (244, 242, 236), (200, 196, 188), 4)
            d.rectangle((ix0 - 12, iy0 - 14, ix1 + 12, iy0 + 6), fill=(252, 252, 250))
            for k in range(3):
                sx = ix0 + (ix1 - ix0) * (0.2 + 0.3 * k)
                d.rectangle((sx, iy1, sx + 16, iy1 + 40), fill=(80, 60, 44))
                d.ellipse((sx - 22, iy1 - 16, sx + 38, iy1 + 12), fill=(196, 140, 70))
            for k in range(3):  # pendants
                px = ix0 + (ix1 - ix0) * (0.2 + 0.3 * k)
                d.line((px, y0 + 4, px, Y(0.58)), fill=(60, 50, 40), width=4)
                d.polygon([(px - 34, Y(0.66)), (px + 34, Y(0.66)), (px + 14, Y(0.58)), (px - 14, Y(0.58))], fill=(196, 150, 70))
                if stage == "reveal":
                    d.ellipse((px - 20, Y(0.66) - 4, px + 20, Y(0.66) + 18), fill=(255, 236, 160))
        if stage == "reveal":
            d.ellipse((X(0.50), Y(0.40), X(0.60), Y(0.50)), fill=(220, 70, 60))  # fruit bowl
            d.ellipse((X(0.56), Y(0.42), X(0.64), Y(0.50)), fill=(240, 180, 50))
            d.rectangle((X(0.84), Y(0.38), X(0.88), Y(0.50)), fill=(110, 80, 50))
            for k in range(5):
                d.ellipse((X(0.82) + k * 6, Y(0.26) + (k % 2) * 20, X(0.82) + k * 6 + 44, Y(0.26) + (k % 2) * 20 + 30), fill=(70, 150, 90))
            for k in range(7):  # sparkles
                sx, sy = X(0.1 + k * 0.13), Y(0.08 + (k * 37 % 30) / 100)
                d.polygon([(sx, sy - 16), (sx + 5, sy - 5), (sx + 16, sy), (sx + 5, sy + 5), (sx, sy + 16), (sx - 5, sy + 5), (sx - 16, sy), (sx - 5, sy - 5)], fill=(255, 250, 220))


def _cabinet_row(d, x0, y0, x1, y1, n, fill, fill2, handle):
    cw = (x1 - x0) / n
    for i in range(n):
        a, b = x0 + int(i * cw) + 3, x0 + int((i + 1) * cw) - 3
        _rr(d, (a, y0, b, y1), 8, fill, fill2, 4)
        _rr(d, (a + 10, y0 + 10, b - 10, y1 - 10), 6, None, fill2, 3)
        hx = b - 22 if i % 2 == 0 else a + 22
        d.rectangle((hx - 4, (y0 + y1) // 2 - 18, hx + 4, (y0 + y1) // 2 + 18), fill=handle)


def make_card(scene: dict, index: int, total: int, size: tuple[int, int], title: str, out: Path) -> Path:
    W, H = size
    s = W / 1080
    top, bottom, accent = PALETTE.get(scene["stage"], PALETTE["generic"])
    img = _gradient(size, top, bottom)
    d = ImageDraw.Draw(img)

    def S(v):
        return int(v * s)

    pad = S(56)
    portrait = H >= W
    # step chip
    chip = f"STEP {index + 1} / {total}"
    f_small = _font(True, S(36))
    tw = d.textlength(chip, font=f_small)
    _rr(d, (pad, S(70), pad + tw + S(56), S(70) + S(70)), S(35), bottom, accent, S(3))
    d.text((pad + S(28), S(70) + S(14)), chip, font=f_small, fill=accent)
    d.text((W - pad, S(70) + S(14)), scene["stage"].upper(), font=f_small, fill=accent, anchor="ra")

    # illustration
    if portrait:
        box = (pad, S(210), W - pad, S(210) + int((W - 2 * pad) * 0.92))
    else:
        box = (pad + W // 2, S(150), W - pad, H - S(150))
    if scene["stage"] != "generic":
        draw_kitchen(d, box, scene["stage"])
    ill_bottom = box[3]

    # title + caption
    f_title = _font(True, S(86 if portrait else 70))
    f_cap = _font(False, S(46 if portrait else 38))
    tx = pad
    ty = ill_bottom + S(64) if portrait else S(300)
    wrap_w = 18 if portrait else 16
    for line in textwrap.wrap(scene["title"], wrap_w)[:3]:
        d.text((tx, ty), line, font=f_title, fill=(255, 255, 255))
        ty += int(f_title.size * 1.15)
    ty += S(24)
    for line in textwrap.wrap(scene["caption"], 30 if portrait else 28)[:5]:
        d.text((tx, ty), line, font=f_cap, fill=tuple(min(255, c + 10) for c in accent))
        ty += int(f_cap.size * 1.35)

    # step dots
    dot_y = H - S(150)
    gap = S(46)
    for i in range(total):
        cx = pad + S(14) + i * gap
        if cx > W - pad:
            break
        r = S(14) if i == index else S(9)
        d.ellipse((cx - r, dot_y - r, cx + r, dot_y + r), fill=accent if i <= index else bottom, outline=accent, width=S(3))
    f_mark = _font(False, S(30))
    d.text((pad, H - S(100)), f"STORYBOARD PREVIEW  -  {title}"[:60], font=f_mark, fill=(255, 255, 255))
    img.save(out, "PNG")
    img.close()
    return out


# ---------------------------------------------------------------- video

def cgroup_memory_limit() -> int | None:
    """Bytes of RAM the process is allowed, or None if unlimited / unknown (cgroup v1 or v2)."""
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            raw = Path(path).read_text().strip()
        except OSError:
            continue
        if raw and raw != "max":
            try:
                n = int(raw)
            except ValueError:
                continue
            if 0 < n < (1 << 62):  # ignore "no limit" sentinels
                return n
    return None


def pick_work_size(target: tuple[int, int], settings: Settings) -> tuple[int, int]:
    """On a 512 MB Render free instance, render the storyboard at 720p-tall and scale up at the end."""
    cap = int(getattr(settings, "preview_work_max_height", 0) or 0)
    if cap <= 0:
        lim = cgroup_memory_limit()
        cap = 1280 if (lim is not None and lim <= 768 * 1024 * 1024) else target[1]
    if cap >= target[1]:
        return target
    w, h = target
    h2 = cap if cap % 2 == 0 else cap - 1
    w2 = max(2, int(round(w * h2 / h)) // 2 * 2)
    return w2, h2


def render_preview(
    manifest: dict,
    out_path: Path,
    settings: Settings,
    progress: ProgressFn | None = None,
    cancelled: CancelFn | None = None,
    scale: float = 1.0,
) -> Path:
    """Render the manifest into an MP4. `scale` < 1 renders a smaller video (used by tests)."""
    progress = progress or (lambda f, m: None)
    ffmpeg = find_ffmpeg(settings)
    brief = manifest["brief"]
    TW, TH = ASPECT_SIZE[brief["aspect"]]
    TW, TH = (int(TW * scale) // 2 * 2, int(TH * scale) // 2 * 2)
    W, H = pick_work_size((TW, TH), settings)
    fps = int(settings.preview_fps or brief["fps"])
    scenes = manifest["scenes"]
    n = len(scenes)
    tdur = manifest["transition"]["duration_s"] if n > 1 else 0.0
    ttype = manifest["transition"]["type"]
    work = out_path.parent / (out_path.stem + "_work")
    work.mkdir(parents=True, exist_ok=True)
    clips: list[Path] = []
    try:
        for i, sc in enumerate(scenes):
            if cancelled and cancelled():
                raise RenderError("cancelled")
            progress(0.02 + 0.70 * i / n, f"Rendering scene {i + 1}/{n}: {sc['title']}")
            card = make_card(sc, i, n, (W, H), manifest["title"], work / f"card_{i:02d}.png")
            length = sc["duration_s"] + (tdur if i < n - 1 else 0.0)
            clip = work / f"clip_{i:02d}.mp4"
            # Slow zoom via scale+crop (zoompan holds every frame in RAM and OOMs a 512 MB instance).
            vf = (
                f"scale=trunc(iw*1.07/2)*2:trunc(ih*1.07/2)*2,"
                f"crop={W}:{H}:'(in_w-out_w)*t/{length:.3f}':'(in_h-out_h)*t/{length:.3f}',"
                f"fps={fps},format=yuv420p"
            )
            _run(
                ffmpeg_cmd(ffmpeg, "-loop", "1", "-framerate", str(fps), "-i", str(card),
                           "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                           "-vf", vf, "-map", "0:v", "-map", "1:a", "-t", f"{length:.3f}")
                + x264("ultrafast", 18, "64k") + [str(clip)],
                cancelled,
            )
            card.unlink(missing_ok=True)
            clips.append(clip)

        progress(0.75, "Joining scenes with transitions")
        join_clips(ffmpeg, clips, [s_["duration_s"] for s_ in scenes], ttype, tdur, W, H, fps,
                   out_path, work, settings.preview_preset, cancelled, out_size=(TW, TH))
        progress(1.0, "Preview ready")
        return out_path
    finally:
        shutil.rmtree(work, ignore_errors=True)
