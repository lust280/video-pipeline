"""Render consecutive reference frames on the existing Wan ComfyUI service."""
import os
from pathlib import Path
from urllib.parse import urlsplit

from .assemble import RenderError, join_cut_clips
from .comfy import ComfyClient, load_workflow, missing_models
from .preview import find_ffmpeg
from .renovation import reference_frames
from .soundtrack import add_soundtrack

WORKFLOW = Path(__file__).parent / "workflows/wan22-fkf.api.json"


def wan_endpoint():
    endpoint = os.environ.get(
        "WAN_COMFYUI_URL", "https://4x64rlqm554zsm-8188.proxy.runpod.net"
    ).rstrip("/")
    parsed = urlsplit(endpoint)
    if not (parsed.scheme == "https" and parsed.hostname
            and parsed.hostname.endswith(".proxy.runpod.net")
            and not (parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path)):
        raise RenderError("Configure a valid HTTPS RunPod ComfyUI endpoint.")
    return endpoint


def prepare_wan_job(prompt, frames, actions=(), music=True):
    title = prompt.strip()
    if not title or not 2 <= len(frames) <= 9:
        raise ValueError("Enter a prompt and attach 2–9 keyframes in order.")
    if actions and (len(actions) != len(frames) - 1 or any(len(action) > 500 for action in actions)):
        raise ValueError("Provide one direction of up to 500 characters per transition.")
    labels = tuple(f"Keyframe {i}" for i in range(1, len(frames) + 1))
    images = reference_frames(frames, labels)
    return {
        "title": title[:120],
        "prompt": title,
        "actions": list(actions),
        "music": music,
        "duration": (len(images) - 1) * 81 / 16,
    }, images


def render_wan(manifest, output, settings, job_id, progress, cancelled):
    comfy = ComfyClient(wan_endpoint())
    progress(0.03, "Connecting to Wan 2.2")
    if not comfy.ready():
        raise RenderError("RunPod ComfyUI is not responding from the render server.")
    workflow = load_workflow(WORKFLOW)
    info = comfy.object_info()
    missing = {n["class_type"] for n in workflow.values()} - info.keys()
    if missing:
        raise RenderError("RunPod ComfyUI is missing nodes: " + ", ".join(sorted(missing)))
    save = info["SaveVideo"].get("input", {})
    accepted = set(save.get("required", {})) | set(save.get("optional", {}))
    if "codec" not in accepted:
        codec = workflow["83"]["inputs"].pop("codec")
        if "format.codec" in accepted:
            workflow["83"]["inputs"]["format.codec"] = codec
    missing_weights = missing_models(workflow, info)
    if missing_weights:
        raise RenderError("RunPod ComfyUI is missing model files: " + "; ".join(missing_weights))
    folder = output.parent
    images = []
    for i in range(manifest["reference_count"]):
        if cancelled():
            raise RenderError("cancelled")
        name = f"wan-chat-{job_id}-{i}.jpg"
        images.append(comfy.upload_image(folder / f"reference-{i}.jpg", name))
    clips = []
    count = len(images) - 1
    for i, (start, end) in enumerate(zip(images, images[1:])):
        if cancelled():
            raise RenderError("cancelled")
        progress(.1 + .82 * i / count, f"Generating clip {i + 1} of {count}")
        workflow["80"]["inputs"]["image"] = start
        workflow["89"]["inputs"]["image"] = end
        actions = manifest.get("actions", [])
        workflow["90"]["inputs"]["text"] = (actions[i] + "\n" if actions else "") + manifest["prompt"]
        workflow["83"]["inputs"]["filename_prefix"] = f"video/wan-chat-{job_id}-{i}"
        pid = comfy.submit(workflow)
        # Let the current clip finish on the shared worker before cancelling
        # this job. ComfyUI's interrupt endpoint affects the whole queue.
        entry = comfy.wait(pid, settings.shot_timeout_s)
        if cancelled():
            raise RenderError("cancelled")
        path = comfy.download_video(entry, folder)
        clip = folder / f"wan_{i:02}.mp4"
        path.rename(clip)
        clips.append(clip)
    progress(.94, "Joining clips")
    ffmpeg = find_ffmpeg(settings)
    joined = folder / "joined.mp4" if manifest.get("music") else output
    join_cut_clips(ffmpeg, clips, joined, folder, cancelled)
    if manifest.get("music"):
        progress(.97, "Adding soundtrack")
        add_soundtrack(ffmpeg, joined, output, manifest["duration"], cancelled)
