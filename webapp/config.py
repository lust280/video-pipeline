"""Runtime configuration, read from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # optional: python-dotenv is in requirements.txt but never required at runtime
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass

PLACEHOLDER_PREFIX = "YOUR_"


def _env(name: str, default: str = "") -> str:
    val = (os.environ.get(name) or "").strip()
    return val or default  # unset and empty both mean "use the default" (Render keeps empty sync:false vars)


def is_placeholder(value: str) -> bool:
    """True for empty values and for the YOUR_* placeholders shipped in .env.example."""
    return (not value) or value.startswith(PLACEHOLDER_PREFIX)


DEFAULT_VAST_IMAGE = "pytorch/pytorch:2.14.1-cuda13.0-cudnn9-runtime"
# Ampere or newer, >= 32 GB VRAM (the LTX-2.5 GGUF DiT is 14 GB, its Gemma-4 text encoder 26 GB, loaded one at a time)
DEFAULT_GPU_NAMES = ("RTX 5090,RTX A6000,A40,L40S,L40,RTX 6000Ada,RTX 5880Ada,RTX PRO 5000,RTX PRO 6000 WS,"
                     "RTX PRO 6000 S,A100 PCIE,A100 SXM4,A100X,H100 PCIE,H100 SXM,H100 NVL")


def default_onstart_url() -> str:
    """scripts/vast_onstart.sh of the very commit Render deployed (RENDER_GIT_* are set by Render), else main."""
    repo = _env("RENDER_GIT_REPO_SLUG", "lust280/video-pipeline")
    ref = _env("RENDER_GIT_COMMIT", "main")
    return f"https://raw.githubusercontent.com/{repo}/{ref}/scripts/vast_onstart.sh"


@dataclass
class Settings:
    output_dir: Path = field(default_factory=lambda: Path(_env("OUTPUT_DIR", "/tmp/video-pipeline")))
    max_jobs_kept: int = field(default_factory=lambda: int(_env("MAX_JOBS_KEPT", "20")))
    ffmpeg_bin: str = field(default_factory=lambda: _env("FFMPEG_BIN"))
    # --- preview backend
    preview_fps: int = field(default_factory=lambda: int(_env("PREVIEW_FPS", "24")))
    preview_preset: str = field(default_factory=lambda: _env("PREVIEW_X264_PRESET", "veryfast"))
    # 0 = auto: on cgroup limits <= 768 MB (Render free) work at 1280px tall and scale up to the target
    preview_work_max_height: int = field(default_factory=lambda: int(_env("PREVIEW_WORK_MAX_HEIGHT", "0") or "0"))
    # --- vast backend
    vast_api_key: str = field(default_factory=lambda: _env("VAST_API_KEY"))
    vast_api_base: str = field(default_factory=lambda: _env("VAST_API_BASE", "https://console.vast.ai/api/v0"))
    comfyui_url: str = field(default_factory=lambda: _env("COMFYUI_URL"))
    comfyui_token: str = field(default_factory=lambda: _env("COMFYUI_AUTH_TOKEN"))
    vast_template_hash: str = field(default_factory=lambda: _env("VAST_TEMPLATE_HASH"))
    # Built-in default: a stock PyTorch image + scripts/vast_onstart.sh (pinned ComfyUI, ComfyUI-GGUF, LTX-2.5 weights).
    vast_image: str = field(default_factory=lambda: _env("VAST_COMFY_IMAGE", DEFAULT_VAST_IMAGE))
    vast_onstart: str = field(default_factory=lambda: _env("VAST_ONSTART"))
    vast_onstart_url: str = field(default_factory=lambda: _env("VAST_ONSTART_URL", default_onstart_url()))
    vast_gpu_names: str = field(default_factory=lambda: _env("VAST_GPU_NAMES", DEFAULT_GPU_NAMES))
    vast_min_gpu_ram_gb: float = field(default_factory=lambda: float(_env("VAST_MIN_GPU_RAM_GB", "32")))
    vast_min_cpu_ram_gb: float = field(default_factory=lambda: float(_env("VAST_MIN_CPU_RAM_GB", "64")))
    vast_min_inet_down_mbps: float = field(default_factory=lambda: float(_env("VAST_MIN_INET_DOWN_MBPS", "1000")))
    vast_min_cuda: float = field(default_factory=lambda: float(_env("VAST_MIN_CUDA", "13.0")))
    vast_exclude_countries: str = field(default_factory=lambda: _env("VAST_EXCLUDE_COUNTRIES", "CN"))
    vast_disk_gb: int = field(default_factory=lambda: int(_env("VAST_DISK_GB", "100")))
    vast_max_dph: float = field(default_factory=lambda: float(_env("VAST_MAX_DPH", "1.50")))
    # Hard cap: the instance destroys itself after this many minutes even if this app dies mid-job.
    vast_max_minutes: int = field(default_factory=lambda: int(_env("VAST_MAX_MINUTES", "90")))
    vast_boot_timeout_s: int = field(default_factory=lambda: int(_env("VAST_BOOT_TIMEOUT_S", "1200")))
    comfy_ready_timeout_s: int = field(default_factory=lambda: int(_env("COMFY_READY_TIMEOUT_S", "2400")))
    shot_timeout_s: int = field(default_factory=lambda: int(_env("SHOT_TIMEOUT_S", "1800")))
    # Self-ping while a job runs so Render's free plan does not spin down mid-job (RENDER_EXTERNAL_URL is set by Render)
    keepalive_url: str = field(default_factory=lambda: _env("KEEPALIVE_URL", _env("RENDER_EXTERNAL_URL")))
    keepalive_interval_s: int = field(default_factory=lambda: int(_env("KEEPALIVE_INTERVAL_S", "240")))
    hf_token: str = field(default_factory=lambda: _env("HF_TOKEN"))
    admin_token: str = field(default_factory=lambda: _env("ADMIN_TOKEN"))
    comfy_scheme: str = field(default_factory=lambda: _env("COMFY_SCHEME", "http"))
    comfy_verify_tls: bool = field(default_factory=lambda: _env("COMFY_VERIFY_TLS", "1") not in ("0", "false", "no"))
    max_shot_frames: int = field(default_factory=lambda: int(_env("MAX_SHOT_FRAMES", "241")))
    vast_keep_instance: bool = field(default_factory=lambda: _env("VAST_KEEP_INSTANCE", "0") in ("1", "true", "yes"))
    # Default: chain scenes (T2V then I2V from the previous last frame). Set to 0 for independent T2V.
    vast_scene_chain: bool = field(default_factory=lambda: _env("VAST_SCENE_CHAIN", "1") in ("1", "true", "yes"))
    comfy_workflow: str = field(
        default_factory=lambda: _env("COMFY_WORKFLOW", "webapp/workflows/ltx25_t2v_gguf.api.json")
    )
    comfy_i2v_workflow: str = field(
        default_factory=lambda: _env("COMFY_I2V_WORKFLOW", "webapp/workflows/ltx25_i2v_gguf.api.json")
    )

    def __post_init__(self) -> None:
        # .env.example ships YOUR_* placeholders: treat them as "not set"
        for name in ("vast_api_key", "comfyui_url", "comfyui_token", "vast_template_hash", "vast_image", "hf_token",
                     "admin_token"):
            if is_placeholder(getattr(self, name)):
                setattr(self, name, "")

    def vast_key_ok(self) -> bool:
        return not is_placeholder(self.vast_api_key)

    def comfy_url_ok(self) -> bool:
        return not is_placeholder(self.comfyui_url)


REPO_ROOT = Path(__file__).resolve().parent.parent
WEBAPP_DIR = Path(__file__).resolve().parent


def get_settings() -> Settings:
    """Settings are re-read on every call so tests and .env edits take effect without a restart."""
    return Settings()
