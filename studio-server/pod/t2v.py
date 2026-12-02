#!/usr/bin/env python3
"""
Text-to-video pipeline on the RunPod Wan 2.2 box.

  python /workspace/t2v/t2v.py --prompt "рыжая кошка гоняется за мышью на кухне" \\
      --seconds 5 --out /workspace/t2v/out/cat.mp4

  python /workspace/t2v/t2v.py --image /path/start.png --prompt "the cat keeps running" --seconds 5

  python /workspace/t2v/t2v.py --serve --port 19123

A user prompt in any language is expanded into an English still-image prompt
and a motion prompt (instant template by default, or an OpenAI-compatible
LLM API if LLM_API_KEY / LLM_API_URL are set). A first frame is generated with
FLUX.1-schnell fp8 (Apache 2.0, 4 steps, then scaled to 720x1280 with a light
unsharp pass). T2V_T2I_BACKEND=wan restores the older Wan 2.2 T2V 1-frame path.
The still is then animated with Wan 2.2 I2V A14B (81 frames / ~5 s per clip).
Longer videos chain clips: the last frame of one clip becomes the start of the
next. finish_video.sh applies the house colour grade and 32 fps interpolation.
"""
from __future__ import annotations

import argparse
import base64
import email
from email.policy import HTTP as HTTP_POLICY
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
import hashlib
import signal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Static ffmpeg/ffprobe live on the network volume (a fresh pod's container disk has none).
_T2V_BIN = Path(os.environ.get("T2V_ROOT", "/workspace/t2v")) / "bin"
if _T2V_BIN.is_dir():
    os.environ["PATH"] = str(_T2V_BIN) + os.pathsep + os.environ.get("PATH", "")


def missing_system_tools() -> list[str]:
    return [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]


try:  # optional multi-part consistency planner (multipart_plan.py next to t2v.py)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import multipart_plan as _mp
except Exception:  # pragma: no cover
    _mp = None

# ---------------------------------------------------------------------------
# Paths and defaults
# ---------------------------------------------------------------------------
COMFY = os.environ.get("COMFY_API", "http://127.0.0.1:8188").rstrip("/")
WORKSPACE = Path("/workspace")
T2V_ROOT = Path(os.environ.get("T2V_ROOT", "/workspace/t2v"))
OUT_DIR = T2V_ROOT / "out"
JOBS_DIR = T2V_ROOT / "jobs"
LLM_DIR = Path(
    os.environ.get("LLM_LOCAL_DIR", str(T2V_ROOT / "models" / "Qwen2.5-1.5B-Instruct"))
)
FINISH_SH = Path("/workspace/finish_video.sh")
COMFY_INPUT = WORKSPACE / "ComfyUI" / "input"

# Placeholder-able hook for the website to swap in a hosted LLM later.
# Leave the default as YOUR_LLM_API_KEY — never invent a real key.
LLM_API_KEY = os.environ.get("LLM_API_KEY", "YOUR_LLM_API_KEY")
LLM_API_URL = os.environ.get("LLM_API_URL", "").rstrip("/")  # e.g. https://api.openai.com/v1
LLM_API_MODEL = os.environ.get("LLM_API_MODEL", "gpt-4o-mini")

# Public base URL used in image_url / video_url. Port 19123 is already an
# exposed HTTP port on this pod (RunPod proxy).
DEFAULT_PORT = int(os.environ.get("T2V_PORT", "19123"))
PUBLIC_BASE = os.environ.get(
    "T2V_PUBLIC_BASE", "https://4x64rlqm554zsm-19123.proxy.runpod.net"
).rstrip("/")

STATE_MESSAGE = {
    "queued": "В очереди",
    "scene": "Придумываю сцену",
    "image": "Рисую первый кадр",
    "image_before": "Рисую «было»",
    "image_after": "Рисую «стало»",
    "video": "Оживляю видео",
    "video_transform": "Собираю переход",
    "finishing": "Финальная обработка",
    "done": "Готово",
    "error": "Ошибка",
    "canceled": "Остановлено",
    "cancelled": "Остановлено",
}


class JobCanceled(Exception):
    def __init__(self, job_id: str = ""):
        self.job_id = job_id
        super().__init__(job_id or "canceled")


_ctx = threading.local()
_cancelled: set[str] = set()
_cancelled_lock = threading.Lock()


def current_job_id() -> str | None:
    return getattr(_ctx, "job_id", None)


def set_current_job_id(job_id: str | None) -> None:
    _ctx.job_id = job_id


def is_canceled(job_id: str | None = None) -> bool:
    jid = job_id or current_job_id()
    if not jid:
        return False
    with _cancelled_lock:
        return jid in _cancelled


def request_cancel(job_id: str) -> None:
    if not job_id:
        return
    with _cancelled_lock:
        _cancelled.add(job_id)

WIDTH = 720
HEIGHT = 1280
FRAMES = 81
FPS = 16
STEPS = 4
# Prompt expansion: "template" is the default (instant). Hosted LLM is used
# only when LLM_API_KEY and LLM_API_URL are set. Optional T2V_PROMPT_BACKEND=local
# re-enables the slow on-box Qwen path (not used in production).
PROMPT_BACKEND = os.environ.get("T2V_PROMPT_BACKEND", "template").strip().lower()
DEFAULT_STYLE = os.environ.get("T2V_STYLE", "real").strip().lower()  # real | vivid
CFG = 1.0
SHIFT = 5.0
SECONDS_PER_CLIP = FRAMES / FPS  # 5.0625

T2V_HIGH = "wan2.2_t2v_high_noise_14B_fp8_scaled.safetensors"
T2V_LOW = "wan2.2_t2v_low_noise_14B_fp8_scaled.safetensors"
T2V_LORA_HIGH = "wan2.2_t2v_lightx2v_4steps_lora_v1.1_high_noise.safetensors"
T2V_LORA_LOW = "wan2.2_t2v_lightx2v_4steps_lora_v1.1_low_noise.safetensors"
I2V_HIGH = "wan2.2_i2v_high_noise_14B_fp8_scaled.safetensors"
I2V_LOW = "wan2.2_i2v_low_noise_14B_fp8_scaled.safetensors"
I2V_LORA_HIGH = "wan2.2_i2v_lightx2v_4steps_lora_v1_high_noise.safetensors"
I2V_LORA_LOW = "wan2.2_i2v_lightx2v_4steps_lora_v1_low_noise.safetensors"
CLIP_NAME = "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
VAE_NAME = "wan_2.1_vae.safetensors"

# Default first-frame model: FLUX.1-schnell fp8 (Apache 2.0). Official BFL VAE
# is gated; we use the public Kijai flux-vae-bf16. Set T2V_T2I_BACKEND=wan to
# fall back to Wan 2.2 T2V 1-frame.
T2I_BACKEND = os.environ.get("T2V_T2I_BACKEND", "flux").strip().lower()
FLUX_UNET = "flux1-schnell-fp8.safetensors"
FLUX_CLIP_L = "clip_l.safetensors"
FLUX_T5 = "t5xxl_fp8_e4m3fn.safetensors"
FLUX_VAE = "flux-vae-bf16.safetensors"
FLUX_STEPS = int(os.environ.get("T2V_FLUX_STEPS", "4"))
FLUX_CFG = 1.0
FLUX_I2I_STEPS = int(os.environ.get("T2V_FLUX_I2I_STEPS", "20"))
FLUX_I2I_DENOISE = float(os.environ.get("T2V_FLUX_I2I_DENOISE", "0.93"))
FLUX_I2I_CFG = float(os.environ.get("T2V_FLUX_I2I_CFG", "1.5"))

NEG_IMAGE = (
    "cartoon, anime, illustration, painting, drawing, CGI, 3d render, overexposed, "
    "blurry, out of focus, text, watermark, logo, subtitles, ugly, deformed, "
    "extra fingers, mutated hands, low quality, jpeg artifacts, grainy, flat lighting, "
    "gray washed out colors, plastic skin, distorted face"
)
NEG_MOTION = (
    "色调艳丽，过曝，静态，细节模糊不清，字幕，风格，作品，画作，画面，静止，整体发灰，"
    "最差质量，低质量，JPEG压缩残留，丑陋的，残缺的，多余的手指，画得不好的手部，"
    "画得不好的脸部，畸形的，毁容的，形态畸形的肢体，手指融合，静止不动的画面，"
    "杂乱的背景，三条腿，背景人很多，倒着走, still image, frozen, no motion, "
    "jitter, flicker, morphing, deformed, extra limbs, watermark, text, subtitles"
)

# Wan's default negative includes 静态/still/frozen so clips do not freeze. That fights
# a locked first-stage shot, so those tokens are stripped for the start-state clip only.
_STATIC_NEG_RE = re.compile(
    r"(静态|静止不动的画面|静止|still image|frozen|no motion)\s*,?\s*",
    re.I,
)


def _neg_motion_allow_static(text: str) -> str:
    return _STATIC_NEG_RE.sub("", text or "").strip(" ,")


def _i2v_negative_for_clip(plan: dict | None, index: int) -> str | None:
    if not plan:
        return None
    text = NEG_MOTION
    negs = plan.get("clip_negatives") or []
    start_state = bool(plan.get("stage_of_clip") and str(plan["stage_of_clip"][0]).startswith("0-"))
    if index == 0 and start_state:
        text = _neg_motion_allow_static(NEG_MOTION)
    extra = plan.get("wan_negative_extra") or ""
    clip_extra = negs[index] if index < len(negs) else ""
    return text + extra + (clip_extra or "")


STYLES = {
    "vivid": {
        "image_suffix": (
            "Photorealistic vertical 9:16 photograph, 720x1280, cinematic color, "
            "sharp detail, natural light, no text, no watermark."
        ),
        "motion_suffix": (
            "Photoreal continuous motion, realistic physics, consistent identity "
            "and lighting. Gentle natural camera, no jump cuts."
        ),
        "negative_image": NEG_IMAGE,
    },
    "real": {
        "image_suffix": (
            "candid smartphone photo, natural window light, slightly messy lived-in "
            "real interior, imperfect, realistic textures, no studio lighting, no CGI look, "
            "vertical 9:16 photograph, 720x1280, no text, no watermark"
        ),
        "motion_suffix": (
            "Natural realistic motion, candid feel, realistic physics, consistent identity, "
            "subtle handheld or locked-off phone camera, no jump cuts, no slow-motion cinematic look"
        ),
        "negative_image": (
            "CGI, 3d render, studio lighting, plastic skin, oversaturated, glossy, "
            "perfect skin, airbrushed, unreal, cartoon, anime, illustration, painting, "
            "watermark, text, subtitles, deformed, extra fingers, oversharpened"
        ),
    },
}

def normalize_style(style: str | None) -> str:
    s = (style or DEFAULT_STYLE or "real").strip().lower()
    if s in ("realistic", "natural", "photo"):
        s = "real"
    if s not in STYLES:
        s = "real" if DEFAULT_STYLE in STYLES else "vivid"
    return s

EXPAND_SYSTEM = """You are a prompt engineer for a photoreal text-to-video pipeline.
The image model is FLUX.1-schnell, used to generate a single photoreal still first frame.
The video model is Wan 2.2 I2V, which animates that still.

Return ONLY valid JSON with these keys:
- image_prompt: English, one paragraph. A photoreal still photograph, vertical 9:16 (720x1280). Describe subject, action pose at the START of the scene, setting, lighting, camera (phone or cinema still, eye-level or slightly low), materials, colors. No text/watermarks in the image. No illustration, cartoon, or CGI look. Keep it physically plausible.
- motion_prompt: English, one paragraph. What happens during the first ~5 seconds, starting from that still. Natural continuous motion, realistic physics, consistent identity. Mention camera behaviour (usually a locked or gently moving camera). Do not change the location abruptly.
- negative_image: short English negative for the still (unwanted styles and artifacts).
- continuations: array of English motion prompts, one per extra 5-second clip after the first, continuing the same scene and characters smoothly. Length MUST be exactly {n_extra}. If {n_extra} is 0, use [].

The user may write in any language; always output English prompts.
Do not wrap the JSON in markdown."""

# Lazy LLM handles
_llm_tok = None
_llm_model = None
_llm_lock = threading.Lock()


def log(msg: str) -> None:
    print(msg, flush=True)


def now() -> float:
    return time.time()


# ---------------------------------------------------------------------------
# ComfyUI HTTP
# ---------------------------------------------------------------------------
def _http_json(url: str, data=None, timeout: int = 120):
    body = None
    headers = {}
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def comfy_ok() -> bool:
    try:
        urllib.request.urlopen(COMFY + "/system_stats", timeout=5).read()
        return True
    except Exception:
        return False


def comfy_queue():
    try:
        return _http_json(COMFY + "/queue", timeout=10)
    except Exception:
        return {"queue_running": [], "queue_pending": []}


def free_comfy_memory() -> None:
    """Unload Comfy models so Flux T2I and Wan I2V do not fight for 24 GB.

    POST /free often returns an empty body; do not json-decode it.
    """
    try:
        body = json.dumps({"unload_models": True, "free_memory": True}).encode("utf-8")
        req = urllib.request.Request(
            COMFY + "/free",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
        time.sleep(1)
        log("  freed Comfy VRAM")
    except Exception as e:
        log(f"  free_comfy_memory: {e}")


def submit_workflow(graph: dict, prefix: str) -> str:
    payload = {"prompt": graph, "client_id": f"t2v-{uuid.uuid4()}"}
    resp = _http_json(COMFY + "/prompt", payload, timeout=60)
    pid = resp.get("prompt_id")
    if not pid:
        raise RuntimeError(f"ComfyUI did not return prompt_id: {resp}")
    log(f"  queued {prefix} as {pid}")
    return pid


def wait_workflow(pid: str, timeout: int = 900) -> dict:
    t0 = now()
    while now() - t0 < timeout:
        jid = current_job_id()
        if is_canceled(jid):
            raise JobCanceled(jid or "")
        heartbeat_job()
        try:
            hist = _http_json(COMFY + "/history/" + pid, timeout=30)
        except Exception:
            time.sleep(1)
            continue
        if pid in hist:
            item = hist[pid]
            st = item.get("status") or {}
            status = st.get("status_str") or st.get("completed")
            msgs = st.get("messages") or []
            kinds = [m[0] for m in msgs if m]
            if "execution_interrupted" in kinds:
                if is_canceled(jid):
                    raise JobCanceled(jid or "")
                raise RuntimeError(f"ComfyUI interrupted for {pid}")
            err = [m for m in msgs if m and m[0] == "execution_error"]
            if err:
                raise RuntimeError(f"ComfyUI execution_error for {pid}: {err[0][1:]}")
            if st.get("completed") or status in ("success", "error"):
                if status == "error":
                    raise RuntimeError(f"ComfyUI error for {pid}: {st}")
                return item
        time.sleep(1)
    raise TimeoutError(f"ComfyUI job {pid} timed out after {timeout}s")


def outputs_to_files(item: dict) -> list[Path]:
    files = []
    out = item.get("outputs") or {}
    for node, val in out.items():
        for key in ("images", "gifs", "videos"):
            for im in val.get(key) or []:
                fn = im.get("filename")
                if not fn:
                    continue
                sub = im.get("subfolder") or ""
                typ = im.get("type") or "output"
                # Also try the on-disk path first (same machine).
                disk = WORKSPACE / "ComfyUI" / typ / sub / fn
                if disk.is_file():
                    files.append(disk)
                    continue
                # Fallback: download via /view
                dest = OUT_DIR / f"dl_{fn}"
                dest.parent.mkdir(parents=True, exist_ok=True)
                q = f"filename={urllib.request.quote(fn)}&subfolder={urllib.request.quote(sub)}&type={typ}"
                with urllib.request.urlopen(COMFY + "/view?" + q, timeout=120) as r:
                    dest.write_bytes(r.read())
                files.append(dest)
    return files


def copy_to_input(src: Path, name: str) -> str:
    COMFY_INPUT.mkdir(parents=True, exist_ok=True)
    dest = COMFY_INPUT / name
    shutil.copy2(src, dest)
    return name


# ---------------------------------------------------------------------------
# Workflows
# ---------------------------------------------------------------------------
def _dual_sampler(high_unet, low_unet, high_lora, low_lora, shift, seed,
                  pos, neg, latent, start_high=0, end_high=2, steps=None):
    """Shared high/low-noise Lightning 4-step sampler graph fragment.

    Nodes are numbered from the ids already used by pos/neg/latent so the
    caller owns the rest of the graph. This helper returns a dict of nodes
    1-6 plus 14-16 (samplers + VAE decode). pos/neg/latent must already
    exist as nodes in the full graph.
    """
    steps = int(steps or STEPS)
    if end_high == 2 and steps != STEPS:
        end_high = max(1, steps // 2)
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": high_unet, "weight_dtype": "default"}},
        "2": {"class_type": "UNETLoader", "inputs": {"unet_name": low_unet, "weight_dtype": "default"}},
        "3": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["1", 0], "lora_name": high_lora, "strength_model": 1.0}},
        "4": {"class_type": "LoraLoaderModelOnly", "inputs": {"model": ["2", 0], "lora_name": low_lora, "strength_model": 1.0}},
        "5": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["3", 0], "shift": shift}},
        "6": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["4", 0], "shift": shift}},
        "14": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["5", 0],
                "add_noise": "enable",
                "noise_seed": int(seed),
                "steps": steps,
                "cfg": CFG,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": pos,
                "negative": neg,
                "latent_image": latent,
                "start_at_step": start_high,
                "end_at_step": end_high,
                "return_with_leftover_noise": "enable",
            },
        },
        "15": {
            "class_type": "KSamplerAdvanced",
            "inputs": {
                "model": ["6", 0],
                "add_noise": "disable",
                "noise_seed": int(seed),
                "steps": steps,
                "cfg": CFG,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": pos,
                "negative": neg,
                "latent_image": ["14", 0],
                "start_at_step": end_high,
                "end_at_step": 10000,
                "return_with_leftover_noise": "disable",
            },
        },
        "16": {"class_type": "VAEDecode", "inputs": {"samples": ["15", 0], "vae": ["10", 0]}},
    }


def wf_t2i(prompt: str, prefix: str, seed: int, w: int, h: int, negative: str, steps: int | None = None) -> dict:
    g = {
        "7": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP_NAME, "type": "wan", "device": "default"}},
        "8": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["7", 0], "text": prompt}},
        "9": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["7", 0], "text": negative or NEG_IMAGE}},
        "10": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_NAME}},
        "11": {
            "class_type": "EmptyHunyuanLatentVideo",
            "inputs": {"width": w, "height": h, "length": 1, "batch_size": 1},
        },
        "17": {"class_type": "SaveImage", "inputs": {"images": ["16", 0], "filename_prefix": prefix}},
    }
    g.update(
        _dual_sampler(
            T2V_HIGH, T2V_LOW, T2V_LORA_HIGH, T2V_LORA_LOW, SHIFT, seed,
            ["8", 0], ["9", 0], ["11", 0], steps=steps,
        )
    )
    return g


def _flux_latent_size(w: int, h: int) -> tuple[int, int]:
    """Flux wants multiples of 16. Default 9:16 stills generate at 768x1280, then scale to 720x1280."""
    w, h = int(w), int(h)
    if w == 720 and h == 1280:
        return 768, 1280
    return max(16, w // 16 * 16), max(16, h // 16 * 16)


def wf_flux_t2i(prompt: str, prefix: str, seed: int, w: int, h: int, negative: str, steps: int | None = None) -> dict:
    steps = int(steps or FLUX_STEPS)
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": FLUX_UNET, "weight_dtype": "fp8_e4m3fn"}},
        "2": {
            "class_type": "DualCLIPLoader",
            "inputs": {
                "clip_name1": FLUX_CLIP_L,
                "clip_name2": FLUX_T5,
                "type": "flux",
                "device": "default",
            },
        },
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": FLUX_VAE}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": prompt}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": negative or NEG_IMAGE}},
        "6": {"class_type": "EmptyLatentImage", "inputs": {"width": int(w), "height": int(h), "batch_size": 1}},
        "7": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "seed": int(seed),
                "steps": steps,
                "cfg": FLUX_CFG,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": ["4", 0],
                "negative": ["5", 0],
                "latent_image": ["6", 0],
                "denoise": 1.0,
            },
        },
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["7", 0], "vae": ["3", 0]}},
        "9": {"class_type": "SaveImage", "inputs": {"images": ["8", 0], "filename_prefix": prefix}},
    }


def fit_first_frame(src: Path, dest: Path, sharpen: bool = False, w: int = WIDTH, h: int = HEIGHT) -> None:
    """Scale a still to the I2V size and optionally apply a light unsharp pass."""
    vf = f"scale={int(w)}:{int(h)}:flags=lanczos"
    if sharpen:
        vf += ",unsharp=5:5:0.6:3:3:0.2"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp.png")
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-vf", vf, str(tmp)],
        check=True,
    )
    tmp.replace(dest)


def generate_first_frame(
    prompt: str,
    prefix: str,
    seed: int,
    w: int,
    h: int,
    negative: str,
    dest: Path,
    steps: int | None = None,
    free_before: bool = True,
    free_after: bool = True,
) -> str:
    """Write dest (WIDTH×HEIGHT png). Returns the backend actually used (flux or wan)."""
    backend = (os.environ.get("T2V_T2I_BACKEND") or T2I_BACKEND or "flux").strip().lower()
    if backend not in ("flux", "wan"):
        backend = "flux"
    if backend == "flux":
        try:
            if free_before:
                free_comfy_memory()
            fw, fh = _flux_latent_size(w, h)
            log(f"  T2I backend=flux  {fw}x{fh}  {FLUX_STEPS}-step schnell fp8")
            graph = wf_flux_t2i(prompt, prefix, seed, fw, fh, negative, steps=FLUX_STEPS)
            pid = submit_workflow(graph, prefix)
            item = wait_workflow(pid, timeout=600)
            files = outputs_to_files(item)
            imgs = [p for p in files if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}]
            if not imgs:
                raise RuntimeError(f"Flux T2I produced no image: {item.get('outputs')}")
            fit_first_frame(imgs[0], dest, sharpen=True, w=w, h=h)
            if free_after:
                free_comfy_memory()
            return "flux"
        except Exception as e:
            log(f"  Flux T2I failed ({e}); falling back to Wan 2.2 T2V 1-frame")
            backend = "wan"
    log(f"  T2I backend=wan  {w}x{h}  {steps or STEPS}-step Lightning")
    graph = wf_t2i(prompt, prefix, seed, w, h, negative, steps=steps)
    pid = submit_workflow(graph, prefix)
    item = wait_workflow(pid, timeout=600)
    files = outputs_to_files(item)
    imgs = [p for p in files if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}]
    if not imgs:
        raise RuntimeError(f"T2I produced no image: {item.get('outputs')}")
    fit_first_frame(imgs[0], dest, sharpen=False, w=w, h=h)
    return "wan"


def wf_flux_i2i(
    image_name: str,
    prompt: str,
    prefix: str,
    seed: int,
    w: int,
    h: int,
    negative: str,
    denoise: float | None = None,
    steps: int | None = None,
    cfg: float | None = None,
) -> dict:
    """FLUX.1-schnell img2img. Keep geometry with a moderate denoise; same seed as the before still."""
    steps = int(steps or FLUX_I2I_STEPS)
    denoise = float(denoise if denoise is not None else FLUX_I2I_DENOISE)
    denoise = max(0.3, min(0.95, denoise))
    cfg = float(FLUX_CFG if cfg is None else cfg)
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": FLUX_UNET, "weight_dtype": "fp8_e4m3fn"}},
        "2": {
            "class_type": "DualCLIPLoader",
            "inputs": {
                "clip_name1": FLUX_CLIP_L,
                "clip_name2": FLUX_T5,
                "type": "flux",
                "device": "default",
            },
        },
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": FLUX_VAE}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": prompt}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": negative or NEG_IMAGE}},
        "6": {"class_type": "LoadImage", "inputs": {"image": image_name}},
        "7": {"class_type": "VAEEncode", "inputs": {"pixels": ["6", 0], "vae": ["3", 0]}},
        "8": {
            "class_type": "KSampler",
            "inputs": {
                "model": ["1", 0],
                "seed": int(seed),
                "steps": steps,
                "cfg": cfg,
                "sampler_name": "euler",
                "scheduler": "simple",
                "positive": ["4", 0],
                "negative": ["5", 0],
                "latent_image": ["7", 0],
                "denoise": denoise,
            },
        },
        "9": {"class_type": "VAEDecode", "inputs": {"samples": ["8", 0], "vae": ["3", 0]}},
        "10": {"class_type": "SaveImage", "inputs": {"images": ["9", 0], "filename_prefix": prefix}},
    }


def generate_flux_i2i(
    src: Path,
    prompt: str,
    prefix: str,
    seed: int,
    w: int,
    h: int,
    negative: str,
    dest: Path,
    denoise: float | None = None,
    steps: int | None = None,
    cfg: float | None = None,
    free_before: bool = False,
    free_after: bool = False,
) -> None:
    if free_before:
        free_comfy_memory()
    fw, fh = _flux_latent_size(w, h)
    # Flux i2i at the native Flux size, then scale back to the I2V frame size.
    staged = src.with_name(src.stem + "_fluxsrc.png")
    fit_first_frame(src, staged, sharpen=False, w=fw, h=fh)
    image_name = copy_to_input(staged, f"{Path(prefix).name}_i2i_src.png")
    denoise = float(denoise if denoise is not None else FLUX_I2I_DENOISE)
    cfg = float(FLUX_I2I_CFG if cfg is None else cfg)
    log(f"  Flux i2i  {fw}x{fh}  steps={steps or FLUX_I2I_STEPS}  denoise={denoise:.2f}  cfg={cfg}")
    graph = wf_flux_i2i(image_name, prompt, prefix, seed, fw, fh, negative, denoise=denoise, steps=steps, cfg=cfg)
    pid = submit_workflow(graph, prefix)
    item = wait_workflow(pid, timeout=600)
    files = outputs_to_files(item)
    imgs = [p for p in files if p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}]
    if not imgs:
        raise RuntimeError(f"Flux i2i produced no image: {item.get('outputs')}")
    fit_first_frame(imgs[0], dest, sharpen=True, w=w, h=h)
    if free_after:
        free_comfy_memory()


TRANSFORM_ARROW = re.compile(r"\s*(?:→|->|=>|⇒|➔|—>|–>)\s*")
LOCK_CAMERA = (
    "locked tripod camera, eye level, same room, same viewpoint and lens, "
    "same architecture, same wall, window and door positions, "
    "only decoration and lighting change, no people faces, no text, no watermark"
)

# Flux.1 schnell is distilled for CFG 1, so the negative conditioning has little
# effect. BEFORE/AFTER quality comes from the positive wording. Negatives are
# still passed for the Wan fallback (and if CFG is raised later).
# Flux Kontext / edit models are not used: the Apache-2.0 weights on this pod
# are schnell fp8 only (Kontext is a gated BFL license).
TRANSFORM_BEFORE_SUFFIX = (
    "Photorealistic vertical 9:16 photograph, 720x1280, natural window light, "
    "sharp architectural detail, a vacant unused interior, plain bare surfaces, "
    "move-in empty, everyday architecture only, nothing placed in the room, "
    "no text, no watermark."
)
TRANSFORM_AFTER_SUFFIX = (
    "Photorealistic vertical 9:16 photograph, 720x1280, the same room and locked "
    "camera as the before still, a finished dramatic transformation, warm realistic "
    "lighting, realistic materials, no text, no watermark."
)
TRANSFORM_GEOM_LOCK = (
    "CRITICAL: keep the exact same single six-panel door centered in the frame, "
    "it is ONE door not a double door, same door frame, same side openings, "
    "same wainscoting, same floor boards, same furniture placement, same camera. "
)
TRANSFORM_BEFORE_NEGATIVE = (
    "christmas tree, christmas decorations, wreath, garland, ornaments, tinsel, "
    "fairy lights, string lights, presents, gift boxes, stockings, nutcracker, "
    "festive styling, holiday decor, decorated room, clutter, messy lived-in interior, "
    "sofa, coffee table, TV, crowded furniture, people, faces, text, watermark, "
    "cartoon, anime, illustration, painting, CGI, 3d render"
)
DECOR_TERM_RE = re.compile(
    r"(?:"
    r"новогодн\w*|рождествен\w*|ёлк\w*|елк\w*|ёлоч\w*|елоч\w*|"
    r"гирлянд\w*|венок\w*|венки|украшен\w*|декор\w*|игрушк\w*|подарк\w*|"
    r"мишур\w*|огоньк\w*|огнями|уютн\w*|"
    r"christmas\w*|\bxmas\b|festive\w*|decorat\w*|garland\w*|wreath\w*|"
    r"ornament\w*|tinsel|fairy\s+lights|string\s+lights|holiday\s+decor\w*|"
    r"stockings?|nutcracker|gift\s+boxes|presents?\b|cozy|cosy"
    r")",
    re.I,
)
HALLWAY_RE = re.compile(
    r"прихож|коридор|холл|hallway|entryway|entry\s*hall|\bhall\b|front\s+door|передн",
    re.I,
)
RENO_RE = re.compile(r"ремонт|перепланир|чернов|renovat|remodel|unfinished|bare[- ]bones", re.I)


def strip_decor_terms(text: str) -> str:
    cleaned = DECOR_TERM_RE.sub(" ", text or "")
    cleaned = TRANSFORM_ARROW.sub(" ", cleaned)
    cleaned = re.sub(r"[,:;./|]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -–,")
    return cleaned.strip()


def _room_kind(text: str) -> str:
    t = text or ""
    if HALLWAY_RE.search(t):
        return "hallway"
    if RENO_RE.search(t):
        return "renovation"
    if re.search(r"кухн|kitchen", t, re.I):
        return "kitchen"
    if re.search(r"ванн|bath|сануз", t, re.I):
        return "bath"
    if re.search(r"комнат|living|гостиная|спальн|bedroom|studio|квартир|room", t, re.I):
        return "room"
    return "interior"


def _empty_room_guide(kind: str) -> str:
    if kind == "hallway":
        return (
            "Empty residential entryway / hallway. Locked tripod, eye level, looking "
            "straight at a cream or white six-panel front door, optionally with narrow sidelights. "
            "Plain cream or beige walls, crisp white crown molding, baseboards and door casing, "
            "light natural oak hardwood floor. Blank walls, vacant floor, nothing standing in the room. "
            "At most a bare slim console or empty hooks with nothing on them. "
            "The house looks between occupants, ordinary and unused."
        )
    if kind == "renovation":
        return (
            "Unfinished renovation space in the same room. Bare walls, exposed or newly "
            "plastered surfaces, empty floor, no furniture, no staging, construction-empty "
            "before the fit-out."
        )
    if kind == "kitchen":
        return (
            "Empty kitchen in a bare unused state: cabinets and architecture only, "
            "clear counters, nothing on the surfaces, no staging."
        )
    if kind == "bath":
        return (
            "Empty bathroom, bare surfaces, nothing on the counters or floor."
        )
    return (
        "Completely empty and bare interior of this same room: bare walls, empty floor, "
        "unfurnished or only built-in architecture, vacant as if between occupants. "
        "This is the empty before state."
    )


def strengthen_before_prompt(before: str, after: str = "") -> str:
    """Force a bare/empty BEFORE. Never append the 'real' lived-in style suffix."""
    raw = (before or "").strip()
    cleaned = strip_decor_terms(raw)
    kind = _room_kind(f"{raw} {after}")
    if not cleaned:
        cleaned = strip_decor_terms(after) or "empty room"
    guide = _empty_room_guide(kind)
    return (
        f"{cleaned}. {guide} Empty, bare, vacant, unused. "
        f"{TRANSFORM_BEFORE_SUFFIX} {LOCK_CAMERA}."
    )


def expand_after_staging(after: str) -> str:
    """Make the after state concrete. Flux img2img otherwise barely changes an empty room."""
    after = (after or "").strip() or "the finished transformed room"
    if re.search(r"ёлк|елк|ёлоч|елоч|гирлянд|новогод|рождеств|christmas|xmas|garland|wreath|festive", after, re.I):
        return (
            f"{after}. A full decorated Christmas tree with warm lights, a star and ornaments "
            f"stands in this same hallway, a green wreath hangs on the front door, thick pine "
            f"garland wraps the door frame and maybe the console, glowing fairy lights, wrapped "
            f"gifts on the floor and table, warm cozy holiday entryway, clearly festive."
        )
    return after


def strengthen_after_prompt(after: str, before: str = "") -> str:
    after = expand_after_staging(after)
    return (
        f"{TRANSFORM_GEOM_LOCK}{after}. The same locked-camera room as the empty before still, "
        f"now fully transformed. The change must be obvious and dramatic: wreaths, garlands, "
        f"gifts, lights and other new objects described above are physically present and clearly "
        f"visible, not a subtle tweak of the empty room. "
        f"{TRANSFORM_AFTER_SUFFIX} {LOCK_CAMERA}."
    )


def strengthen_mid_prompt(before: str, after: str, pct: int) -> str:
    staged = expand_after_staging(after)
    return (
        f"{TRANSFORM_GEOM_LOCK}The same room and locked camera as the before still, a partial "
        f"transformation about {pct}% of the way from the empty bare state "
        f"({strip_decor_terms(before) or 'empty room'}) to ({staged}). Some of the new objects "
        f"are already in place, the change is incomplete but clearly underway. "
        f"{TRANSFORM_AFTER_SUFFIX} {LOCK_CAMERA}."
    )


def transform_before_negative(style: str | None = None) -> str:
    pack = STYLES[normalize_style(style)]
    return f"{TRANSFORM_BEFORE_NEGATIVE}, {pack['negative_image']}"


def transform_after_negative(style: str | None = None) -> str:
    pack = STYLES[normalize_style(style)]
    return pack["negative_image"]


def normalize_mode(mode: str | None) -> str:
    s = (mode or "video").strip().lower().replace("_", "-").replace(" ", "")
    if s in {"rebuild", "teardown", "teardown-rebuild", "разбор-сборка", "разбор→сборка", "razbor-sborka", "razbor"}:
        return "rebuild"
    if s in {
        "transform", "before-after", "beforeafter", "flf", "flf2v", "reno",
        "было-стало", "быловстало", "bylo-stalo", "bylostalo",
    }:
        return "transform"
    return "video"


def parse_transform_prompt(prompt: str, before: str | None = None, after: str | None = None) -> tuple[str, str]:
    """Split a single user prompt, or honor explicit before/after fields. Russian is fine."""
    before = (before or "").strip()
    after = (after or "").strip()
    text = (prompt or "").strip()
    if before and after:
        return before, after
    if before and not after:
        return before, (text or before)
    if after and not before:
        return (text if text and text != after else "empty, undecorated, bare version of this same room"), after
    parts = TRANSFORM_ARROW.split(text, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        return parts[0].strip(), parts[1].strip()
    if text:
        return f"empty, undecorated, bare version of this scene: {text}", text
    raise ValueError("transform mode needs a prompt such as «пустая прихожая → новогодняя», or before/after fields")


def transform_still_prompts(before: str, after: str, style: str, n_clips: int) -> list[str]:
    """One prompt per still: stage 0 = empty before (no real-style clutter suffix), last = full after, mids are partial (xmas1-style chain)."""
    n_clips = max(1, int(n_clips))
    prompts = [strengthen_before_prompt(before, after)]
    for i in range(1, n_clips):
        pct = int(round(100 * i / n_clips))
        prompts.append(strengthen_mid_prompt(before, after, pct))
    prompts.append(strengthen_after_prompt(after, before))
    return prompts


def transform_motion_prompt(before: str, after: str, style: str, start_label: str, end_label: str) -> str:
    pack = STYLES[normalize_style(style)]
    return (
        f"A continuous in-camera transformation of this exact room, starting as ({start_label}) and ending as ({end_label}). "
        f"The change happens gradually in place: decorations and lights appear, nothing jumps. "
        f"Locked tripod, no camera move, no cut, photoreal, realistic materials. "
        f"Walls, windows and doors stay in the same place. "
        f"{pack['motion_suffix']}"
    )


def i2i_denoise_for_stage(stage: int, n_clips: int) -> float:
    """Later stages may use a slightly higher denoise; all edits start from the BEFORE frame.
    Keep the range in ~0.60–0.75 so geometry holds but the change is dramatic."""
    n_clips = max(1, int(n_clips))
    hi = min(0.95, max(0.60, float(FLUX_I2I_DENOISE)))
    lo = 0.82 if n_clips > 1 else hi
    lo = min(lo, hi)
    # stage 1..n_clips; first mid stays at lo, final after at hi
    t = 1.0 if n_clips == 1 else (stage - 1) / max(1, n_clips - 1)
    return lo + (hi - lo) * t


def wf_flf2v(
    start_name: str,
    end_name: str,
    prompt: str,
    prefix: str,
    seed: int,
    w: int,
    h: int,
    length: int,
    steps: int | None = None,
) -> dict:
    """Wan 2.2 I2V A14B first-last-frame (WanFirstLastFrameToVideo) between two stills."""
    g = {
        "7": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP_NAME, "type": "wan", "device": "default"}},
        "8": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["7", 0], "text": prompt}},
        "9": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["7", 0], "text": NEG_MOTION}},
        "10": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_NAME}},
        "11": {"class_type": "LoadImage", "inputs": {"image": start_name}},
        "12": {"class_type": "LoadImage", "inputs": {"image": end_name}},
        "13": {
            "class_type": "WanFirstLastFrameToVideo",
            "inputs": {
                "positive": ["8", 0],
                "negative": ["9", 0],
                "vae": ["10", 0],
                "width": w,
                "height": h,
                "length": length,
                "batch_size": 1,
                "start_image": ["11", 0],
                "end_image": ["12", 0],
            },
        },
        "17": {"class_type": "CreateVideo", "inputs": {"images": ["16", 0], "fps": FPS}},
        "18": {
            "class_type": "SaveVideo",
            "inputs": {
                "video": ["17", 0],
                "filename_prefix": prefix,
                "format": "mp4",
                "codec": "h264",
            },
        },
    }
    g.update(
        _dual_sampler(
            I2V_HIGH, I2V_LOW, I2V_LORA_HIGH, I2V_LORA_LOW, SHIFT, seed,
            ["13", 0], ["13", 1], ["13", 2], steps=steps,
        )
    )
    return g


def wf_i2v(start_name: str, prompt: str, prefix: str, seed: int, w: int, h: int, length: int, steps: int | None = None, negative: str | None = None) -> dict:
    g = {
        "7": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP_NAME, "type": "wan", "device": "default"}},
        "8": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["7", 0], "text": prompt}},
        "9": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["7", 0], "text": negative or NEG_MOTION}},
        "10": {"class_type": "VAELoader", "inputs": {"vae_name": VAE_NAME}},
        "11": {"class_type": "LoadImage", "inputs": {"image": start_name}},
        "13": {
            "class_type": "WanImageToVideo",
            "inputs": {
                "positive": ["8", 0],
                "negative": ["9", 0],
                "vae": ["10", 0],
                "width": w,
                "height": h,
                "length": length,
                "batch_size": 1,
                "start_image": ["11", 0],
            },
        },
        "17": {"class_type": "CreateVideo", "inputs": {"images": ["16", 0], "fps": FPS}},
        "18": {
            "class_type": "SaveVideo",
            "inputs": {
                "video": ["17", 0],
                "filename_prefix": prefix,
                "format": "mp4",
                "codec": "h264",
            },
        },
    }
    g.update(
        _dual_sampler(
            I2V_HIGH, I2V_LOW, I2V_LORA_HIGH, I2V_LORA_LOW, SHIFT, seed,
            ["13", 0], ["13", 1], ["13", 2], steps=steps,
        )
    )
    return g


# ---------------------------------------------------------------------------
# Prompt expansion
# ---------------------------------------------------------------------------
def _parse_json_blob(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def _template_prompts(user_prompt: str, n_extra: int, style: str) -> dict:
    """Instant path: keep the user's wording (any language) and append a fixed English style suffix.
    umt5 already handles multilingual text; this avoids a minutes-long local LLM call."""
    style = normalize_style(style)
    pack = STYLES[style]
    text = (user_prompt or "").strip() or "a candid real-life scene"
    image = text + ". " + pack["image_suffix"]
    motion = text + ". " + pack["motion_suffix"]
    cont = [
        text + f". The action continues smoothly into the next five seconds, part {i+2}. " + pack["motion_suffix"]
        for i in range(n_extra)
    ]
    return {
        "image_prompt": image,
        "motion_prompt": motion,
        "negative_image": pack["negative_image"],
        "continuations": cont,
        "source": "template",
        "style": style,
    }


def _use_api_llm() -> bool:
    key = (LLM_API_KEY or "").strip()
    url = (LLM_API_URL or "").strip()
    if not url:
        return False
    if not key or key == "YOUR_LLM_API_KEY":
        return False
    return True


def _expand_via_api(system: str, user: str) -> str:
    url = LLM_API_URL + "/chat/completions"
    payload = {
        "model": LLM_API_MODEL,
        "temperature": 0.4,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + LLM_API_KEY,
        },
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def _load_local_llm():
    global _llm_tok, _llm_model
    with _llm_lock:
        if _llm_model is not None:
            return _llm_tok, _llm_model
        if not LLM_DIR.exists():
            raise FileNotFoundError(f"local LLM not found at {LLM_DIR}")
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        log(f"  loading local LLM from {LLM_DIR} on CPU")
        tok = AutoTokenizer.from_pretrained(str(LLM_DIR), trust_remote_code=True)
        # Keep the LLM on CPU so Wan can use the whole 24 GB GPU.
        # Avoid device_map= (needs the accelerate package).
        model = AutoModelForCausalLM.from_pretrained(
            str(LLM_DIR),
            torch_dtype=torch.float32,
            trust_remote_code=True,
            low_cpu_mem_usage=True,
        )
        model.to("cpu")
        model.eval()
        _llm_tok, _llm_model = tok, model
        return tok, model


def _expand_via_local(system: str, user: str) -> str:
    import torch

    tok, model = _load_local_llm()
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    text = tok.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    inputs = tok([text], return_tensors="pt")
    with torch.no_grad():
        out = model.generate(
            **inputs,
            max_new_tokens=700,
            temperature=0.4,
            top_p=0.9,
            do_sample=True,
            pad_token_id=tok.eos_token_id,
        )
    gen = out[0][inputs["input_ids"].shape[1] :]
    return tok.decode(gen, skip_special_tokens=True)


def expand_prompt(user_prompt: str, n_clips: int, style: str | None = None) -> dict:
    n_extra = max(0, n_clips - 1)
    style = normalize_style(style)
    system = EXPAND_SYSTEM.format(n_extra=n_extra)
    user = f"User request:\n{user_prompt.strip()}\n\nClips: {n_clips} (1 first + {n_extra} continuations). Style: {style}."
    # Default path is the instant template. A hosted LLM is used only when configured.
    # Local Qwen is opt-in (T2V_PROMPT_BACKEND=local) because CPU inference took ~6 minutes.
    if not _use_api_llm() and PROMPT_BACKEND != "local":
        return _template_prompts(user_prompt, n_extra, style)
    raw = None
    source = "template"
    try:
        if _use_api_llm():
            raw = _expand_via_api(system, user)
            source = "api"
        else:
            raw = _expand_via_local(system, user)
            source = "local"
        data = _parse_json_blob(raw)
        img = (data.get("image_prompt") or "").strip()
        mot = (data.get("motion_prompt") or "").strip()
        if not img or not mot:
            raise ValueError("missing image_prompt or motion_prompt")
        negs = (data.get("negative_image") or NEG_IMAGE).strip()
        cont = data.get("continuations") or []
        if not isinstance(cont, list):
            cont = []
        cont = [str(x).strip() for x in cont if str(x).strip()]
        while len(cont) < n_extra:
            cont.append(mot + " The action continues naturally.")
        cont = cont[:n_extra]
        data = {
            "image_prompt": img,
            "motion_prompt": mot,
            "negative_image": negs,
            "continuations": cont,
            "source": source,
            "style": style,
        }
        return data
    except Exception as e:
        log(f"  prompt expand failed ({source}: {e}); using template")
        if raw:
            log(f"  raw LLM output was: {raw[:500]!r}")
        return _template_prompts(user_prompt, n_extra, style)


# ---------------------------------------------------------------------------
# Video helpers
# ---------------------------------------------------------------------------
def extract_last_frame(video: Path, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Prefer the true last decoded frame.
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-sseof", "-0.3", "-i", str(video),
        "-frames:v", "1", "-update", "1", str(dest),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not dest.is_file():
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", str(video), "-vf", "select=eq(n\\,80)",
            "-frames:v", "1", str(dest),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 or not dest.is_file():
            raise RuntimeError(f"ffmpeg last-frame failed: {r.stderr}")
    return dest


def concat_mp4(clips: list[Path], dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if len(clips) == 1:
        shutil.copy2(clips[0], dest)
        return dest
    lst = dest.with_suffix(".txt")
    with lst.open("w") as f:
        for c in clips:
            f.write(f"file '{c}'\n")
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(lst),
        "-c", "copy", str(dest),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        # Re-encode fallback if codecs/timebase differ.
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(lst),
            "-c:v", "libx264", "-crf", "16", "-preset", "fast", "-an", str(dest),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg concat failed: {r.stderr}")
    return dest


def _probe_duration_s(path: Path) -> float:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            text=True, timeout=30,
        ).strip()
        return max(0.0, float(out))
    except Exception:
        return 0.0


def _read_ffmpeg_progress(path: Path) -> float:
    """Return out_time in seconds from an ffmpeg -progress file, or -1."""
    try:
        text = path.read_text(errors="replace")
    except Exception:
        return -1.0
    out_s = -1.0
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("out_time_ms="):
            try:
                return max(0.0, int(line.split("=", 1)[1]) / 1000.0)
            except ValueError:
                continue
        if line.startswith("out_time_us="):
            try:
                return max(0.0, int(line.split("=", 1)[1]) / 1_000_000.0)
            except ValueError:
                continue
        if line.startswith("out_time=") and out_s < 0:
            # HH:MM:SS.micro
            try:
                hms = line.split("=", 1)[1].strip()
                parts = hms.split(":")
                if len(parts) == 3:
                    out_s = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
            except ValueError:
                continue
    return out_s


def finish_video(src: Path, dest: Path, style: str = "vivid", on_progress=None) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    style = normalize_style(style)
    if not FINISH_SH.is_file():
        log("  finish_video.sh missing, copying raw video")
        shutil.copy2(src, dest)
        return dest
    duration = _probe_duration_s(src)
    progress_path = dest.parent / f".{dest.name}.ffprog"
    try:
        if progress_path.exists():
            progress_path.unlink()
    except Exception:
        pass
    env = os.environ.copy()
    env["T2V_PROGRESS"] = str(progress_path)
    proc = subprocess.Popen(
        ["bash", str(FINISH_SH), "--style", style, str(src), str(dest)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    last_emit = 0.0
    try:
        while True:
            rc = proc.poll()
            now_t = time.time()
            if is_canceled():
                try:
                    proc.terminate()
                    try:
                        proc.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                except Exception:
                    pass
                raise JobCanceled(current_job_id() or "")
            out_s = _read_ffmpeg_progress(progress_path)
            frac = 0.0
            if duration > 0 and out_s >= 0:
                frac = max(0.0, min(0.99, out_s / duration))
            if on_progress and (rc is not None or now_t - last_emit >= 2):
                try:
                    on_progress(frac, max(0.0, out_s), duration)
                except JobCanceled:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    raise
                last_emit = now_t
            if rc is not None:
                break
            heartbeat_job()
            time.sleep(1)
        stdout, stderr = proc.communicate(timeout=5)
    finally:
        try:
            if progress_path.exists():
                progress_path.unlink()
        except Exception:
            pass
    if proc.returncode != 0 or not dest.is_file():
        if is_canceled():
            raise JobCanceled(current_job_id() or "")
        raise RuntimeError(f"finish_video.sh failed: {stdout}\n{stderr}")
    log(f"  finished: {dest}")
    return dest


def make_contact_sheet(video: Path, dest: Path, n: int = 6) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Evenly spaced frames, tiled in one row.
    vf = (
        f"select='not(mod(n\\,max(1\\,trunc(N/{n}))))',scale=240:-1,tile={n}x1"
    )
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(video), "-frames:v", "1", "-vf", vf, str(dest),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not dest.is_file():
        # Simpler fallback
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error",
            "-i", str(video),
            "-vf", "fps=1,scale=240:-1,tile=6x1",
            "-frames:v", "1", str(dest),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            log(f"  contact sheet failed: {r.stderr}")
            return dest
    return dest



def ensure_poster(job_id: str, video: Path | None = None) -> Path:
    """A single JPEG poster frame for the frontend."""
    work = OUT_DIR / job_id
    work.mkdir(parents=True, exist_ok=True)
    dest = work / "poster.jpg"
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    src = video if video and Path(video).is_file() else (work / "final.mp4")
    first = work / "first_frame.png"
    if Path(src).is_file():
        r = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-ss", "1", "-i", str(src),
             "-frames:v", "1", "-q:v", "3", str(dest)],
            capture_output=True, text=True,
        )
        if r.returncode == 0 and dest.is_file():
            return dest
    if first.is_file():
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", str(first),
             "-q:v", "3", str(dest)],
            capture_output=True, text=True,
        )
    return dest


def save_data_url_image(data_url: str, dest: Path) -> Path:
    """Decode a browser data URL (data:image/jpeg;base64,...) to a file."""
    if not data_url or not str(data_url).startswith("data:"):
        raise ValueError("image must be a data URL or null")
    header, _, b64 = str(data_url).partition(",")
    if not b64:
        raise ValueError("empty data URL")
    mime = "image/jpeg"
    rest = header[5:] if header.startswith("data:") else header
    mime = (rest.split(";")[0] or "image/jpeg").strip().lower()
    ext = { "image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp" }.get(mime, ".jpg")
    dest = dest.with_suffix(ext)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(base64.b64decode(b64))
    return dest


def video_payload(job: dict) -> dict:
    jid = job.get("id")
    return {
        "id": jid,
        "prompt": job.get("prompt") or "",
        "seconds": int(job.get("seconds") or job.get("seconds_requested") or 5),
        "url": public_url(f"/media/{jid}/video.mp4"),
        "downloadUrl": public_url(f"/media/{jid}/download.mp4"),
        "poster": public_url(f"/media/{jid}/poster.jpg"),
        "imageUrl": public_url(f"/media/{jid}/image.png"),
    }


def status_payload(job: dict) -> dict:
    state = job.get("state") or job.get("status") or "queued"
    progress = job.get("progress") if job.get("progress") is not None else 0
    try:
        progress = float(progress)
    except (TypeError, ValueError):
        progress = 0.0
    if progress > 1.0:
        progress = progress / 100.0
    progress = max(0.0, min(1.0, progress))
    message = job.get("message") or STATE_MESSAGE.get(state, "")
    if state == "error" and job.get("error"):
        message = "Ошибка: " + str(job["error"])
    parts = int(job.get("parts") or job.get("n_clips") or 0)
    if parts <= 0:
        try:
            parts = clips_for_seconds(int(job.get("seconds") or job.get("seconds_requested") or 5))
        except Exception:
            parts = 1
    urls = job.get("partUrls")
    if urls is None:
        urls = job.get("part_urls") or []
    if not isinstance(urls, list):
        urls = []
    urls = [u for u in urls if isinstance(u, str) and u]
    part = int(job.get("part") or 0)
    part = max(0, min(part, len(urls) if urls else parts))
    updated = job.get("updated_at") if job.get("updated_at") is not None else job.get("updated")
    try:
        updated_at = int(float(updated)) if updated is not None else 0
    except (TypeError, ValueError):
        updated_at = 0
    payload = {
        "state": state,
        "message": message,
        "progress": round(progress, 3),
        "eta_s": int(max(0, job.get("eta_s") or 0)),
        "part": part,
        "parts": max(1, parts),
        "partUrls": urls,
        "updated_at": updated_at,
    }
    if job.get("reused"):
        payload["reused"] = True
    if job.get("client_request_id"):
        payload["client_request_id"] = job.get("client_request_id")
    mode = normalize_mode(job.get("mode"))
    if mode in ("transform", "rebuild"):
        payload["mode"] = mode
    stills = job.get("stillUrls")
    if isinstance(stills, list) and stills:
        payload["stillUrls"] = [u for u in stills if isinstance(u, str) and u]
    return payload


def clips_for_seconds(seconds: int) -> int:
    seconds = int(seconds)
    if seconds <= 5:
        return 1
    # 5/10/15/... — round to nearest 5 s clip count, min 1.
    return max(1, int(round(seconds / 5.0)))


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------
# Job store (used by the HTTP API and by run_pipeline status updates)
_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()


# Typical seconds per stage, used for eta_s before we have real measurements.
EST_EXPAND_S = 2
EST_T2I_S = 55  # Flux schnell 4-step; ~56-62 s on a cold model swap, often less after /free
EST_I2I_S = 45  # Flux schnell img2img for an after/mid still
EST_I2V_S = 220  # per clip, includes a possible model swap
EST_PART_FINISH_S = 25  # grade + 32 fps on one 5 s clip, for progressive preview
# Final minterpolate of the stitched concat. Measured 17m16s (1036s) for a
# 60 s / 12-clip job (with competing ffmpeg). Honest budget: 18 s per output second.
EST_FINISH_S_PER_OUTPUT = 18
EST_FINISH_S_MIN = 90


def estimate_final_finish_s(seconds: int | None = None, n_clips: int = 1) -> int:
    n_clips = max(1, int(n_clips))
    if n_clips <= 1:
        return 8
    dur = int(seconds) if seconds else int(round(n_clips * SECONDS_PER_CLIP))
    return int(max(EST_FINISH_S_MIN, dur * EST_FINISH_S_PER_OUTPUT))


def _finish_budget(n_clips: int, done_parts: int = 0, seconds: int | None = None) -> int:
    n_clips = max(1, int(n_clips))
    remaining_parts = max(0, n_clips - int(done_parts))
    rest = EST_PART_FINISH_S * remaining_parts
    if n_clips > 1:
        rest += estimate_final_finish_s(seconds, n_clips)
    return rest


def estimate_remaining(status: str, n_clips: int, clip_index: int = 0, mode: str = "video", still_index: int = 0, seconds: int | None = None) -> int:
    if status in ("done", "error", "canceled", "cancelled"):
        return 0
    rest = 0
    n_clips = max(1, int(n_clips))
    if seconds is None:
        seconds = int(round(n_clips * SECONDS_PER_CLIP))
    if normalize_mode(mode) == "transform":
        n_i2i = n_clips  # mid stills + final after, all from the before frame
        if status in ("queued", "scene"):
            rest += EST_T2I_S + EST_I2I_S * n_i2i + EST_I2V_S * n_clips + _finish_budget(n_clips, seconds=seconds)
        elif status == "image_before":
            rest += EST_T2I_S * 0.7 + EST_I2I_S * n_i2i + EST_I2V_S * n_clips + _finish_budget(n_clips, seconds=seconds)
        elif status in ("image_after", "image"):
            left = max(0, n_i2i - int(still_index))
            rest += EST_I2I_S * left + EST_I2V_S * n_clips + _finish_budget(n_clips, seconds=seconds)
        elif status in ("video", "video_transform"):
            rest += EST_I2V_S * max(0, n_clips - clip_index) + _finish_budget(n_clips, clip_index, seconds=seconds)
        elif status == "finishing":
            rest += estimate_final_finish_s(seconds, n_clips)
        return int(rest)
    if status in ("queued",):
        rest += EST_EXPAND_S + EST_T2I_S + EST_I2V_S * n_clips + _finish_budget(n_clips, seconds=seconds)
    elif status == "scene":
        rest += EST_T2I_S + EST_I2V_S * n_clips + _finish_budget(n_clips, seconds=seconds)
    elif status == "image":
        rest += EST_T2I_S * 0.7 + EST_I2V_S * n_clips + _finish_budget(n_clips, seconds=seconds)
    elif status == "video":
        rest += EST_I2V_S * max(0, n_clips - clip_index) + _finish_budget(n_clips, clip_index, seconds=seconds)
    elif status == "finishing":
        rest += estimate_final_finish_s(seconds, n_clips)
    return int(rest)


def public_url(path: str) -> str:
    if not path.startswith("/"):
        path = "/" + path
    return (PUBLIC_BASE or "") + path


def set_job_status(job_id: str, status: str, progress: int, eta_s: int, **extra) -> dict:
    """Persist a frontend-facing status record for this job."""
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    path = JOBS_DIR / f"{job_id}.json"
    work = OUT_DIR / job_id / "job.json"
    data = {}
    if path.is_file():
        try:
            data = json.loads(path.read_text())
        except Exception:
            data = {}
    data["id"] = job_id
    if status in ("canceled", "cancelled"):
        status = "canceled"
    data["status"] = status
    data["state"] = status
    data["message"] = STATE_MESSAGE.get(status, "")
    if status == "error" and extra.get("error"):
        data["message"] = "Ошибка: " + str(extra["error"])
    if status == "canceled":
        data["message"] = extra.get("message") or "Остановлено"
        extra = {k: v for k, v in extra.items() if k != "error"}
    data["progress"] = int(max(0, min(100, progress)))
    data["eta_s"] = int(max(0, eta_s))
    data["updated"] = time.time()
    data["updated_at"] = int(data["updated"])
    for k, v in extra.items():
        if v is not None:
            data[k] = v
    first = OUT_DIR / job_id / "first_frame.png"
    final = Path(data.get("paths", {}).get("final") or (OUT_DIR / job_id / "final.mp4"))
    if first.is_file():
        data["imageUrl"] = public_url(f"/media/{job_id}/image.png")
    if final.is_file() and status == "done":
        payload = video_payload(data)
        data.update({k: payload[k] for k in ("url", "downloadUrl", "poster", "imageUrl")})
    _atomic_write_json(path, data)
    work.parent.mkdir(parents=True, exist_ok=True)
    # Merge into the richer job.json if present, otherwise write a copy.
    rich = dict(data)
    if work.is_file():
        try:
            previous = json.loads(work.read_text())
            if isinstance(previous, dict):
                rich = previous
                rich.update(data)
        except Exception:
            rich = data
    _atomic_write_json(work, rich)
    with _jobs_lock:
        _jobs[job_id] = rich
    return rich


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

def _raise_if_canceled(job_id: str | None = None) -> None:
    jid = job_id or current_job_id()
    if is_canceled(jid):
        raise JobCanceled(jid or "")


def _finishing_heartbeat(job_id: str, n_clips: int, part_urls: list, seconds: int, started: float, budget: int, mode: str | None = None, paths=None):
    def on_progress(frac, out_s, duration):
        _raise_if_canceled(job_id)
        elapsed = time.time() - started
        if frac > 0.02:
            eta = int(max(0, elapsed / frac - elapsed))
        else:
            eta = int(max(0, budget - elapsed))
        prog = int(88 + max(0.0, min(0.99, frac)) * 11)
        if n_clips <= 1:
            msg = "Финальная обработка"
        elif eta < 30:
            msg = "Собираю полный ролик… осталось меньше минуты"
        else:
            mins = max(1, int(round(eta / 60)))
            msg = f"Собираю полный ролик… осталось около {mins} мин"
        extra = dict(
            image_url=public_url(f"/image/{job_id}"),
            part=len(part_urls), parts=n_clips, partUrls=list(part_urls),
            message=msg, paths=paths,
        )
        if mode:
            extra["mode"] = mode
        set_job_status(job_id, "finishing", prog, eta, **extra)
    return on_progress


def run_transform_pipeline(
    prompt: str,
    seconds: int = 5,
    out: str | Path | None = None,
    image: str | Path | None = None,
    seed: int | None = None,
    width: int = WIDTH,
    height: int = HEIGHT,
    job_id: str | None = None,
    style: str | None = None,
    steps: int | None = None,
    before: str | None = None,
    after: str | None = None,
) -> dict:
    """Before → after transformation: Flux stills (after/mids via img2img from before), then Wan FLF2V."""
    if not comfy_ok():
        raise RuntimeError(f"ComfyUI is not reachable at {COMFY}")
    job_id = job_id or time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    seed = int(seed if seed is not None else (uuid.uuid4().int & 0x7FFFFFFF))
    n_clips = clips_for_seconds(seconds)
    style = normalize_style(style)
    steps = int(steps or STEPS)
    work = OUT_DIR / job_id
    work.mkdir(parents=True, exist_ok=True)
    before_txt, after_txt = parse_transform_prompt(prompt, before, after)
    still_prompts = transform_still_prompts(before_txt, after_txt, style, n_clips)
    before_negative = transform_before_negative(style)
    after_negative = transform_after_negative(style)
    times: dict[str, float] = {}
    result = {
        "id": job_id,
        "mode": "transform",
        "prompt": prompt,
        "before": before_txt,
        "after": after_txt,
        "seconds_requested": seconds,
        "n_clips": n_clips,
        "seed": seed,
        "width": width,
        "height": height,
        "style": style,
        "steps": steps,
        "status": "queued",
        "progress": 0,
        "eta_s": estimate_remaining("queued", n_clips, mode="transform"),
        "timings_s": times,
        "paths": {},
    }
    (work / "job.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    result["part"] = 0
    result["parts"] = n_clips
    result["partUrls"] = []
    (work / "transform.json").write_text(json.dumps({
        "before": before_txt, "after": after_txt, "still_prompts": still_prompts,
        "before_negative": before_negative, "after_negative": after_negative,
        "denoise_schedule": [i2i_denoise_for_stage(i, n_clips) for i in range(1, n_clips + 1)],
    }, ensure_ascii=False, indent=2))
    set_job_status(
        job_id, "queued", 0, result["eta_s"],
        prompt=prompt, seconds=seconds, seed=seed, n_clips=n_clips,
        style=style, steps=steps, mode="transform",
        before=before_txt, after=after_txt,
        paths=result["paths"], part=0, parts=n_clips, partUrls=[],
    )
    set_current_job_id(job_id)
    t_all = now()
    try:
        _raise_if_canceled(job_id)
        # 1. BEFORE still
        set_job_status(
            job_id, "image_before", 8, estimate_remaining("image_before", n_clips, mode="transform"),
            mode="transform", prompt=prompt, seconds=seconds, before=before_txt, after=after_txt,
        )
        first = work / "first_frame.png"
        before_path = work / "before.png"
        t0 = now()
        if image:
            src = Path(image)
            if not src.is_file():
                raise FileNotFoundError(f"--image not found: {src}")
            fit_first_frame(src, before_path, sharpen=False, w=width, h=height)
            shutil.copy2(before_path, first)
            times["t2i_before"] = 0.0
            log(f"[{job_id}] transform: using uploaded before still {before_path}")
        else:
            log(f"[{job_id}] transform: drawing BEFORE still")
            used = generate_first_frame(
                still_prompts[0], f"t2v/{job_id}_before", seed,
                width, height, before_negative, before_path, steps=steps,
                free_before=True, free_after=False,
            )
            shutil.copy2(before_path, first)
            times["t2i_before"] = round(now() - t0, 2)
            result["t2i_backend"] = used
            log(f"  before ({used}) -> {before_path}  ({times['t2i_before']}s)")
        result["paths"]["first_frame"] = str(first)
        result["paths"]["before"] = str(before_path)
        set_job_status(
            job_id, "image_before", 18, estimate_remaining("image_after", n_clips, mode="transform", still_index=0),
            mode="transform", image_url=public_url(f"/image/{job_id}"), paths=result["paths"],
            before=before_txt, after=after_txt,
        )

        # 2. AFTER + mid stills, all img2img from the BEFORE frame (geometry lock, same seed)
        stills = [before_path]
        i2i_times = []
        set_job_status(
            job_id, "image_after", 22, estimate_remaining("image_after", n_clips, mode="transform", still_index=0),
            mode="transform", image_url=public_url(f"/image/{job_id}"), paths=result["paths"],
        )
        # Keep Flux loaded across stills; free once at the end.
        flux_failed = False
        for stage in range(1, len(still_prompts)):
            dest = work / ("after.png" if stage == n_clips else f"mid-{stage}.png")
            denoise = i2i_denoise_for_stage(stage, n_clips)
            log(f"[{job_id}] transform: still {stage}/{n_clips} denoise={denoise:.2f} -> {dest.name}")
            t0 = now()
            try:
                generate_flux_i2i(
                    before_path, still_prompts[stage], f"t2v/{job_id}_still{stage}",
                    seed, width, height, after_negative, dest,
                    denoise=denoise, free_before=flux_failed, free_after=False,
                )
                flux_failed = False
            except Exception as e:
                log(f"  Flux i2i failed ({e}); falling back to Flux T2I for this still")
                flux_failed = True
                generate_first_frame(
                    still_prompts[stage], f"t2v/{job_id}_still{stage}_t2i", seed,
                    width, height, after_negative, dest, steps=steps,
                    free_before=True, free_after=False,
                )
            dt = round(now() - t0, 2)
            i2i_times.append(dt)
            stills.append(dest)
            key = "after" if stage == n_clips else f"mid-{stage}"
            result["paths"][key] = str(dest)
            log(f"  still {stage} -> {dest}  ({dt}s)")
            set_job_status(
                job_id, "image_after", 22 + int(16 * stage / max(1, n_clips)),
                estimate_remaining("image_after", n_clips, mode="transform", still_index=stage),
                mode="transform", image_url=public_url(f"/image/{job_id}"), paths=result["paths"],
            )
        times["t2i_after"] = i2i_times
        times["t2i_after_total"] = round(sum(i2i_times), 2)
        free_comfy_memory()

        # 3. FLF2V clips between consecutive stills (xmas1 first/last chain)
        clips: list[Path] = []
        part_urls: list[str] = []
        i2v_times = []
        part_finish_times = []
        dest_final = Path(out) if out else (work / "final.mp4")
        dest_final.parent.mkdir(parents=True, exist_ok=True)
        start_name = copy_to_input(stills[0], f"{job_id}_start.png")
        for i in range(n_clips):
            _raise_if_canceled(job_id)
            end_still = stills[i + 1]
            end_name = copy_to_input(end_still, f"{job_id}_end{i+1}.png")
            start_label = before_txt if i == 0 else f"partially transformed ({int(round(100 * i / n_clips))}%)"
            end_label = after_txt if i + 1 == n_clips else f"partially transformed ({int(round(100 * (i + 1) / n_clips))}%)"
            motion = transform_motion_prompt(before_txt, after_txt, style, start_label, end_label)
            log(f"[{job_id}] FLF2V clip {i+1}/{n_clips}")
            start_msg = (
                f"Часть {len(part_urls)} из {n_clips} готова, делаю следующую…"
                if part_urls else "Собираю переход"
            )
            set_job_status(
                job_id, "video", 40 + int(45 * i / max(1, n_clips)),
                estimate_remaining("video", n_clips, i, mode="transform"),
                mode="transform", image_url=public_url(f"/image/{job_id}"),
                clip=i + 1, part=len(part_urls), parts=n_clips, partUrls=list(part_urls),
                message=start_msg, paths=result["paths"],
            )
            t0 = now()
            clip_seed = seed + i * 17
            prefix = f"t2v/{job_id}_flf{i+1}"
            graph = wf_flf2v(start_name, end_name, motion, prefix, clip_seed, width, height, FRAMES, steps=steps)
            pid = submit_workflow(graph, prefix)
            item = wait_workflow(pid, timeout=900)
            files = outputs_to_files(item)
            vids = [p for p in files if p.suffix.lower() in {".mp4", ".webm", ".mkv"}]
            if not vids:
                raise RuntimeError(f"FLF2V produced no video: {item.get('outputs')}")
            clip_path = work / f"clip{i+1}_raw.mp4"
            shutil.copy2(vids[0], clip_path)
            dt = round(now() - t0, 2)
            i2v_times.append(dt)
            clips.append(clip_path)
            log(f"  flf clip {i+1} -> {clip_path}  ({dt}s)")
            # Next clip starts from the RAW last frame for visual continuity, ends on the next designed still.
            if i + 1 < n_clips:
                last = work / f"clip{i+1}_last.png"
                extract_last_frame(clip_path, last)
                start_name = copy_to_input(last, f"{job_id}_c{i+1}_last.png")
                result["paths"][f"clip{i+1}_last"] = str(last)
            part_path = work / f"part-{i+1}.mp4"
            t1 = now()
            try:
                finish_video(clip_path, part_path, style=style)
                pdt = round(now() - t1, 2)
                part_finish_times.append(pdt)
                result["paths"][f"part-{i+1}"] = str(part_path)
                part_urls.append(public_url(f"/media/{job_id}/part-{i+1}.mp4"))
                log(f"  part {i+1} ready -> {part_path}  ({pdt}s)")
            except Exception as e:
                part_finish_times.append(round(now() - t1, 2))
                log(f"  part {i+1} grade failed (preview skipped): {e}")
            result["part"] = len(part_urls)
            result["parts"] = n_clips
            result["partUrls"] = list(part_urls)
            if i + 1 < n_clips:
                part_msg = f"Часть {i+1} из {n_clips} готова, делаю следующую…"
            elif n_clips > 1:
                part_msg = f"Часть {i+1} из {n_clips} готова, собираю ролик…"
            else:
                part_msg = "Финальная обработка"
            set_job_status(
                job_id, "video", min(40 + int(47 * (i + 1) / max(1, n_clips)), 87),
                estimate_remaining("video", n_clips, i + 1, mode="transform"),
                mode="transform", image_url=public_url(f"/image/{job_id}"), clip=i + 1,
                part=len(part_urls), parts=n_clips, partUrls=list(part_urls),
                message=part_msg, paths=result["paths"],
            )

        times["i2v_clips"] = i2v_times
        times["i2v_total"] = round(sum(i2v_times), 2)
        times["part_finish"] = part_finish_times

        # 4. Final stitch + usual grade / 32 fps
        set_job_status(
            job_id, "finishing", 88, estimate_remaining("finishing", n_clips, mode="transform", seconds=seconds),
            mode="transform", image_url=public_url(f"/image/{job_id}"),
            part=len(part_urls), parts=n_clips, partUrls=list(part_urls),
            message=("Собираю полный ролик…" if n_clips > 1 else "Финальная обработка"),
            paths=result["paths"],
        )
        _raise_if_canceled(job_id)
        t0 = now()
        if n_clips == 1 and (work / "part-1.mp4").is_file():
            raw = work / "raw_concat.mp4"
            shutil.copy2(clips[0], raw)
            shutil.copy2(work / "part-1.mp4", dest_final)
            times["concat"] = 0.0
            times["finish"] = round(now() - t0, 2)
        else:
            raw = work / "raw_concat.mp4"
            concat_mp4(clips, raw)
            times["concat"] = round(now() - t0, 2)
            t0 = now()
            budget = estimate_final_finish_s(seconds, n_clips)
            finish_video(
                raw, dest_final, style=style,
                on_progress=_finishing_heartbeat(
                    job_id, n_clips, part_urls, seconds, t0, budget,
                    mode="transform", paths=result["paths"],
                ),
            )
            times["finish"] = round(now() - t0, 2)

        sheet = work / "contact_sheet.jpg"
        try:
            make_contact_sheet(dest_final, sheet)
            if sheet.is_file():
                result["paths"]["contact_sheet"] = str(sheet)
        except Exception as e:
            log(f"  contact sheet skipped: {e}")
        try:
            poster = ensure_poster(job_id, dest_final)
            if poster.is_file():
                result["paths"]["poster"] = str(poster)
        except Exception as e:
            log(f"  poster skipped: {e}")

        times["total"] = round(now() - t_all, 2)
        result["status"] = "done"
        result["progress"] = 100
        result["eta_s"] = 0
        result["paths"]["raw"] = str(raw)
        result["paths"]["final"] = str(dest_final)
        result["paths"]["clips"] = [str(c) for c in clips]
        result["paths"]["stills"] = [str(s) for s in stills]
        result["timings_s"] = times
        result["cost_usd_estimate"] = round(times["total"] / 3600.0 * 0.89, 4)
        result["image_url"] = public_url(f"/image/{job_id}")
        result["video_url"] = public_url(f"/video/{job_id}")
        (work / "job.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        set_job_status(
            job_id, "done", 100, 0,
            mode="transform",
            image_url=result["image_url"], video_url=result["video_url"],
            paths=result["paths"], timings_s=times,
            cost_usd_estimate=result["cost_usd_estimate"],
            prompt=prompt, seconds=seconds, before=before_txt, after=after_txt,
            part=len(result.get("partUrls") or []), parts=n_clips,
            partUrls=list(result.get("partUrls") or []),
        )
        log(f"[{job_id}] TRANSFORM DONE in {times['total']}s  cost~${result['cost_usd_estimate']}  -> {dest_final}")
        return result
    except JobCanceled:
        times["total"] = round(now() - t_all, 2)
        result["status"] = "canceled"
        result["state"] = "canceled"
        result["message"] = "Остановлено"
        result["eta_s"] = 0
        result["timings_s"] = times
        _finalize_canceled(job_id, result=result)
        log(f"[{job_id}] TRANSFORM canceled")
        return result
    except Exception as e:
        if is_canceled(job_id):
            result["status"] = "canceled"
            _finalize_canceled(job_id, result=result)
            log(f"[{job_id}] TRANSFORM canceled")
            return result
        times["total"] = round(now() - t_all, 2)
        result["status"] = "error"
        result["error"] = str(e)
        result["traceback"] = traceback.format_exc()
        result["timings_s"] = times
        (work / "job.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        set_job_status(job_id, "error", result.get("progress") or 0, 0, error=str(e), paths=result.get("paths"), mode="transform")
        log(f"[{job_id}] TRANSFORM ERROR: {e}")
        raise
    finally:
        set_current_job_id(None)


def run_pipeline(
    prompt: str,
    seconds: int = 5,
    out: str | Path | None = None,
    image: str | Path | None = None,
    seed: int | None = None,
    width: int = WIDTH,
    height: int = HEIGHT,
    job_id: str | None = None,
    style: str | None = None,
    steps: int | None = None,
    mode: str | None = None,
    before: str | None = None,
    after: str | None = None,
) -> dict:
    if not comfy_ok():
        raise RuntimeError(f"ComfyUI is not reachable at {COMFY}")
    if normalize_mode(mode) == "transform":
        return run_transform_pipeline(
            prompt=prompt, seconds=seconds, out=out, image=image, seed=seed,
            width=width, height=height, job_id=job_id, style=style, steps=steps,
            before=before, after=after,
        )
    job_id = job_id or time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    seed = int(seed if seed is not None else (uuid.uuid4().int & 0x7FFFFFFF))
    n_clips = clips_for_seconds(seconds)
    style = normalize_style(style)
    steps = int(steps or STEPS)
    work = OUT_DIR / job_id
    work.mkdir(parents=True, exist_ok=True)
    times: dict[str, float] = {}
    result = {
        "id": job_id,
        "prompt": prompt,
        "seconds_requested": seconds,
        "n_clips": n_clips,
        "seed": seed,
        "width": width,
        "height": height,
        "style": style,
        "steps": steps,
        "status": "queued",
        "progress": 0,
        "eta_s": estimate_remaining("queued", n_clips),
        "timings_s": times,
        "paths": {},
    }
    (work / "job.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    result["part"] = 0
    result["parts"] = n_clips
    result["partUrls"] = []
    set_job_status(
        job_id, "queued", 0, result["eta_s"],
        prompt=prompt, seconds=seconds, seed=seed, n_clips=n_clips,
        style=style, steps=steps, paths=result["paths"],
        part=0, parts=n_clips, partUrls=[],
    )
    set_current_job_id(job_id)
    t_all = now()
    try:
        _raise_if_canceled(job_id)
        # 1. Prompt expansion
        set_job_status(job_id, "scene", 5, estimate_remaining("scene", n_clips))
        t0 = now()
        log(f"[{job_id}] expanding prompt ({n_clips} clip(s))")
        expanded = expand_prompt(prompt or "", n_clips, style=style)
        times["prompt_expand"] = round(now() - t0, 2)
        result["expanded"] = expanded
        (work / "expanded.json").write_text(json.dumps(expanded, ensure_ascii=False, indent=2))
        log(f"  source={expanded.get('source')}  ({times['prompt_expand']}s)")
        log(f"  image:  {expanded['image_prompt'][:240]}")
        log(f"  motion: {expanded['motion_prompt'][:240]}")

        # 1b. Staged multi-part plan (stage per clip, house lock, exterior first frame, drone finale)
        plan = None
        if _mp is not None and n_clips >= 2 and not image:
            try:
                plan = _mp.build_plan(prompt or "", n_clips, style)
            except Exception as e:
                log(f"  multipart plan skipped: {e}")
        if plan:
            expanded["image_prompt"] = plan["image_prompt"]
            expanded["negative_image"] = plan["negative_image"]
            expanded["motion_prompt"] = plan["clip_prompts"][0]
            expanded["continuations"] = plan["clip_prompts"][1:]
            expanded["source"] = "multipart-" + plan.get("source", "heuristic")
            result["plan"] = {k: plan[k] for k in ("stages", "alloc", "n_final", "stage_of_clip", "lock") if k in plan}
            (work / "plan.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2))
            (work / "expanded.json").write_text(json.dumps(expanded, ensure_ascii=False, indent=2))
            log(f"  multipart plan: stages={plan['stages']} alloc={plan['alloc']} final_clips={plan['n_final']}")
        i2v_negative = None  # chosen per clip in the I2V loop

        # 2. First frame
        if image:
            src = Path(image)
            if not src.is_file():
                raise FileNotFoundError(f"--image not found: {src}")
            first = work / "first_frame.png"
            if src.suffix.lower() in {".jpg", ".jpeg", ".webp"}:
                subprocess.run(
                    ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), str(first)],
                    check=True,
                )
            else:
                shutil.copy2(src, first)
            times["t2i"] = 0.0
            result["paths"]["first_frame"] = str(first)
            log(f"[{job_id}] using uploaded first frame {first}")
            set_job_status(
                job_id, "image", 25, estimate_remaining("video", n_clips, 0),
                image_url=public_url(f"/image/{job_id}"), paths=result["paths"],
            )
        else:
            log(f"[{job_id}] generating first frame")
            set_job_status(job_id, "image", 15, estimate_remaining("image", n_clips))
            t0 = now()
            prefix = f"t2v/{job_id}_frame"
            first = work / "first_frame.png"
            used = generate_first_frame(
                expanded["image_prompt"],
                prefix,
                seed,
                width,
                height,
                expanded.get("negative_image") or STYLES[style]["negative_image"],
                first,
                steps=steps,
            )
            times["t2i"] = round(now() - t0, 2)
            result["paths"]["first_frame"] = str(first)
            result["t2i_backend"] = used
            log(f"  first frame ({used}) -> {first}  ({times['t2i']}s)")
            set_job_status(
                job_id, "image", 25, estimate_remaining("video", n_clips, 0),
                image_url=public_url(f"/image/{job_id}"), paths=result["paths"],
            )

        start_name = copy_to_input(first, f"{job_id}_start.png")

        # 3. I2V clips — grade each 5 s part as soon as it is ready
        clips: list[Path] = []
        part_urls: list[str] = []
        motions = [expanded["motion_prompt"]] + list(expanded.get("continuations") or [])
        while len(motions) < n_clips:
            motions.append(expanded["motion_prompt"])
        i2v_times = []
        part_finish_times = []
        dest = Path(out) if out else (work / "final.mp4")
        dest.parent.mkdir(parents=True, exist_ok=True)
        for i in range(n_clips):
            _raise_if_canceled(job_id)
            log(f"[{job_id}] I2V clip {i+1}/{n_clips}")
            prog = 25 + int(60 * i / max(1, n_clips))
            # Keep the "part ready" message while the next clip is rendering;
            # otherwise set_job_status would reset it to the generic video label.
            start_msg = (
                f"Часть {len(part_urls)} из {n_clips} готова, делаю следующую…"
                if part_urls else None
            )
            set_job_status(
                job_id, "video", prog, estimate_remaining("video", n_clips, i),
                image_url=public_url(f"/image/{job_id}"), clip=i + 1,
                part=len(part_urls), parts=n_clips, partUrls=list(part_urls),
                message=start_msg, paths=result["paths"],
            )
            t0 = now()
            clip_seed = seed + i * 17
            prefix = f"t2v/{job_id}_clip{i+1}"
            graph = wf_i2v(start_name, motions[i], prefix, clip_seed, width, height, FRAMES, steps=steps,
                           negative=_i2v_negative_for_clip(plan, i))
            pid = submit_workflow(graph, prefix)
            item = wait_workflow(pid, timeout=900)
            files = outputs_to_files(item)
            vids = [p for p in files if p.suffix.lower() in {".mp4", ".webm", ".mkv"}]
            if not vids:
                raise RuntimeError(f"I2V produced no video: {item.get('outputs')}")
            clip_path = work / f"clip{i+1}_raw.mp4"
            shutil.copy2(vids[0], clip_path)
            dt = round(now() - t0, 2)
            i2v_times.append(dt)
            clips.append(clip_path)
            log(f"  clip {i+1} -> {clip_path}  ({dt}s)")
            # Next clip must continue from the RAW last frame, not the graded part.
            if i + 1 < n_clips:
                last = work / f"clip{i+1}_last.png"
                extract_last_frame(clip_path, last)
                if plan and _mp is not None:
                    # Colour anchor = end of clip 1 (house already established); stops saturation/contrast compounding.
                    if i == 0:
                        shutil.copy2(last, work / "anchor.png")
                    elif (work / "anchor.png").is_file() and _mp.anchor_chain_frame(last, work / "anchor.png"):
                        log(f"  chain frame {i+1}: saturation/contrast pulled back toward anchor")
                start_name = copy_to_input(last, f"{job_id}_c{i+1}_last.png")
                result["paths"][f"clip{i+1}_last"] = str(last)
            # Progressive delivery: grade this clip and publish it immediately.
            part_path = work / f"part-{i+1}.mp4"
            t1 = now()
            try:
                finish_video(clip_path, part_path, style=style)
                pdt = round(now() - t1, 2)
                part_finish_times.append(pdt)
                result["paths"][f"part-{i+1}"] = str(part_path)
                part_urls.append(public_url(f"/media/{job_id}/part-{i+1}.mp4"))
                log(f"  part {i+1} ready -> {part_path}  ({pdt}s)")
            except Exception as e:
                part_finish_times.append(round(now() - t1, 2))
                log(f"  part {i+1} grade failed (preview skipped): {e}")
            result["part"] = len(part_urls)
            result["parts"] = n_clips
            result["partUrls"] = list(part_urls)
            if i + 1 < n_clips:
                part_msg = f"Часть {i+1} из {n_clips} готова, делаю следующую…"
            elif n_clips > 1:
                part_msg = f"Часть {i+1} из {n_clips} готова, собираю ролик…"
            else:
                part_msg = "Финальная обработка"
            prog = 25 + int(63 * (i + 1) / max(1, n_clips))
            set_job_status(
                job_id, "video", min(prog, 87), estimate_remaining("video", n_clips, i + 1),
                image_url=public_url(f"/image/{job_id}"), clip=i + 1,
                part=len(part_urls), parts=n_clips, partUrls=list(part_urls),
                message=part_msg, paths=result["paths"],
            )

        times["i2v_clips"] = i2v_times
        times["i2v_total"] = round(sum(i2v_times), 2)
        times["part_finish"] = part_finish_times

        # 4. Final stitch. A single clip reuses the already-graded part.
        set_job_status(
            job_id, "finishing", 88, estimate_remaining("finishing", n_clips, seconds=seconds),
            image_url=public_url(f"/image/{job_id}"),
            part=len(part_urls), parts=n_clips, partUrls=list(part_urls),
            message=("Собираю полный ролик…" if n_clips > 1 else "Финальная обработка"),
            paths=result["paths"],
        )
        _raise_if_canceled(job_id)
        t0 = now()
        if n_clips == 1 and (work / "part-1.mp4").is_file():
            raw = work / "raw_concat.mp4"
            shutil.copy2(clips[0], raw)
            shutil.copy2(work / "part-1.mp4", dest)
            times["concat"] = 0.0
            times["finish"] = round(now() - t0, 2)
        else:
            raw = work / "raw_concat.mp4"
            concat_mp4(clips, raw)
            times["concat"] = round(now() - t0, 2)
            t0 = now()
            budget = estimate_final_finish_s(seconds, n_clips)
            finish_video(
                raw, dest, style=style,
                on_progress=_finishing_heartbeat(
                    job_id, n_clips, part_urls, seconds, t0, budget,
                    paths=result["paths"],
                ),
            )
            if plan and plan.get("soft_end") and _mp is not None and _mp.soft_ending(dest):
                log("  soft ending (fade-out) applied")
            times["finish"] = round(now() - t0, 2)

        sheet = work / "contact_sheet.jpg"
        try:
            make_contact_sheet(dest, sheet)
            if sheet.is_file():
                result["paths"]["contact_sheet"] = str(sheet)
        except Exception as e:
            log(f"  contact sheet skipped: {e}")
        try:
            poster = ensure_poster(job_id, dest)
            if poster.is_file():
                result["paths"]["poster"] = str(poster)
        except Exception as e:
            log(f"  poster skipped: {e}")

        times["total"] = round(now() - t_all, 2)
        result["status"] = "done"
        result["progress"] = 100
        result["eta_s"] = 0
        result["paths"]["raw"] = str(raw)
        result["paths"]["final"] = str(dest)
        result["paths"]["clips"] = [str(c) for c in clips]
        result["timings_s"] = times
        result["cost_usd_estimate"] = round(times["total"] / 3600.0 * 0.89, 4)
        result["image_url"] = public_url(f"/image/{job_id}")
        result["video_url"] = public_url(f"/video/{job_id}")
        (work / "job.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        set_job_status(
            job_id, "done", 100, 0,
            image_url=result["image_url"], video_url=result["video_url"],
            paths=result["paths"], timings_s=times,
            cost_usd_estimate=result["cost_usd_estimate"],
            prompt=prompt, seconds=seconds,
            part=len(result.get("partUrls") or []), parts=n_clips,
            partUrls=list(result.get("partUrls") or []),
        )
        log(f"[{job_id}] DONE in {times['total']}s  cost~${result['cost_usd_estimate']}  -> {dest}")
        return result
    except JobCanceled:
        times["total"] = round(now() - t_all, 2)
        result["status"] = "canceled"
        result["state"] = "canceled"
        result["message"] = "Остановлено"
        result["eta_s"] = 0
        result["timings_s"] = times
        _finalize_canceled(job_id, result=result)
        log(f"[{job_id}] canceled")
        return result
    except Exception as e:
        if is_canceled(job_id):
            result["status"] = "canceled"
            _finalize_canceled(job_id, result=result)
            log(f"[{job_id}] canceled")
            return result
        times["total"] = round(now() - t_all, 2)
        result["status"] = "error"
        result["error"] = str(e)
        result["traceback"] = traceback.format_exc()
        result["timings_s"] = times
        (work / "job.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        set_job_status(job_id, "error", result.get("progress") or 0, 0, error=str(e), paths=result.get("paths"))
        log(f"[{job_id}] ERROR: {e}")
        raise
    finally:
        set_current_job_id(None)


# ---------------------------------------------------------------------------
# Tiny HTTP API (stdlib) matching the website api.js contract
# ---------------------------------------------------------------------------
def _atomic_write_json(path: Path, obj: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2))
    tmp.replace(path)


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _save_job(job: dict) -> None:
    if not job or not job.get("id"):
        return
    jid = job["id"]
    _atomic_write_json(JOBS_DIR / f"{jid}.json", job)
    work = OUT_DIR / jid
    # Keep the richer work copy in sync when that folder already exists, or
    # when this is the first persist of a new job (so a restart can find it).
    try:
        work.mkdir(parents=True, exist_ok=True)
        existing = _read_json(work / "job.json") or {}
        merged = dict(existing)
        merged.update(job)
        _atomic_write_json(work / "job.json", merged)
    except Exception as e:
        log(f"  warn: could not mirror job {jid} to out/: {e}")


def _load_job(job_id: str) -> dict | None:
    with _jobs_lock:
        if job_id in _jobs:
            return _jobs[job_id]
    for path in (JOBS_DIR / f"{job_id}.json", OUT_DIR / job_id / "job.json"):
        data = _read_json(path) if path.is_file() else None
        if data:
            data.setdefault("id", job_id)
            with _jobs_lock:
                _jobs[job_id] = data
            return data
    return None


RESTART_ERROR = "Сервер перезапускался, попробуй ещё раз"
_TERMINAL_JOB_STATES = {"done", "error", "canceled", "cancelled"}


def heartbeat_job(interval: float = 20.0) -> None:
    """Bump updated_at while a job is waiting on Comfy or ffmpeg, so the app
    does not treat a 3–4 minute I2V clip as a stall and the idle watchdog
    does not see a stale job.json."""
    jid = current_job_id()
    if not jid:
        return
    nowt = time.time()
    last = getattr(_ctx, "hb_at", 0.0)
    if nowt - last < interval:
        return
    _ctx.hb_at = nowt
    job = _load_job(jid)
    if not job:
        return
    state = str(job.get("state") or job.get("status") or "").lower()
    if state in _TERMINAL_JOB_STATES:
        return
    job["updated"] = nowt
    job["updated_at"] = int(nowt)
    _save_job(job)




def _iter_stored_jobs() -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    seen = set()
    if JOBS_DIR.is_dir():
        for path in JOBS_DIR.glob("*.json"):
            if path.name.endswith(".tmp") or path.stem.startswith("upload-"):
                continue
            found.append((path.stem, path))
            seen.add(path.stem)
    if OUT_DIR.is_dir():
        for path in OUT_DIR.glob("*/job.json"):
            jid = path.parent.name
            if jid in seen:
                continue
            found.append((jid, path))
    return found


def reload_jobs_on_start() -> None:
    """Load persisted jobs. Mid-run work cannot resume after a process restart
    (Comfy workflows are lost), so those are marked error. Finished videos stay."""
    recovered = 0
    closed = 0
    for jid, path in _iter_stored_jobs():
        data = _read_json(path)
        if not data:
            log(f"  skip unreadable job file: {path}")
            continue
        data.setdefault("id", jid)
        state = str(data.get("state") or data.get("status") or "").strip().lower()
        work = OUT_DIR / jid
        final = Path((data.get("paths") or {}).get("final") or (work / "final.mp4"))
        if final.is_file() and state != "error":
            if state != "done":
                log(f"  job {jid}: final video present, marking done (was {state or 'unknown'})")
                set_job_status(
                    jid, "done", 100, 0,
                    prompt=data.get("prompt"), seconds=data.get("seconds"),
                    mode=data.get("mode"), paths={**(data.get("paths") or {}), "final": str(final)},
                )
            else:
                with _jobs_lock:
                    _jobs[jid] = data
            recovered += 1
            continue
        if state in _TERMINAL_JOB_STATES:
            with _jobs_lock:
                _jobs[jid] = data
            recovered += 1
            continue
        log(f"  job {jid}: interrupted in state {state or 'unknown'}, marking error")
        set_job_status(
            jid, "error", int(data.get("progress") or 0) if str(data.get("progress") or "").replace(".", "", 1).isdigit() else 0,
            0,
            error=RESTART_ERROR,
            prompt=data.get("prompt"), seconds=data.get("seconds"),
            mode=data.get("mode"), paths=data.get("paths"),
        )
        closed += 1
    log(f"job store: kept {recovered} finished/errored, closed {closed} interrupted after restart")


def _public_status(job: dict) -> dict:
    return status_payload(job)


def _list_finished_videos() -> list[dict]:
    seen = set()
    videos = []
    paths = []
    if JOBS_DIR.is_dir():
        paths += list(JOBS_DIR.glob("*.json"))
    if OUT_DIR.is_dir():
        paths += list(OUT_DIR.glob("*/job.json"))
    for pth in paths:
        try:
            data = json.loads(pth.read_text())
        except Exception:
            continue
        jid = data.get("id") or (pth.parent.name if pth.name == "job.json" else pth.stem)
        if not jid or jid in seen:
            continue
        seen.add(jid)
        data.setdefault("id", jid)
        state = data.get("state") or data.get("status")
        final = Path((data.get("paths") or {}).get("final") or (OUT_DIR / jid / "final.mp4"))
        if state == "done" and final.is_file():
            try:
                ensure_poster(jid, final)
            except Exception:
                pass
            videos.append(video_payload(data))
    videos.sort(key=lambda v: v.get("id") or "", reverse=True)
    return videos


def _delete_job(job_id: str) -> bool:
    job = _load_job(job_id)
    work = OUT_DIR / job_id
    deleted = False
    if work.is_dir():
        shutil.rmtree(work, ignore_errors=True)
        deleted = True
    jp = JOBS_DIR / f"{job_id}.json"
    if jp.is_file():
        jp.unlink()
        deleted = True
    with _jobs_lock:
        _jobs.pop(job_id, None)
    # Clean our uploaded inputs only (names are prefixed with the job id).
    if COMFY_INPUT.is_dir():
        for f in COMFY_INPUT.glob(f"{job_id}*"):
            try:
                f.unlink()
            except Exception:
                pass
    return deleted or job is not None


def _image_fingerprint(image_path: str | None) -> str:
    if not image_path:
        return "none"
    path = Path(image_path)
    if not path.is_file():
        return "none"
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _request_fingerprint(
    prompt: str,
    seconds: int,
    mode: str | None,
    image_path: str | None,
    before: str | None = None,
    after: str | None = None,
    client_request_id: str | None = None,
) -> str:
    cid = (client_request_id or "").strip()
    if cid:
        return "cid:" + cid
    payload = {
        "prompt": (prompt or "").strip(),
        "seconds": int(seconds or 5),
        "mode": normalize_mode(mode),
        "image": _image_fingerprint(image_path),
        "before": (before or "").strip(),
        "after": (after or "").strip(),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return "fp:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _find_active_duplicate(fp: str):
    if not fp:
        return None
    with _jobs_lock:
        jobs = list(_jobs.values())
    for job in jobs:
        state = str(job.get("state") or job.get("status") or "").strip().lower()
        if state in _TERMINAL_JOB_STATES or not state:
            continue
        if job.get("request_fp") == fp:
            return job
        cid = str(job.get("client_request_id") or "").strip()
        if fp.startswith("cid:") and cid and ("cid:" + cid) == fp:
            return job
    return None


def _queue_item_meta(item) -> tuple[str, str | None]:
    blob = json.dumps(item)
    prompt_id = None
    if isinstance(item, list):
        for value in item:
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value):
                prompt_id = value
                break
    return blob, prompt_id


def comfy_interrupt_job(job_id: str) -> None:
    """Drop this job's Comfy prompts only. Never interrupt a different job."""
    if not job_id:
        return
    q = comfy_queue()
    delete_ids: list[str] = []
    interrupt = False
    for item in q.get("queue_pending") or []:
        blob, pid = _queue_item_meta(item)
        if job_id in blob and pid:
            delete_ids.append(pid)
    for item in q.get("queue_running") or []:
        blob, pid = _queue_item_meta(item)
        if job_id in blob:
            interrupt = True
            if pid:
                delete_ids.append(pid)
    if delete_ids:
        try:
            _http_json(COMFY + "/queue", {"delete": list(dict.fromkeys(delete_ids))}, timeout=10)
        except Exception as e:
            log(f"  comfy queue delete: {e}")
    if interrupt:
        try:
            req = urllib.request.Request(
                COMFY + "/interrupt",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
            log(f"  interrupted Comfy for {job_id}")
        except Exception as e:
            log(f"  comfy interrupt: {e}")


def stop_job_processes(job_id: str) -> None:
    """SIGTERM ffmpeg/finish_video for this job id only. Never pkill -f, never the API."""
    if not job_id or "/" in job_id or ".." in job_id or " " in job_id:
        return
    try:
        out = subprocess.check_output(["ps", "-eo", "pid=,cmd="], text=True)
    except Exception as e:
        log(f"  ps: {e}")
        return
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pid_s, cmd = line.split(None, 1)
            pid = int(pid_s)
        except ValueError:
            continue
        if job_id not in cmd:
            continue
        if "t2v.py" in cmd or "start_api.sh" in cmd:
            continue
        if not any(tok in cmd for tok in ("ffmpeg", "finish_video.sh", "minterpolate")):
            continue
        if pid in (os.getpid(), os.getppid()):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            log(f"  stopped pid {pid} for {job_id}")
        except ProcessLookupError:
            pass
        except Exception as e:
            log(f"  kill {pid}: {e}")


def _finalize_canceled(job_id: str, result: dict | None = None, **extra) -> dict:
    data = dict(result or {})
    urls = extra.get("partUrls")
    if urls is None:
        urls = data.get("partUrls") or data.get("part_urls") or []
    if not isinstance(urls, list):
        urls = []
    urls = [u for u in urls if isinstance(u, str) and u]
    part = extra.get("part")
    if part is None:
        part = data.get("part") or len(urls)
    parts = extra.get("parts")
    if parts is None:
        parts = data.get("parts") or data.get("n_clips")
    progress = extra.get("progress")
    if progress is None:
        progress = data.get("progress") or 0
    try:
        progress = int(progress)
        if progress <= 1:
            # may already be 0-100 from set_job_status
            pass
    except (TypeError, ValueError):
        progress = 0
    return set_job_status(
        job_id, "canceled", progress, 0,
        message="Остановлено",
        paths=extra.get("paths") or data.get("paths"),
        part=part, parts=parts, partUrls=urls,
        prompt=extra.get("prompt") or data.get("prompt"),
        seconds=extra.get("seconds") or data.get("seconds") or data.get("seconds_requested"),
        mode=extra.get("mode") or data.get("mode"),
    )


def cancel_job(job_id: str) -> tuple[int, dict]:
    job = _load_job(job_id)
    if not job:
        return 404, {
            "state": "error",
            "error": "неизвестная задача",
            "message": "Ошибка: неизвестная задача",
            "progress": 0,
            "eta_s": 0,
            "part": 0,
            "parts": 0,
            "partUrls": [],
        }
    state = str(job.get("state") or job.get("status") or "").strip().lower()
    if state in ("canceled", "cancelled"):
        return 200, status_payload(job)
    if state == "done":
        return 409, {
            "error": "already done",
            "state": "done",
            "message": job.get("message") or "Готово",
        }
    request_cancel(job_id)
    comfy_interrupt_job(job_id)
    stop_job_processes(job_id)
    rich = _finalize_canceled(job_id, result=job)
    log(f"[{job_id}] canceled by request")
    return 200, status_payload(rich)


def _parse_multipart(content_type: str, raw: bytes):
    header = f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8")
    msg = email.message_from_bytes(header + raw, policy=HTTP_POLICY)
    fields, files = {}, {}
    parts = msg.iter_parts() if msg.is_multipart() else []
    for part in parts:
        cd = part.get("Content-Disposition", "")
        name = part.get_param("name", header="Content-Disposition")
        filename = part.get_param("filename", header="Content-Disposition")
        payload = part.get_payload(decode=True)
        if not name:
            continue
        if filename:
            files[str(name)] = (str(filename), payload or b"", part.get_content_type())
        else:
            if isinstance(payload, bytes):
                fields[str(name)] = payload.decode("utf-8", "replace")
            else:
                fields[str(name)] = payload or ""
    return fields, files


# «Разбор → Сборка» runner, set by the fal backend (studio-server/rebuild.py). The GPU pod has none.
REBUILD_RUNNER = None


def _run_job_bg(job: dict) -> None:
    try:
        if is_canceled(job["id"]):
            _finalize_canceled(job["id"], result=job)
            return
        if normalize_mode(job.get("mode")) == "rebuild":
            if REBUILD_RUNNER is None:
                raise RuntimeError("«Разбор → Сборка» работает только через fal")
            res = REBUILD_RUNNER(job)
            with _jobs_lock:
                _jobs[job["id"]] = res
            _save_job(res)
            return
        set_job_status(job["id"], "queued", 0, estimate_remaining("queued", clips_for_seconds(int(job.get("seconds") or 5)), seconds=int(job.get("seconds") or 5)), prompt=job.get("prompt"), seconds=job.get("seconds"), mode=job.get("mode"), request_fp=job.get("request_fp"), client_request_id=job.get("client_request_id"))
        res = run_pipeline(
            prompt=job.get("prompt") or "",
            seconds=int(job.get("seconds") or 5),
            out=job.get("out") or str(OUT_DIR / job["id"] / "final.mp4"),
            image=job.get("image"),
            seed=job.get("seed"),
            job_id=job["id"],
            style=job.get("style"),
            steps=job.get("steps"),
            mode=job.get("mode"),
            before=job.get("before"),
            after=job.get("after"),
        )
        if is_canceled(job["id"]) or str((res or {}).get("status") or (res or {}).get("state") or "") in ("canceled", "cancelled"):
            _finalize_canceled(job["id"], result=res or job)
            return
        with _jobs_lock:
            _jobs[job["id"]] = res
        _save_job(res)
    except JobCanceled:
        _finalize_canceled(job["id"], result=job)
    except Exception as e:
        if is_canceled(job["id"]):
            _finalize_canceled(job["id"], result=job)
            return
        job["status"] = "error"
        job["error"] = str(e)
        job["progress"] = job.get("progress") or 0
        job["eta_s"] = 0
        job["traceback"] = traceback.format_exc()
        with _jobs_lock:
            _jobs[job["id"]] = job
        _save_job(job)
        set_job_status(job["id"], "error", 0, 0, error=str(e))


# Director stills: POST /stills -> {id, state, url}; GET /stills/{id} -> {state, url}
# FLUX.1-schnell (same graphs as the first-frame path). Stills run one at a time
# (_stills_lock) and go through the single ComfyUI queue, so they never run on
# the GPU at the same time as a video job's workflow.
# ---------------------------------------------------------------------------
STILLS_DIR = T2V_ROOT / "stills"
STILL_ID_RE = re.compile(r"^[a-f0-9]{32}$")
STILL_REF_DENOISE = float(os.environ.get("T2V_STILL_REF_DENOISE", "0.6"))
STILL_SUFFIX = (
    "photorealistic horizontal 16:9 photograph, natural light, realistic textures, "
    "sharp detail, no text, no watermark"
)
STILL_POST_WAIT_S = 40  # studio calls POST /stills with a 60 s httpx timeout
_stills: dict[str, dict] = {}
_stills_events: dict[str, threading.Event] = {}
_stills_meta_lock = threading.Lock()
_stills_lock = threading.Lock()
_gpu_lock = _stills_lock  # stills + postprocess share this; generate uses the Comfy queue


def still_url(still_id: str) -> str:
    return public_url(f"/media/still-{still_id}/still.png")


def _still_path(still_id: str) -> Path:
    return STILLS_DIR / still_id / "still.png"


def _still_set(still_id: str, **fields) -> dict:
    with _stills_meta_lock:
        rec = dict(_stills.get(still_id) or {"id": still_id})
        rec.update(fields)
        rec["updated"] = time.time()
        _stills[still_id] = rec
    try:
        _atomic_write_json(STILLS_DIR / still_id / "still.json", rec)
    except Exception as e:
        log(f"  warn: could not persist still {still_id}: {e}")
    return rec


def _still_get(still_id: str) -> dict | None:
    with _stills_meta_lock:
        rec = _stills.get(still_id)
    if rec:
        return rec
    data = _read_json(STILLS_DIR / still_id / "still.json")
    if not data:
        return None
    state = data.get("state")
    if state not in ("done", "error"):
        # Started by an earlier API process; that work is gone.
        data["state"] = "error"
        data["error"] = RESTART_ERROR
    if data.get("state") == "done" and not _still_path(still_id).is_file():
        data["state"] = "error"
        data["error"] = "still missing"
    with _stills_meta_lock:
        _stills[still_id] = data
    return data


def _still_public(rec: dict) -> dict:
    out = {"id": rec.get("id"), "state": rec.get("state") or "queued", "url": rec.get("url") or ""}
    if rec.get("state") == "error":
        out["error"] = rec.get("error") or "error"
    return out


def _resolve_still_reference(reference, still_id: str) -> Path | None:
    """data: URL (studio asset) or a still URL from this pod. Other hosts are ignored."""
    if not reference or not isinstance(reference, str):
        return None
    ref = reference.strip()
    work = STILLS_DIR / still_id
    if ref.startswith("data:"):
        return save_data_url_image(ref, work / "reference.jpg")
    m = re.search(r"/media/still-([a-f0-9]{32})/still\.png(?:\?.*)?$", ref)
    if m and ref.startswith((PUBLIC_BASE or "") + "/"):
        ref_id = m.group(1)
        ev = _stills_events.get(ref_id)
        if ev is not None:
            ev.wait(timeout=900)
        rec = _still_get(ref_id)
        pth = _still_path(ref_id)
        if rec and rec.get("state") == "done" and pth.is_file():
            return pth
        log(f"  still {still_id}: reference {ref_id} not available, using prompt+seed")
        return None
    m = re.match(r"^/media/([A-Za-z0-9._-]+)/image\.png$", ref.replace(PUBLIC_BASE or "", "", 1))
    if m and ref.startswith((PUBLIC_BASE or "") + "/"):
        pth = OUT_DIR / m.group(1) / "first_frame.png"
        return pth if pth.is_file() else None
    log(f"  still {still_id}: ignoring foreign reference host")
    return None


def render_still(still_id: str, prompt: str, seed: int, reference, width: int, height: int) -> str:
    """Render one Director still with FLUX schnell; img2img from reference when given. Returns its URL."""
    work = STILLS_DIR / still_id
    work.mkdir(parents=True, exist_ok=True)
    dest = _still_path(still_id)
    text = (prompt or "").strip() or "a real-life room"
    full = text + ". " + STILL_SUFFIX
    ref_path = _resolve_still_reference(reference, still_id)
    prefix = f"stills/{still_id}"
    with _stills_lock:
        _still_set(still_id, state="running")
        t0 = now()
        used = "flux"
        if ref_path is not None:
            try:
                generate_flux_i2i(
                    ref_path, full, prefix, seed, width, height, NEG_IMAGE, dest,
                    denoise=STILL_REF_DENOISE, free_before=True, free_after=True,
                )
                used = "flux_i2i"
            except Exception as e:
                log(f"  still {still_id}: Flux i2i failed ({e}); falling back to prompt+seed")
                ref_path = None
        if ref_path is None:
            used = generate_first_frame(
                full, prefix, seed, width, height, NEG_IMAGE, dest,
                free_before=True, free_after=True,
            )
        log(f"  still {still_id} ({used}) {width}x{height} -> {dest}  ({round(now() - t0, 1)}s)")
    if not dest.is_file():
        raise RuntimeError("still was not written")
    _still_set(still_id, backend=used, seconds=round(now() - t0, 2))
    return still_url(still_id)


def _run_still_bg(still_id: str, body: dict) -> None:
    try:
        url = render_still(
            still_id,
            str(body.get("prompt") or ""),
            int(body.get("seed") or 0),
            body.get("reference"),
            int(body.get("width") or 1280),
            int(body.get("height") or 720),
        )
        _still_set(still_id, state="done", url=url)
    except Exception as e:
        log(f"  still {still_id} failed: {e}\n{traceback.format_exc()}")
        _still_set(still_id, state="error", error=str(e), url="")
    finally:
        ev = _stills_events.get(still_id)
        if ev is not None:
            ev.set()


def create_still_job(body: dict) -> dict:
    """Start a still; wait up to STILL_POST_WAIT_S so the usual case returns state=done."""
    still_id = uuid.uuid4().hex
    width = max(256, min(2048, int(body.get("width") or 1280)))
    height = max(256, min(2048, int(body.get("height") or 720)))
    seed = int(body.get("seed") or 0) % (2 ** 32)
    job = {
        "prompt": str(body.get("prompt") or "")[:4000],
        "seed": seed,
        "reference": body.get("reference"),
        "width": width,
        "height": height,
    }
    ev = threading.Event()
    _stills_events[still_id] = ev
    _still_set(
        still_id, state="queued", url=still_url(still_id), created=time.time(),
        prompt=job["prompt"], seed=seed, width=width, height=height,
        has_reference=bool(job["reference"]),
    )
    threading.Thread(target=_run_still_bg, args=(still_id, job), daemon=True).start()
    ev.wait(timeout=STILL_POST_WAIT_S)
    rec = _still_get(still_id) or {"id": still_id, "state": "queued"}
    out = _still_public(rec)
    # The final URL is fixed up front, so the studio can chain it as the next reference
    # even if this one is still rendering; the pod waits for it before using it.
    out["url"] = still_url(still_id) if out.get("state") != "error" else ""
    return out



# ---------------------------------------------------------------------------
# Postprocess: POST /postprocess {url|id, upscale, interpolate} -> {id}
#               GET  /postprocess/{id} -> {state, url}
# Upscale: FlashVSR-v1.1 if the 5.3 GB weight fits on the volume, otherwise
# RealESRGAN x2 + lanczos to 1080p. Interpolation: official Comfy RIFE v4.26.
# Both go through the Comfy queue and _gpu_lock, so they never share the GPU
# with a still (or with each other). Generate jobs already serialize in Comfy.
# ---------------------------------------------------------------------------
PP_DIR = T2V_ROOT / "postprocess"
RIFE_MODEL = "rife_v4.26.safetensors"
ESRGAN_MODEL = "RealESRGAN_x2plus.pth"
FLASHVSR_WEIGHT = Path("/workspace/ComfyUI/models/FlashVSR-v1.1/diffusion_pytorch_model_streaming_dmd.safetensors")
RIFE_PATH = Path("/workspace/ComfyUI/models/frame_interpolation") / RIFE_MODEL
ESRGAN_PATH = Path("/workspace/ComfyUI/models/upscale_models") / ESRGAN_MODEL
_pp: dict[str, dict] = {}
_pp_events: dict[str, threading.Event] = {}
_pp_meta_lock = threading.Lock()


def flashvsr_ready() -> bool:
    return FLASHVSR_WEIGHT.is_file() and FLASHVSR_WEIGHT.stat().st_size > 1_000_000_000


def rife_ready() -> bool:
    return RIFE_PATH.is_file() and RIFE_PATH.stat().st_size > 1_000_000


def esrgan_ready() -> bool:
    return ESRGAN_PATH.is_file() and ESRGAN_PATH.stat().st_size > 1_000_000


def postprocess_backends() -> dict:
    upscale = "flashvsr" if flashvsr_ready() else ("realesrgan-x2" if esrgan_ready() else None)
    interpolate = "rife_v4.26" if rife_ready() else None
    return {
        "upscale": upscale,
        "interpolate": interpolate,
        "flashvsr": flashvsr_ready(),
        "seedvr2": False,
    }


def pp_url(pp_id: str) -> str:
    return public_url(f"/media/pp-{pp_id}/video.mp4")


def _pp_path(pp_id: str) -> Path:
    return PP_DIR / pp_id / "final.mp4"


def _pp_set(pp_id: str, **fields) -> dict:
    with _pp_meta_lock:
        rec = dict(_pp.get(pp_id) or {"id": pp_id})
        rec.update(fields)
        rec["updated"] = time.time()
        _pp[pp_id] = rec
    try:
        _atomic_write_json(PP_DIR / pp_id / "job.json", rec)
    except Exception as e:
        log(f"  warn: could not persist postprocess {pp_id}: {e}")
    return rec


def _pp_get(pp_id: str) -> dict | None:
    with _pp_meta_lock:
        rec = _pp.get(pp_id)
    if rec:
        return rec
    data = _read_json(PP_DIR / pp_id / "job.json")
    if not data:
        return None
    if data.get("state") not in ("done", "error"):
        data["state"] = "error"
        data["error"] = RESTART_ERROR
    if data.get("state") == "done" and not _pp_path(pp_id).is_file():
        data["state"] = "error"
        data["error"] = "video missing"
    with _pp_meta_lock:
        _pp[pp_id] = data
    return data


def _pp_public(rec: dict) -> dict:
    out = {"id": rec.get("id"), "state": rec.get("state") or "queued", "url": rec.get("url") or ""}
    if rec.get("state") == "error":
        out["error"] = rec.get("error") or "error"
    for k in ("gpu_seconds", "upscale_seconds", "interpolate_seconds", "upscale_backend", "interpolate_backend",
              "src_width", "src_height", "src_fps", "dst_width", "dst_height", "dst_fps", "src_seconds"):
        if rec.get(k) is not None:
            out[k] = rec[k]
    return out


def _probe_video(path: Path) -> dict:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,avg_frame_rate,nb_frames,duration",
        "-show_entries", "format=duration",
        "-of", "json", str(path),
    ]
    raw = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    info = json.loads(raw)
    stream = (info.get("streams") or [{}])[0]
    fmt = info.get("format") or {}
    w = int(stream.get("width") or 0)
    h = int(stream.get("height") or 0)
    rate = str(stream.get("avg_frame_rate") or "0/1")
    if "/" in rate:
        a, b = rate.split("/", 1)
        fps = (float(a) / float(b)) if float(b) else 0.0
    else:
        fps = float(rate or 0)
    try:
        nframes = int(stream.get("nb_frames") or 0)
    except Exception:
        nframes = 0
    try:
        duration = float(stream.get("duration") or fmt.get("duration") or 0)
    except Exception:
        duration = 0.0
    return {"width": w, "height": h, "fps": fps, "frames": nframes, "duration": duration}


def _target_1080(w: int, h: int) -> tuple[int, int]:
    w, h = int(w), int(h)
    if w <= 0 or h <= 0:
        return 1080, 1920
    if w >= h:
        nw, nh = 1920, int(round(1920 * h / w / 2) * 2)
        if nh > 1080:
            nh = 1080
            nw = int(round(1080 * w / h / 2) * 2)
    else:
        nw, nh = int(round(1920 * w / h / 2) * 2), 1920
        if nw > 1080:
            nw = 1080
            nh = int(round(1080 * h / w / 2) * 2)
    return max(2, nw), max(2, nh)


def _resolve_pp_source(body: dict) -> Path:
    """Only a local finished video or a media URL from this pod."""
    vid = str(body.get("id") or body.get("video_id") or body.get("video") or "").strip()
    url = str(body.get("url") or body.get("source") or "").strip()
    if not vid and url:
        # /media/<job>/video.mp4|download.mp4|part-N.mp4
        m = re.search(r"/media/([A-Za-z0-9._-]+)/(video\.mp4|download\.mp4|part-[1-9][0-9]*\.mp4)(?:\?.*)?$", url)
        if not m or not (url.startswith((PUBLIC_BASE or "") + "/") or url.startswith("/media/")):
            raise ValueError("url must be a video from this pod")
        vid = m.group(1)
        part = m.group(2)
        if part.startswith("part-"):
            pth = OUT_DIR / vid / part
            if pth.is_file():
                return pth
            raise ValueError("part missing")
    if not vid:
        raise ValueError("url or video id required")
    if not re.match(r"^[A-Za-z0-9._-]+$", vid):
        raise ValueError("invalid video id")
    job = _load_job(vid)
    final = Path((job or {}).get("paths", {}).get("final") or (OUT_DIR / vid / "final.mp4"))
    state = str((job or {}).get("state") or (job or {}).get("status") or "")
    if final.is_file() and (not job or state in ("done", "", "None")):
        return final
    if final.is_file() and state == "done":
        return final
    if final.is_file() and not job:
        return final
    # finished file without job record
    if (OUT_DIR / vid / "final.mp4").is_file():
        return OUT_DIR / vid / "final.mp4"
    raise ValueError("finished video not found")


def _vhs_load(path: Path) -> dict:
    return {
        "class_type": "VHS_LoadVideoPath",
        "inputs": {
            "video": str(path),
            "force_rate": 0,
            "custom_width": 0,
            "custom_height": 0,
            "frame_load_cap": 0,
            "skip_first_frames": 0,
            "select_every_nth": 1,
        },
    }


def _vhs_combine(image_ref, prefix: str, fps: float) -> dict:
    return {
        "class_type": "VHS_VideoCombine",
        "inputs": {
            "images": image_ref,
            "frame_rate": float(fps),
            "loop_count": 0,
            "filename_prefix": prefix,
            "format": "video/h264-mp4",
            "pingpong": False,
            "save_output": True,
        },
    }


def _run_comfy_video(graph: dict, prefix: str, dest: Path, timeout: int = 1800) -> Path:
    pid = submit_workflow(graph, prefix)
    item = wait_workflow(pid, timeout=timeout)
    files = outputs_to_files(item)
    vids = [p for p in files if p.suffix.lower() in {".mp4", ".webm", ".mkv"}]
    if not vids:
        # VHS often writes under the prefix subfolder
        folder = Path("/workspace/ComfyUI/output") / Path(prefix).parent
        stem = Path(prefix).name
        matches = sorted(folder.glob(f"{stem}*.mp4"), key=lambda p: p.stat().st_mtime) if folder.is_dir() else []
        vids = matches
    if not vids:
        raise RuntimeError(f"Comfy produced no video for {prefix}: {item.get('outputs')}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(vids[-1], dest)
    return dest


def _wf_rife(src: Path, prefix: str, fps_out: float, multiplier: int = 2) -> dict:
    return {
        "1": _vhs_load(src),
        "2": {"class_type": "FrameInterpolationModelLoader", "inputs": {"model_name": RIFE_MODEL}},
        "3": {
            "class_type": "FrameInterpolate",
            "inputs": {"interp_model": ["2", 0], "images": ["1", 0], "multiplier": int(multiplier)},
        },
        "4": _vhs_combine(["3", 0], prefix, fps_out),
    }


def _wf_esrgan(src: Path, prefix: str, fps: float, width: int, height: int) -> dict:
    return {
        "1": _vhs_load(src),
        "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": ESRGAN_MODEL}},
        "3": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["2", 0], "image": ["1", 0]}},
        "4": {
            "class_type": "ImageScale",
            "inputs": {
                "image": ["3", 0],
                "upscale_method": "lanczos",
                "width": int(width),
                "height": int(height),
                "crop": "disabled",
            },
        },
        "5": _vhs_combine(["4", 0], prefix, fps),
    }


def _wf_flashvsr(src: Path, prefix: str, scale: int, mode: str, seed: int) -> dict:
    return {
        "1": _vhs_load(src),
        "2": {
            "class_type": "FlashVSRNode",
            "inputs": {
                "frames": ["1", 0],
                "model": "FlashVSR-v1.1",
                "mode": mode,
                "scale": int(scale),
                "tiled_vae": True,
                "tiled_dit": True,
                "unload_dit": True,
                "seed": int(seed),
            },
        },
        "3": _vhs_combine(["2", 0], prefix, 0),  # fps overwritten by caller after probe if needed
    }


def _ffmpeg_scale(src: Path, dest: Path, w: int, h: int) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp.mp4")
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
            "-vf", f"scale={int(w)}:{int(h)}:flags=lanczos",
            "-c:v", "libx264", "-crf", "16", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(tmp),
        ],
        check=True,
    )
    tmp.replace(dest)
    return dest


def _ffmpeg_minterpolate(src: Path, dest: Path, fps: float) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp.mp4")
    vf = f"minterpolate=fps={fps:.3f}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error", "-i", str(src),
            "-vf", vf, "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(tmp),
        ],
        check=True,
    )
    tmp.replace(dest)
    return dest


def run_postprocess(pp_id: str, src: Path, do_upscale: bool, do_interp: bool) -> dict:
    work = PP_DIR / pp_id
    work.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, work / "source.mp4")
    src = work / "source.mp4"
    probe = _probe_video(src)
    src_fps = probe["fps"] or 32.0
    tw, th = _target_1080(probe["width"], probe["height"])
    current = src
    current_fps = src_fps
    upscale_s = 0.0
    interp_s = 0.0
    upscale_backend = None
    interpolate_backend = None
    # When both are requested: upscale first (sharper frames), then RIFE at 1080p.
    with _gpu_lock:
        set_current_job_id(pp_id)
        try:
            if do_upscale:
                if not flashvsr_ready() and not esrgan_ready():
                    raise RuntimeError("no upscaler available")
                _pp_set(pp_id, state="running", step="upscale")
                free_comfy_memory()
                t0 = now()
                up_raw = work / "upscaled_raw.mp4"
                if flashvsr_ready():
                    upscale_backend = "flashvsr"
                    graph = _wf_flashvsr(current, f"postprocess/{pp_id}_up", 2, "tiny-long", 1)
                    # keep source fps in the combine node
                    graph["3"]["inputs"]["frame_rate"] = float(current_fps)
                    _run_comfy_video(graph, f"postprocess/{pp_id}_up", up_raw)
                    _ffmpeg_scale(up_raw, work / "upscaled.mp4", tw, th)
                    current = work / "upscaled.mp4"
                else:
                    upscale_backend = "realesrgan-x2"
                    _run_comfy_video(
                        _wf_esrgan(current, f"postprocess/{pp_id}_up", current_fps, tw, th),
                        f"postprocess/{pp_id}_up",
                        work / "upscaled.mp4",
                    )
                    current = work / "upscaled.mp4"
                upscale_s = round(now() - t0, 2)
                free_comfy_memory()
                log(f"  postprocess {pp_id} upscale {upscale_backend} {upscale_s}s")
            if do_interp:
                _pp_set(pp_id, state="running", step="interpolate")
                out_fps = current_fps * 2
                # If the source is already ~32 fps, 2x lands near 64; if ~16, near 32.
                t0 = now()
                dest = work / "interpolated.mp4"
                if rife_ready():
                    interpolate_backend = "rife_v4.26"
                    free_comfy_memory()
                    _run_comfy_video(
                        _wf_rife(current, f"postprocess/{pp_id}_rife", out_fps, 2),
                        f"postprocess/{pp_id}_rife",
                        dest,
                    )
                    free_comfy_memory()
                else:
                    interpolate_backend = "ffmpeg-minterpolate"
                    _ffmpeg_minterpolate(current, dest, out_fps)
                interp_s = round(now() - t0, 2)
                current = dest
                current_fps = out_fps
                log(f"  postprocess {pp_id} interpolate {interpolate_backend} {interp_s}s")
        finally:
            set_current_job_id(None)
    dest = _pp_path(pp_id)
    if current.resolve() != dest.resolve():
        shutil.copy2(current, dest)
    out_probe = _probe_video(dest)
    gpu_s = 0.0
    if upscale_backend and upscale_backend != "ffmpeg":
        gpu_s += upscale_s
    if interpolate_backend == "rife_v4.26":
        gpu_s += interp_s
    return {
        "src_width": probe["width"],
        "src_height": probe["height"],
        "src_fps": round(src_fps, 3),
        "src_seconds": round(probe["duration"], 3),
        "dst_width": out_probe["width"],
        "dst_height": out_probe["height"],
        "dst_fps": round(out_probe["fps"] or current_fps, 3),
        "upscale_seconds": upscale_s,
        "interpolate_seconds": interp_s,
        "gpu_seconds": round(gpu_s, 2),
        "upscale_backend": upscale_backend,
        "interpolate_backend": interpolate_backend,
    }


def _run_pp_bg(pp_id: str, src: Path, do_upscale: bool, do_interp: bool) -> None:
    try:
        _pp_set(pp_id, state="running")
        meta = run_postprocess(pp_id, src, do_upscale, do_interp)
        _pp_set(pp_id, state="done", url=pp_url(pp_id), **meta)
    except JobCanceled:
        _pp_set(pp_id, state="error", error="canceled", url="")
    except Exception as e:
        log(f"  postprocess {pp_id} failed: {e}\n{traceback.format_exc()}")
        _pp_set(pp_id, state="error", error=str(e), url="")
    finally:
        ev = _pp_events.get(pp_id)
        if ev is not None:
            ev.set()


def create_postprocess_job(body: dict) -> dict:
    do_upscale = bool(body.get("upscale"))
    do_interp = bool(body.get("interpolate"))
    if not do_upscale and not do_interp:
        raise ValueError("set upscale and/or interpolate to true")
    src = _resolve_pp_source(body)
    backends = postprocess_backends()
    if do_upscale and not backends["upscale"]:
        raise RuntimeError("upscaler is not available on this pod")
    # Interpolation can fall back to ffmpeg if RIFE is missing.
    pp_id = uuid.uuid4().hex
    ev = threading.Event()
    _pp_events[pp_id] = ev
    _pp_set(
        pp_id,
        state="queued",
        url="",
        created=time.time(),
        upscale=do_upscale,
        interpolate=do_interp,
        source=str(src),
    )
    threading.Thread(target=_run_pp_bg, args=(pp_id, src, do_upscale, do_interp), daemon=True).start()
    return {"id": pp_id}

class Handler(BaseHTTPRequestHandler):
    server_version = "t2v/1.0"

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Expose-Headers", "Content-Type, Content-Disposition, Content-Length")
        self.send_header("Access-Control-Max-Age", "86400")

    def _send(self, code: int, obj, content_type="application/json"):
        body = obj if isinstance(obj, (bytes, bytearray)) else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        log("api " + (fmt % args))

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()


    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/health"):
            q = comfy_queue()
            missing = missing_system_tools()
            return self._send(503 if missing else 200, {
                "ok": not missing,
                "missing": missing,
                "comfy": comfy_ok(),
                "queue_running": len(q.get("queue_running") or []),
                "queue_pending": len(q.get("queue_pending") or []),
                "public_base": PUBLIC_BASE,
                "t2i_backend": (os.environ.get("T2V_T2I_BACKEND") or T2I_BACKEND or "flux"),
                "style": DEFAULT_STYLE,
                "postprocess": postprocess_backends(),
            })
        if path == "/videos":
            return self._send(200, _list_finished_videos())
        m = re.match(r"^/status/([A-Za-z0-9._-]+)$", path)
        if m:
            job = _load_job(m.group(1))
            if not job:
                return self._send(404, {
                    "state": "error",
                    "error": "неизвестная задача",
                    "message": "Ошибка: неизвестная задача",
                    "progress": 0,
                    "eta_s": 0,
                    "part": 0,
                    "parts": 0,
                    "partUrls": [],
                })
            return self._send(200, status_payload(job))
        m = re.match(r"^/video/([A-Za-z0-9._-]+)$", path)
        if m:
            job = _load_job(m.group(1))
            jid = m.group(1)
            final = Path((job or {}).get("paths", {}).get("final") or (OUT_DIR / jid / "final.mp4"))
            state = (job or {}).get("state") or (job or {}).get("status")
            if not job or state != "done" or not final.is_file():
                # Frontend expects JSON null with HTTP 200 while the video is not ready.
                return self._send(200, None)
            try:
                ensure_poster(jid, final)
            except Exception:
                pass
            job = dict(job)
            job.setdefault("id", jid)
            return self._send(200, video_payload(job))
        m = re.match(r"^/stills/([a-f0-9]{32})$", path)
        if m:
            rec = _still_get(m.group(1))
            if not rec:
                return self._send(404, {"state": "error", "url": "", "error": "unknown still"})
            return self._send(200, _still_public(rec))
        if path == "/stills":
            return self._send(200, {"ok": True, "endpoint": "POST /stills {prompt, seed, reference, width, height} -> {id, state, url}"})
        m = re.match(r"^/postprocess/([a-f0-9]{32})$", path)
        if m:
            rec = _pp_get(m.group(1))
            if not rec:
                return self._send(404, {"state": "error", "url": "", "error": "unknown postprocess job"})
            return self._send(200, _pp_public(rec))
        if path == "/postprocess":
            return self._send(200, {"ok": True, "endpoint": "POST /postprocess {url|id, upscale, interpolate} -> {id}", "backends": postprocess_backends()})
        m = re.match(r"^/media/still-([a-f0-9]{32})/still\.png$", path)
        if m:
            pth = _still_path(m.group(1))
            if not pth.is_file():
                return self._send(404, {"error": "still missing"})
            data = pth.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        m = re.match(r"^/media/pp-([a-f0-9]{32})/(video\.mp4|download\.mp4)$", path)
        if m:
            pth = _pp_path(m.group(1))
            if not pth.is_file():
                return self._send(404, {"error": "video missing"})
            data = pth.read_bytes()
            disp = "attachment" if m.group(2).startswith("download") else "inline"
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'{disp}; filename="{m.group(1)}.mp4"')
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        m = re.match(
            r"^/media/([A-Za-z0-9._-]+)/(video\.mp4|download\.mp4|poster\.jpg|image\.png|part-[1-9][0-9]*\.mp4|still-[1-9]\.jpg)$",
            path,
        )
        if m:
            return self._send_media(m.group(1), m.group(2))
        # Aliases kept so older links still work
        m = re.match(r"^/image/([A-Za-z0-9._-]+)$", path)
        if m:
            return self._send_media(m.group(1), "image.png")
        return self._send(404, {"error": "not found"})

    def _send_media(self, jid: str, name: str):
        work = OUT_DIR / jid
        if re.fullmatch(r"still-[1-9]\.jpg", name):
            pth = work / name
            if not pth.is_file():
                return self._send(404, {"error": "still missing"})
            data = pth.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        if name.startswith("part-") and name.endswith(".mp4"):
            pth = work / name
            if not pth.is_file():
                return self._send(404, {"error": "part missing"})
            data = pth.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'inline; filename="{jid}-{name}"')
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        if name in ("video.mp4", "download.mp4"):
            pth = work / "final.mp4"
            job = _load_job(jid)
            state = str((job or {}).get("state") or (job or {}).get("status") or "")
            if state != "done":
                return self._send(404, {"error": "video not ready"})
            if job and (job.get("paths") or {}).get("final"):
                alt = Path(job["paths"]["final"])
                if alt.is_file():
                    pth = alt
            if not pth.is_file():
                return self._send(404, {"error": "video missing"})
            data = pth.read_bytes()
            disp = "attachment" if name.startswith("download") else "inline"
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'{disp}; filename="{jid}.mp4"')
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        if name == "poster.jpg":
            try:
                pth = ensure_poster(jid)
            except Exception:
                pth = work / "poster.jpg"
            if not pth.is_file():
                return self._send(404, {"error": "poster missing"})
            data = pth.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        if name == "image.png":
            pth = work / "first_frame.png"
            if not pth.is_file():
                return self._send(404, {"error": "image missing"})
            data = pth.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(data)))
            self._cors()
            self.end_headers()
            self.wfile.write(data)
            return
        return self._send(404, {"error": "not found"})

    def do_DELETE(self):
        path = self.path.split("?", 1)[0]
        m = re.match(r"^/jobs/([A-Za-z0-9._-]+)$", path)
        if m:
            code, body = cancel_job(m.group(1))
            return self._send(code, body)
        m = re.match(r"^/videos/([A-Za-z0-9._-]+)$", path)
        if not m:
            return self._send(404, {"error": "not found"})
        jid = m.group(1)
        if not _delete_job(jid):
            return self._send(404, {"error": "unknown job"})
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        m = re.match(r"^/cancel/([A-Za-z0-9._-]+)$", path)
        if m:
            # Optional empty body
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            code, body = cancel_job(m.group(1))
            return self._send(code, body)
        if path == "/stills":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("body must be an object")
                if not str(body.get("prompt") or "").strip():
                    return self._send(400, {"error": "prompt required"})
                int(body.get("seed") or 0)
            except Exception as e:
                return self._send(400, {"error": f"invalid body: {e}"})
            return self._send(200, create_still_job(body))
        if path == "/postprocess":
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
                if not isinstance(body, dict):
                    raise ValueError("body must be an object")
                return self._send(202, create_postprocess_job(body))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception as e:
                return self._send(400, {"error": f"invalid body: {e}"})
        if path != "/generate":
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        ctype = (self.headers.get("Content-Type") or "").lower()
        prompt = ""
        seconds = 5
        seed = None
        image_path = None
        req_style = None
        req_steps = None
        req_mode = None
        req_before = None
        req_after = None
        req_client_id = None
        try:
            if "multipart/form-data" in ctype:
                fields, files = _parse_multipart(self.headers.get("Content-Type"), raw)
                prompt = (fields.get("prompt") or "").strip()
                if fields.get("seconds"):
                    seconds = int(fields.get("seconds"))
                if fields.get("seed"):
                    seed = int(fields.get("seed"))
                if fields.get("style"):
                    req_style = fields.get("style")
                if fields.get("steps"):
                    req_steps = int(fields.get("steps"))
                req_mode = fields.get("mode")
                req_before = fields.get("before") or fields.get("before_prompt")
                req_after = fields.get("after") or fields.get("after_prompt")
                req_client_id = (fields.get("client_request_id") or fields.get("request_id") or "").strip() or None
                file = files.get("image") or files.get("file") or files.get("photo") or files.get("before_image") or files.get("before")
                if file and file[1]:
                    JOBS_DIR.mkdir(parents=True, exist_ok=True)
                    ext = Path(file[0] or "upload.jpg").suffix.lower() or ".jpg"
                    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
                        ext = ".jpg"
                    tmp = JOBS_DIR / f"upload-{uuid.uuid4().hex}{ext}"
                    tmp.write_bytes(file[1])
                    image_path = str(tmp)
            else:
                body = json.loads(raw.decode("utf-8") or "{}")
                prompt = (body.get("prompt") or "").strip()
                seconds = int(body.get("seconds") or 5)
                seed = body.get("seed")
                image = body.get("image")
                req_style = body.get("style")
                req_steps = body.get("steps")
                req_mode = body.get("mode")
                req_before = body.get("before") or body.get("before_prompt")
                req_after = body.get("after") or body.get("after_prompt")
                req_client_id = (body.get("client_request_id") or body.get("request_id") or "").strip() or None
                if image:
                    JOBS_DIR.mkdir(parents=True, exist_ok=True)
                    if isinstance(image, str) and image.startswith("data:"):
                        image_path = str(save_data_url_image(image, JOBS_DIR / f"upload-{uuid.uuid4().hex}.jpg"))
                    elif isinstance(image, str) and not image.startswith("http"):
                        # server-side path fallback, not used by the website
                        image_path = image
        except Exception as e:
            return self._send(400, {"error": f"invalid body: {e}"})
        if not prompt and not image_path and not (req_before and req_after):
            return self._send(400, {"error": "prompt or image required"})
        if seconds < 5:
            seconds = 5
        if seconds > 60:
            seconds = 60
        job_mode = normalize_mode(req_mode)
        req_fp = _request_fingerprint(
            prompt, seconds, job_mode, image_path, req_before, req_after, req_client_id,
        )
        existing = _find_active_duplicate(req_fp)
        if existing and existing.get("id"):
            log(f"  reuse in-flight job {existing['id']} for {req_fp[:40]}")
            return self._send(202, {"id": existing["id"], "reused": True})
        job_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        job = {
            "id": job_id,
            "status": "queued",
            "state": "queued",
            "message": STATE_MESSAGE["queued"],
            "progress": 0,
            "eta_s": estimate_remaining("queued", clips_for_seconds(seconds), mode=job_mode, seconds=seconds),
            "prompt": prompt,
            "seconds": seconds,
            "image": image_path,
            "seed": seed,
            "style": normalize_style(req_style),
            "steps": int(req_steps or STEPS),
            "mode": job_mode,
            "before": (req_before or "").strip() or None,
            "after": (req_after or "").strip() or None,
            "created": time.time(),
            "request_fp": req_fp,
            "client_request_id": req_client_id,
        }
        with _jobs_lock:
            _jobs[job_id] = job
        _save_job(job)
        th = threading.Thread(target=_run_job_bg, args=(job,), daemon=True)
        th.start()
        return self._send(202, {"id": job_id, "reused": False})


def serve(host: str, port: int) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    reload_jobs_on_start()
    httpd = ThreadingHTTPServer((host, port), Handler)
    log(f"t2v API on http://{host}:{port}")
    log(f"  public base: {PUBLIC_BASE or '(set T2V_PUBLIC_BASE)'}")
    log("  POST /generate          JSON {prompt, seconds, image?, style?, steps?, mode?, before?, after?, client_request_id?} -> {id, reused}")
    log("  POST /cancel/{id}       cancel a queued/running job, keep finished parts")
    log("  DELETE /jobs/{id}       same as POST /cancel/{id}")
    log("  GET  /status/{id}       {state, message, progress, eta_s, part, parts, partUrls, updated_at}")
    log("  GET  /video/{id}        null or {id, prompt, seconds, url, downloadUrl, poster, imageUrl}")
    log("  GET  /videos            [finished video objects]")
    log("  DELETE /videos/{id}     204")
    log("  GET  /media/{id}/video.mp4|download.mp4|poster.jpg|image.png|part-N.mp4")
    log("  GET  /health")
    log("  POST /stills            JSON {prompt, seed, reference?, width, height} -> {id, state, url}")
    log("  GET  /stills/{id}       {state, url}")
    log("  POST /postprocess       JSON {url|id, upscale, interpolate} -> {id}")
    log("  GET  /postprocess/{id}  {state, url, gpu_seconds?}")
    log(f"  t2i backend: {os.environ.get('T2V_T2I_BACKEND') or T2I_BACKEND or 'flux'}")
    httpd.serve_forever()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Wan 2.2 text-to-video pipeline")
    p.add_argument("--prompt", default="", help="User text in any language")
    p.add_argument("--seconds", type=int, default=5, help="5, 10, 15, 30, 60 (5 s per clip, max 60)")
    p.add_argument("--out", default="", help="Final mp4 path")
    p.add_argument("--image", default="", help="Skip T2I and animate this still instead")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--style", default=DEFAULT_STYLE, help="real (default) or vivid")
    p.add_argument("--steps", type=int, default=None, help="I2V sampler steps (default 4). Flux T2I is always 4 schnell steps.")
    p.add_argument("--mode", default="video", help="video (default) or transform (before → after / FLF2V)")
    p.add_argument("--before", default="", help="Transform: before-state text (optional if the prompt has an arrow)")
    p.add_argument("--after", default="", help="Transform: after-state text")
    p.add_argument("--width", type=int, default=WIDTH)
    p.add_argument("--height", type=int, default=HEIGHT)
    p.add_argument("--serve", action="store_true", help="Run the HTTP API")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = p.parse_args(argv)

    if args.serve:
        serve(args.host, args.port)
        return 0
    if not args.prompt and not args.image:
        p.error("provide --prompt and/or --image, or --serve")
    res = run_pipeline(
        prompt=args.prompt,
        seconds=args.seconds,
        out=args.out or None,
        image=args.image or None,
        seed=args.seed,
        width=args.width,
        height=args.height,
        style=args.style,
        steps=args.steps,
        mode=args.mode,
        before=args.before or None,
        after=args.after or None,
    )
    print(json.dumps({k: res[k] for k in res if k != "traceback"}, ensure_ascii=False, indent=2))
    return 0 if res.get("status") == "done" else 1


if __name__ == "__main__":
    sys.exit(main())
