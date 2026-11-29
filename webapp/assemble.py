"""ffmpeg helpers shared by both backends: normalise clips, cross-fade them together, add a progress bar.

Joins are done pairwise (only two clips in memory at a time) and every ffmpeg process is limited to one
thread so a 512 MB Render free instance can finish a 1080x1920 preview without being OOM-killed.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable

from PIL import Image

CancelFn = Callable[[], bool]


class RenderError(RuntimeError):
    pass


def run(cmd: list[str], cancel: CancelFn | None = None, timeout: float = 3600) -> str:
    """Run ffmpeg, polling a cancel flag. Returns stderr; raises RenderError on failure."""
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    err = ""
    waited = 0.0
    try:
        while True:
            try:
                _, err = p.communicate(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                waited += 0.5
                if cancel and cancel():
                    p.kill()
                    p.communicate()
                    raise RenderError("cancelled")
                if waited > timeout:
                    p.kill()
                    p.communicate()
                    raise RenderError("ffmpeg timed out")
    finally:
        if p.poll() is None:
            p.kill()
    if p.returncode != 0:
        raise RenderError("ffmpeg failed: " + (err or "")[-800:])
    return err or ""


def ffmpeg_cmd(ffmpeg: str, *extra: str) -> list[str]:
    return [ffmpeg, "-y", "-loglevel", "error", "-threads", "1", "-filter_threads", "1", *extra]


def x264(preset: str, crf: str | int = "22", audio_bitrate: str = "128k") -> list[str]:
    return [
        "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-x264-params", "threads=1:sliced-threads=0",
        "-c:a", "aac", "-b:a", audio_bitrate,
    ]


def has_audio(ffmpeg: str, path: Path) -> bool:
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    return "Audio:" in (r.stderr or "")


def extract_last_frame(ffmpeg: str, src: Path, dst: Path, width: int | None = None,
                       height: int | None = None, cancel: CancelFn | None = None) -> Path:
    """Grab the last frame of a clip (ffmpeg -sseof -0.05) as a JPEG, optionally resized."""
    vf = "format=yuv420p"
    if width and height:
        vf = (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
              f"crop={width}:{height},setsar=1,{vf}")
    run(ffmpeg_cmd(ffmpeg, "-sseof", "-0.05", "-i", str(src), "-frames:v", "1", "-q:v", "2",
                   "-vf", vf, str(dst)), cancel)
    if not dst.exists() or dst.stat().st_size == 0:
        raise RenderError(f"Could not extract the last frame from {src.name}.")
    return dst


def normalise_clip(ffmpeg: str, src: Path, dst: Path, W: int, H: int, fps: int, length: float,
                   preset: str, cancel: CancelFn | None = None) -> Path:
    """Re-encode `src` to exactly WxH @ fps, `length` seconds, with a stereo audio track (silent if none)."""
    vf = (
        f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps={fps},"
        f"tpad=stop_mode=clone:stop_duration={length:.3f},trim=duration={length:.3f},setpts=PTS-STARTPTS,format=yuv420p"
    )
    cmd = ffmpeg_cmd(ffmpeg)
    if has_audio(ffmpeg, src):
        af = f"aresample=44100,aformat=channel_layouts=stereo,apad,atrim=duration={length:.3f},asetpts=PTS-STARTPTS"
        cmd += ["-i", str(src), "-vf", vf, "-af", af]
    else:
        cmd += ["-i", str(src), "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-vf", vf, "-map", "0:v", "-map", "1:a", "-t", f"{length:.3f}"]
    cmd += x264(preset, 20) + [str(dst)]
    run(cmd, cancel)
    return dst


def _xfade_pair(ffmpeg: str, a: Path, b: Path, dst: Path, ttype: str, tdur: float, offset: float,
                out_len: float, preset: str, cancel: CancelFn | None) -> Path:
    if tdur <= 0:
        # hard cut: concat the two clips as-is
        filt = "[0:v][0:a][1:v][1:a]concat=n=2:v=1:a=1[vout][aout]"
    else:
        filt = (
            f"[0:v][1:v]xfade=transition={ttype}:duration={tdur}:offset={offset:.3f}[vout];"
            f"[0:a][1:a]acrossfade=d={tdur}[aout]"
        )
    cmd = (
        ffmpeg_cmd(ffmpeg, "-i", str(a), "-i", str(b), "-filter_complex", filt,
                   "-map", "[vout]", "-map", "[aout]", "-t", f"{out_len:.3f}")
        + x264(preset, 22) + [str(dst)]
    )
    run(cmd, cancel)
    return dst


def _add_progress_bar(ffmpeg: str, src: Path, dst: Path, W: int, H: int, fps: int, total: float,
                      preset: str, workdir: Path, cancel: CancelFn | None,
                      src_w: int | None = None, src_h: int | None = None) -> Path:
    bar_h = max(8, H // 120)
    bar = workdir / "bar.png"
    Image.new("RGB", (W, bar_h), (255, 255, 255)).save(bar)
    sw, sh = src_w or W, src_h or H
    if (sw, sh) != (W, H):
        vchain = f"[0:v]scale={W}:{H}:flags=lanczos,setsar=1,format=yuv420p[vsc];[vsc][1:v]"
    else:
        vchain = "[0:v][1:v]"
    filt = f"{vchain}overlay=x='-W+W*t/{total:.3f}':y={H - bar_h}:eval=frame:shortest=1[vout]"
    cmd = (
        ffmpeg_cmd(ffmpeg, "-i", str(src), "-loop", "1", "-framerate", str(fps), "-i", str(bar),
                   "-filter_complex", filt, "-map", "[vout]", "-map", "0:a", "-t", f"{total:.3f}")
        + x264(preset, 22) + ["-profile:v", "high", "-r", str(fps), "-movflags", "+faststart", str(dst)]
    )
    run(cmd, cancel)
    return dst


def join_clips(ffmpeg: str, clips: list[Path], durations: list[float], ttype: str, tdur: float,
               W: int, H: int, fps: int, out: Path, workdir: Path, preset: str,
               cancel: CancelFn | None = None, out_size: tuple[int, int] | None = None) -> Path:
    """Cross-fade normalised clips pairwise and overlay a progress bar.

    Each clip i < n-1 must be duration_i + tdur long; the last clip is duration_n long.
    Output length is exactly sum(durations). Audio is cross-faded with acrossfade.
    `out_size` (default W,H) is the final frame size; clips are scaled up in the last pass if smaller.
    """
    n = len(clips)
    if n == 0:
        raise RenderError("no clips to join")
    total = sum(durations)
    current = clips[0]
    acc = durations[0]
    made: list[Path] = []
    for i in range(1, n):
        nxt = workdir / f"join_{i:02d}.mp4"
        last = i == n - 1
        out_len = acc + durations[i] + (0.0 if last else tdur)
        _xfade_pair(ffmpeg, current, clips[i], nxt, ttype, tdur, acc, out_len, preset, cancel)
        if current in made:
            current.unlink(missing_ok=True)
        current = nxt
        made.append(nxt)
        acc += durations[i]
    fw, fh = out_size or (W, H)
    _add_progress_bar(ffmpeg, current, out, fw, fh, fps, total, preset, workdir, cancel, W, H)
    return out


def join_cut_clips(ffmpeg: str, clips: list[Path], out: Path, workdir: Path,
                   cancel: CancelFn | None = None) -> Path:
    """Join clips normalised to matching H.264/AAC streams without re-encoding."""
    listing = workdir / "clips.ffconcat"
    if any(clip.parent != workdir or not clip.name.replace("_", "").replace(".", "").isalnum()
           for clip in clips):
        raise RenderError("invalid normalised clip path")
    listing.write_text("ffconcat version 1.0\n" + "".join(f"file '{clip.name}'\n" for clip in clips))
    run(ffmpeg_cmd(ffmpeg, "-f", "concat", "-safe", "1", "-i", str(listing),
                   "-c", "copy", "-movflags", "+faststart", str(out)), cancel)
    return out


def cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
