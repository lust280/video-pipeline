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
    val = os.environ.get(name, default)
    return (val or "").strip()


def is_placeholder(value: str) -> bool:
    """True for empty values and for the YOUR_* placeholders shipped in .env.example."""
    return (not value) or value.startswith(PLACEHOLDER_PREFIX)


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
    vast_image: str = field(default_factory=lambda: _env("VAST_COMFY_IMAGE"))
    vast_onstart: str = field(default_factory=lambda: _env("VAST_ONSTART"))
    vast_gpu_names: str = field(default_factory=lambda: _env("VAST_GPU_NAMES", "RTX 4090,RTX 5090,A100 SXM4,H100 SXM"))
    vast_min_gpu_ram_gb: float = field(default_factory=lambda: float(_env("VAST_MIN_GPU_RAM_GB", "24")))
    vast_disk_gb: int = field(default_factory=lambda: int(_env("VAST_DISK_GB", "120")))
    vast_max_dph: float = field(default_factory=lambda: float(_env("VAST_MAX_DPH", "1.50")))
    vast_boot_timeout_s: int = field(default_factory=lambda: int(_env("VAST_BOOT_TIMEOUT_S", "1200")))
    comfy_ready_timeout_s: int = field(default_factory=lambda: int(_env("COMFY_READY_TIMEOUT_S", "1800")))
    shot_timeout_s: int = field(default_factory=lambda: int(_env("SHOT_TIMEOUT_S", "1800")))
    comfy_scheme: str = field(default_factory=lambda: _env("COMFY_SCHEME", "http"))
    comfy_verify_tls: bool = field(default_factory=lambda: _env("COMFY_VERIFY_TLS", "1") not in ("0", "false", "no"))
    max_shot_frames: int = field(default_factory=lambda: int(_env("MAX_SHOT_FRAMES", "241")))
    vast_keep_instance: bool = field(default_factory=lambda: _env("VAST_KEEP_INSTANCE", "0") in ("1", "true", "yes"))
    comfy_workflow: str = field(
        default_factory=lambda: _env("COMFY_WORKFLOW", "skills/ltx25-image-to-video/workflows/ltx25_t2v.api.json")
    )

    def __post_init__(self) -> None:
        # .env.example ships YOUR_* placeholders: treat them as "not set"
        for name in ("vast_api_key", "comfyui_url", "comfyui_token", "vast_template_hash", "vast_image"):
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
