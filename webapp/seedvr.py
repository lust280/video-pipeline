"""Lossless chunk processing on an existing, provisioned ComfyUI worker."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import uuid

from .assemble import RenderError, run
from .comfy import ComfyClient, ComfyError, load_workflow, missing_models
from .config import REPO_ROOT
from .preview import find_ffmpeg
from .vast import VastClient, comfy_url_from_instance, find_reusable_instance

WORKFLOW = REPO_ROOT / "skills/video-upscale/workflows/seedvr2_video_upscale.api.json"


def graph_for(input_file, output_prefix, width, multiplier, rate, info):
    graph = load_workflow(WORKFLOW)
    for node in ("116", "130"):
        del graph[node]
    graph["1"]["inputs"]["file"] = input_file
    resize = graph["111"]["inputs"]
    resize["resize_type"] = "scale dimensions"
    resize.pop("resize_type.multiplier")
    resize.update({"resize_type.width": width, "resize_type.height": width * 16 // 9,
                   "resize_type.crop": "disabled"})
    # Segmented VAE reduces peak memory; every chunk stays in one temporal pass.
    for node in ("106", "110"):
        graph[node]["inputs"].update(tile_size=384, overlap=96, temporal_size=16, temporal_overlap=4)
    graph["113"]["inputs"]["color_correction_method"] = "wavelet"
    images = ["113", 0]
    if multiplier > 1:
        graph["131"] = {"class_type": "RIFE VFI", "inputs": {
            "frames": images, "ckpt_name": "rife49.pth", "multiplier": multiplier,
            "clear_cache_after_n_frames": 8, "fast_mode": True, "ensemble": False,
            "scale_factor": 1.0, "dtype": "float32", "torch_compile": False, "batch_size": 1,
        }}
        images = ["131", 0]
    graph["132"] = {"class_type": "VHS_VideoCombine", "inputs": {
        "images": images, "frame_rate": float(rate * multiplier), "loop_count": 0,
        "filename_prefix": output_prefix, "format": "video/ffv1-mkv", "pingpong": False,
        "save_output": False,
    }}
    missing = sorted({entry["class_type"] for entry in graph.values()} - info.keys())
    if missing:
        raise RenderError(f"GPU setup is missing nodes: {', '.join(missing)}.")
    required = info["RIFE VFI"]["input"]["required"] if multiplier > 1 else {}
    for key in ("dtype", "torch_compile", "batch_size"):
        if key not in required and multiplier > 1:
            graph["131"]["inputs"].pop(key)
    models = missing_models(graph, info)
    if models:
        raise RenderError("GPU setup is missing SeedVR2 weights: " + "; ".join(models))
    return graph


def get_comfy(settings, cancelled=None, endpoint=None):
    url = endpoint or os.environ.get("SEEDVR_COMFYUI_URL")
    if not url and settings.comfy_url_ok():
        url = settings.comfyui_url
    if not url and settings.vast_key_ok():
        vast = VastClient(settings.vast_api_key, settings.vast_api_base)
        instance = find_reusable_instance(vast.list_instances())
        if instance and instance.get("actual_status") == "running":
            url = comfy_url_from_instance(instance, settings.comfy_scheme)
    if not url:
        raise RenderError("SeedVR2 requires a running ComfyUI worker with a reachable port 8188.")
    comfy = ComfyClient(url, settings.comfyui_token, settings.comfy_verify_tls)
    try:
        comfy.wait_ready(settings.comfy_ready_timeout_s, cancelled)
    except ComfyError as error:
        if str(error) == "cancelled":
            raise RenderError("cancelled") from error
        raise RenderError("SeedVR2 ComfyUI did not respond before COMFY_READY_TIMEOUT_S.") from error
    return comfy


def probe(source):
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RenderError("ffprobe is required for SeedVR2.")
    data = subprocess.check_output([ffprobe, "-v", "error", "-select_streams", "v:0",
                                    "-show_streams", "-show_format", "-of", "json", str(source)])
    metadata = json.loads(data)
    if not metadata["streams"]:
        raise RenderError("The source does not contain a video stream.")
    video = metadata["streams"][0]
    if video["height"] * 9 != video["width"] * 16:
        raise RenderError("SeedVR2 currently expects a 9:16 portrait source.")
    try:
        rate = Fraction(video["avg_frame_rate"])
        raw_duration = video.get("duration")
        if raw_duration in (None, "N/A"):
            raw_duration = metadata["format"]["duration"]
        duration = float(raw_duration)
    except (KeyError, ValueError, ZeroDivisionError) as error:
        raise RenderError("The source duration or frame rate is invalid.") from error
    if rate <= 0 or duration <= 0 or not math.isfinite(duration):
        raise RenderError("The source duration or frame rate is invalid.")
    frame_count = video.get("nb_frames")
    if frame_count in (None, "N/A", "0"):
        frame_count = decoded_frames(source)
    if not frame_count or int(frame_count) < 1:
        raise RenderError("Could not verify the number of source frames.")
    return rate, int(frame_count)


def decoded_frames(path):
    """Reject a short stream or any errors reported while decoding it."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_frames",
         "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=90,
    )
    count = result.stdout.strip()
    return int(count) if result.returncode == 0 and not result.stderr.strip() and count.isdecimal() else None


@dataclass(frozen=True)
class Window:
    start: int
    read: int
    keep_from: int
    keep_count: int


def windows(frame_count, size, overlap):
    if size < 5 or (size - 1) % 4 or not 0 <= overlap < size:
        raise ValueError("Expected a 4n+1 window and smaller nonnegative overlap.")
    stride = size - overlap
    left = overlap // 2
    for first in range(0, frame_count, stride):
        count = min(stride, frame_count - first)
        start = max(0, min(first - left, frame_count - size))
        yield Window(start, min(size, frame_count - start), first - start, count)


def write_state(path, state):
    temporary = path.with_suffix(".json.part")
    temporary.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temporary.replace(path)


def checkpoint_state(path, plan):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict) or state.get("plan") != plan or not isinstance(state.get("chunks"), dict):
        state = {"plan": plan, "chunks": {}}
        write_state(path, state)
    return state


def recover_chunk(work, i, expected, state, state_path, storage, cache_id):
    chunk = work / f"enhanced-{i}.mkv"
    temporary = work / f"enhanced-{i}.mkv.part"
    record = str(i)
    if not chunk.exists() or state["chunks"].get(record) != expected or decoded_frames(chunk) != expected:
        chunk.unlink(missing_ok=True)
        if state["chunks"].pop(record, None) is not None:
            write_state(state_path, state)
        temporary.unlink(missing_ok=True)
        if storage is None or not storage.load(cache_id, i, temporary):
            return None
        if decoded_frames(temporary) != expected:
            temporary.unlink(missing_ok=True)
            return None
        temporary.replace(chunk)
        state["chunks"][record] = expected
        write_state(state_path, state)
    return chunk


def render_chunk(comfy, info, work, name, index, width, rate, mult, size,
                 window, source, args, settings, cancelled):
    part = work / f"source-{index}.mkv"
    end = window.start + window.read
    run(args + ["-i", str(source), "-map", "0:v:0", "-an", "-vf",
                f"trim=start_frame={window.start}:end_frame={end},setpts=N/({rate}*TB),"
                f"tpad=stop_mode=clone:stop={size-window.read}",
                "-frames:v", str(size), "-c:v", "ffv1", str(part)], cancelled)
    with part.open("rb") as stream:
        response = comfy.s.post(comfy.base + "/upload/image",
                                files={"image": (name + ".mkv", stream, "video/x-matroska")},
                                data={"type": "input"}, timeout=120)
        response.raise_for_status()
        file = response.json()
    graph = graph_for("/".join(filter(None, (file.get("subfolder"), file["name"]))),
                      name, width, mult, rate, info)
    entry = comfy.wait(comfy.submit(graph), settings.shot_timeout_s, cancelled)
    produced = entry.get("outputs", {}).get("132", {}).get("gifs", [])
    if len(produced) != 1 or not produced[0]["filename"].startswith(name):
        raise RenderError("ComfyUI did not return the expected lossless SeedVR2 output.")
    item = produced[0]
    temporary = work / f"enhanced-{index}.mkv.part"
    with comfy._get("/view", params={k: item[k] for k in ("filename", "subfolder", "type")},
                    timeout=180, stream=True) as response:
        response.raise_for_status()
        with temporary.open("wb") as target:
            for block in response.iter_content(1024 * 1024):
                if cancelled():
                    raise RenderError("cancelled")
                target.write(block)
    return part, temporary


def restore(source, output, settings, job_id, width, fps, progress, cancelled,
            *, storage=None, chunk_size=None, overlap=8, endpoint=None):
    rate, frame_count = probe(source)
    mult = max(1, math.ceil(Fraction(fps) / rate))
    intermediate_rate = rate * mult
    duration = float(frame_count / rate)
    size = chunk_size if chunk_size is not None else (25 if width == 1080 else 13)
    layout = list(windows(frame_count, size, overlap))
    with source.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    plan = {"version": 1, "source_sha256": digest, "width": width, "fps": fps,
            "source_rate": str(rate), "chunk_size": size, "overlap": overlap,
            "color_correction": "wavelet", "windows": [asdict(w) for w in layout]}
    cache_id = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    work = output.parent
    state_path = work / "state.json"
    state = checkpoint_state(state_path, plan)
    args = [find_ffmpeg(settings), "-y", "-v", "error"]
    comfy = None
    trimmed = []
    expected = (size - 1) * mult + 1

    for i, window in enumerate(layout):
        chunk = recover_chunk(work, i, expected, state, state_path, storage, cache_id)
        if chunk is None:
            if comfy is None:
                progress(0.03, "Checking SeedVR2 and RIFE on the existing GPU")
                comfy = get_comfy(settings, cancelled, endpoint) if endpoint else get_comfy(settings, cancelled)
                if width == 2160:
                    devices = comfy._get("/system_stats").json().get("devices", [])
                    if not any(d.get("type") == "cuda" and d.get("vram_total", 0) >= 40 * 1024**3 for d in devices):
                        raise RenderError("4K requires an available GPU with at least 40 GiB of VRAM.")
                info = comfy.object_info()
                graph_for("probe.mp4", "probe", width, mult, rate, info)
            progress(0.1 + 0.75 * i / len(layout), f"Restoring video chunk {i + 1}/{len(layout)}")
            name = f"seed-{job_id}-{i}-{uuid.uuid4().hex[:8]}"
            part, temporary = render_chunk(comfy, info, work, name, i, width, rate, mult, size,
                                           window, source, args, settings, cancelled)
            if decoded_frames(temporary) != expected:
                raise RenderError(f"SeedVR2 chunk {i + 1} failed frame count or integrity validation.")
            chunk = work / f"enhanced-{i}.mkv"
            temporary.replace(chunk)
            if storage is not None:
                storage.save(cache_id, i, chunk)
            state["chunks"][str(i)] = expected
            write_state(state_path, state)
            part.unlink()
        else:
            progress(0.1 + 0.75 * i / len(layout), f"Reusing verified chunk {i + 1}/{len(layout)}")

        # Use overlapping frames as context, then keep each output frame exactly once.
        first = window.keep_from * mult
        count = window.keep_count * mult
        kept = work / f"kept-{i}.mkv"
        run(args + ["-i", str(chunk), "-an", "-vf",
                    f"tpad=stop_mode=clone:stop={mult-1},trim=start_frame={first}:end_frame={first+count},"
                    f"setpts=N/({intermediate_rate}*TB)", "-frames:v", str(count),
                    "-c:v", "ffv1", str(kept)], cancelled)
        trimmed.append(kept)
    listing = work / "seed-concat.txt"
    listing.write_text("".join(f"file '{chunk.name}'\n" for chunk in trimmed), encoding="utf-8")
    progress(0.92, "Encoding final MP4")
    run(args + ["-f", "concat", "-safe", "1", "-i", str(listing), "-i", str(source),
                "-map", "0:v:0", "-map", "1:a:0?", "-vf",
                f"setpts=N/({intermediate_rate}*TB),fps={fps},setsar=1",
                "-t", str(duration), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-preset", "fast", "-crf", "17", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", str(output)], cancelled)
    return duration
