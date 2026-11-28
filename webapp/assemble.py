"""ffmpeg helpers shared by both backends: normalise clips, cross-fade them together, add a progress bar."""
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


def has_audio(ffmpeg: str, path: Path) -> bool:
    r = subprocess.run([ffmpeg, "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    return "Audio:" in (r.stderr or "")


def normalise_clip(ffmpeg: str, src: Path, dst: Path, W: int, H: int, fps: int, length: float,
                   preset: str, cancel: CancelFn | None = None) -> Path:
    """Re-encode `src` to exactly WxH @ fps, `length` seconds, with a stereo audio track (silent if none)."""
    vf = (
        f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps={fps},"
        f"tpad=stop_mode=clone:stop_duration={length:.3f},trim=duration={length:.3f},setpts=PTS-STARTPTS,format=yuv420p"
    )
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-i", str(src)]
    if has_audio(ffmpeg, src):
        af = f"aresample=44100,aformat=channel_layouts=stereo,apad,atrim=duration={length:.3f},asetpts=PTS-STARTPTS"
        cmd += ["-vf", vf, "-af", af]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-vf", vf, "-map", "0:v", "-map", "1:a", "-t", f"{length:.3f}"]
    cmd += ["-c:v", "libx264", "-preset", preset, "-crf", "20", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", str(dst)]
    run(cmd, cancel)
    return dst


def join_clips(ffmpeg: str, clips: list[Path], durations: list[float], ttype: str, tdur: float,
               W: int, H: int, fps: int, out: Path, workdir: Path, preset: str,
               cancel: CancelFn | None = None) -> Path:
    """Cross-fade normalised clips (each of length duration_i + tdur, last = duration_n) and add a progress bar.

    Output length is exactly sum(durations). Audio is cross-faded with acrossfade.
    """
    n = len(clips)
    total = sum(durations)
    inputs: list[str] = []
    for c in clips:
        inputs += ["-i", str(c)]
    chain: list[str] = []
    last, acc = "[0:v]", 0.0
    alast = "[0:a]"
    for i in range(1, n):
        acc += durations[i - 1]
        chain.append(f"{last}[{i}:v]xfade=transition={ttype}:duration={tdur}:offset={acc:.3f}[x{i}]")
        chain.append(f"{alast}[{i}:a]acrossfade=d={tdur}[a{i}]")
        last, alast = f"[x{i}]", f"[a{i}]"
    bar_h = max(8, H // 120)
    bar = workdir / "bar.png"
    Image.new("RGB", (W, bar_h), (255, 255, 255)).save(bar)
    chain.append(f"{last}[{n}:v]overlay=x='-W+W*t/{total:.3f}':y={H - bar_h}:eval=frame:shortest=1[vout]")
    cmd = (
        [ffmpeg, "-y", "-loglevel", "error"] + inputs
        + ["-loop", "1", "-framerate", str(fps), "-i", str(bar), "-filter_complex", ";".join(chain),
           "-map", "[vout]", "-map", alast if n > 1 else "0:a", "-t", f"{total:.3f}",
           "-c:v", "libx264", "-preset", preset, "-crf", "22", "-pix_fmt", "yuv420p", "-profile:v", "high",
           "-r", str(fps), "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out)]
    )
    run(cmd, cancel)
    return out


def cleanup(path: Path) -> None:
    shutil.rmtree(path, ignore_errors=True)
