"""Composite guided renovation clips over an immutable project master."""
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter

from .assemble import ffmpeg_cmd, run


def fixed_camera_clip(ffmpeg, source, output, start, end, master, width, height, fps, seconds, cancel):
    with Image.open(start) as initial, Image.open(end) as final, Image.open(master) as background:
        dims = width, height
        first = initial.convert("RGB").resize(dims)
        last = final.convert("RGB").resize(dims)
        base = background.convert("RGB").resize(dims)
        # Lock every anchor pixel that the current stage leaves unchanged.
        # Use a small tolerance for JPEG encoding and a margin around the edit.
        diff = ImageChops.difference(first, last)
        r, g, b = diff.split()
        mask = ImageChops.lighter(ImageChops.lighter(r, g), b)
        mask = mask.point(lambda value: 255 if value > 20 else 0).filter(ImageFilter.MaxFilter(9))
        mask_path = output.with_suffix(".mask.png")
        mask.save(mask_path)
        still = Image.composite(first, base, ImageChops.difference(first, base).convert("L").point(
            lambda value: 255 if value else 0))
        still_path = output.with_suffix(".still.png")
        still.save(still_path)
    count = round(seconds * fps)
    run(ffmpeg_cmd(ffmpeg, "-loop", "1", "-framerate", str(fps), "-i", str(still_path),
        "-i", str(source), "-loop", "1", "-framerate", str(fps), "-i", str(mask_path),
        "-filter_complex_threads", "1", "-filter_complex",
        f"[0:v]format=gbrp[bg];[1:v]scale={width}:{height},setsar=1,fps={fps},format=gbrp[fg];"
        "[2:v]format=gbrp[m];[bg][fg][m]maskedmerge,format=yuv420p[v]",
        "-map", "[v]", "-map", "1:a?", "-frames:v", str(count), "-t", str(seconds),
        "-c:v", "libx264", "-threads", "1", "-preset", "fast", "-crf", "16",
        "-c:a", "aac", str(output)), cancel)
