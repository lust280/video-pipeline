"""A continuous, locally synthesized instrumental bed for automatic videos."""
from __future__ import annotations

from array import array
from math import exp, pi, sin
from pathlib import Path
import sys
import wave

from .assemble import CancelFn, RenderError, ffmpeg_cmd, run

SAMPLE_RATE = 22_050
BEAT = 0.55
CHORDS = ((48, 55, 60, 64), (45, 52, 57, 60), (41, 48, 53, 57), (43, 50, 55, 59))
PATTERN = (0, 2, 1, 3, 0, 1, 2, 3)


def write_soundtrack(path: Path, duration: float, cancel: CancelFn | None) -> None:
    """Write a soft electric-piano arpeggio with a consistent rhythm and end fade."""
    size = round(duration * SAMPLE_RATE)
    step = round(BEAT / 2 * SAMPLE_RATE)
    tails: dict[int, list[float]] = {}
    for pitch in {note for chord in CHORDS for note in chord}:
        omega = 2 * pi * 440 * 2 ** ((pitch - 69) / 12) / SAMPLE_RATE
        tails[pitch] = [
            min(1, i / 140) * exp(-i / (SAMPLE_RATE * 0.21)) *
            (sin(omega * i) + 0.18 * sin(2 * omega * i) + 0.06 * sin(3 * omega * i))
            for i in range(step * 4)
        ]
    with wave.open(str(path), "wb") as track:
        track.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for tick, start in enumerate(range(0, size, step)):
            if cancel and cancel():
                raise RenderError("cancelled")
            notes = [
                tails[CHORDS[(tick - age) // 8 % len(CHORDS)][PATTERN[(tick - age) % 8]]]
                for age in range(min(tick + 1, 4))
            ]
            block = array("h")
            for i in range(min(step, size - start)):
                time = (start + i) / SAMPLE_RATE
                fade = max(0, min(1, time / 0.4, (duration - time) / 1.2))
                sample = sum(note[i + age * step] for age, note in enumerate(notes))
                block.append(round(4100 * fade * sample))
            if sys.byteorder != "little":
                block.byteswap()
            track.writeframesraw(block.tobytes())


def add_soundtrack(ffmpeg: str, video: Path, out: Path, duration: float,
                   cancel: CancelFn | None = None) -> None:
    bed = video.with_suffix(".wav")
    write_soundtrack(bed, duration, cancel)
    run(ffmpeg_cmd(ffmpeg, "-i", str(video), "-i", str(bed), "-map", "0:v:0", "-map", "1:a:0",
                   "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-ar", "44100", "-b:a", "128k",
                   "-movflags", "+faststart", str(out)), cancel)
