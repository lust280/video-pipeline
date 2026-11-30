"""Lossless chunk processing on an existing, provisioned ComfyUI worker."""
from __future__ import annotations

from fractions import Fraction
import json
import math
from pathlib import Path
import shutil
import subprocess

from .assemble import RenderError, run
from .comfy import ComfyClient, load_workflow, missing_models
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


def get_comfy(settings):
    if settings.comfy_url_ok():
        return ComfyClient(settings.comfyui_url, settings.comfyui_token, settings.comfy_verify_tls)
    if settings.vast_key_ok():
        vast = VastClient(settings.vast_api_key, settings.vast_api_base)
        instance = find_reusable_instance(vast.list_instances())
        url = comfy_url_from_instance(instance, settings.comfy_scheme) if instance else None
        if url:
            return ComfyClient(url, settings.comfyui_token, settings.comfy_verify_tls)
    raise RenderError("SeedVR2 requires a running, provisioned ComfyUI worker.")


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
    return rate, duration


def restore(source, output, settings, job_id, width, fps, progress, cancelled):
    rate, duration = probe(source)
    mult = max(1, math.ceil(Fraction(fps) / rate))
    intermediate_rate = rate * mult
    work = output.parent
    ffmpeg = find_ffmpeg(settings)
    comfy = get_comfy(settings)
    progress(0.03, "Checking SeedVR2 and RIFE on the existing GPU")
    comfy.wait_ready(60, cancelled)
    stats = comfy._get("/system_stats").json()
    devices = [d for d in stats.get("devices", []) if d.get("type") == "cuda"]
    if width == 2160 and not any(d.get("vram_total", 0) >= 40 * 1024**3 for d in devices):
        raise RenderError("4K requires an available GPU with at least 40 GiB of VRAM.")
    info = comfy.object_info()
    # Preflight before writing or uploading any temporary video.
    graph_for("probe.mp4", "probe", width, mult, rate, info)
    args = [ffmpeg, "-y", "-v", "error"]
    lengths = []
    limit = 24 if width == 1080 else 12
    frame_count = math.ceil(duration * rate)
    for i, first in enumerate(range(0, frame_count, limit)):
        count = min(limit, frame_count - first)
        part = work / f"source-{i}.mkv"
        run(args + ["-ss", str(float(first / rate)), "-i", str(source),
                    "-vf", f"fps={rate}", "-frames:v", str(count), "-an",
                    "-c:v", "ffv1", str(part)], cancelled)
        name = f"seed-{job_id}-{i}"
        with part.open("rb") as stream:
            response = comfy.s.post(comfy.base + "/upload/image",
                                    files={"image": (f"seed-{job_id}.mkv", stream, "video/x-matroska")},
                                    data={"type": "input", "overwrite": "true"}, timeout=120)
            response.raise_for_status()
            file = response.json()
        part.unlink()
        graph = graph_for("/".join(filter(None, (file.get("subfolder"), file["name"]))),
                          name, width, mult, rate, info)
        progress(0.1 + 0.75 * first / frame_count, f"Restoring video chunk {i + 1}")
        entry = comfy.wait(comfy.submit(graph), settings.shot_timeout_s, cancelled)
        produced = entry.get("outputs", {}).get("132", {}).get("gifs", [])
        if len(produced) != 1 or not produced[0]["filename"].startswith(name):
            raise RenderError("ComfyUI did not return the expected lossless SeedVR2 output.")
        item = produced[0]
        chunk = work / f"enhanced-{i}.mkv"
        with comfy._get("/view", params={k: item[k] for k in ("filename", "subfolder", "type")},
                        timeout=180, stream=True) as response:
            response.raise_for_status()
            with chunk.open("wb") as target:
                for block in response.iter_content(1024 * 1024):
                    if cancelled():
                        raise RenderError("cancelled")
                    target.write(block)
        lengths.append((chunk, float(count / rate)))
    listing = work / "seed-concat.txt"
    listing.write_text("".join(f"file '{chunk.name}'\nduration {length:.9f}\n" for chunk, length in lengths))
    progress(0.92, "Encoding final MP4")
    run(args + ["-f", "concat", "-safe", "1", "-i", str(listing), "-i", str(source),
                "-map", "0:v:0", "-map", "1:a:0?", "-vf",
                f"fps={fps},tpad=stop_mode=clone:stop_duration={1 / float(intermediate_rate):.9f},setsar=1",
                "-t", str(duration), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-preset", "fast", "-crf", "17", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", str(output)], cancelled)
    return duration
