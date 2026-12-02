"""fal.ai overflow backend for Video Studio.

When no RunPod GPU is free, the studio renders on fal.ai instead of failing.

How it works: the pod pipeline (pod/t2v.py) is loaded in this process and its
ComfyUI calls are swapped for fal requests. Everything else stays the pod's own
code: prompt expansion, the multi-part plan, the «было → стало» still prompts and
denoise schedule, the FLF2V chain, job status, parts and media routes. The
patched t2v HTTP API listens on 127.0.0.1 only, and main.py talks to it exactly
like it talks to the pod. Studio job ids for fal jobs carry the "fal-" prefix.

  stills     fal-ai/flux/dev (text) and fal-ai/flux/dev/image-to-image (after/mid stills)
  clips      fal-ai/wan/v2.2-a14b/image-to-video/turbo (start frame, plus end frame for FLF2V)
  32 fps     fal-ai/rife/video per finished part (optional, FAL_RIFE=0 turns it off)
  concat     ffmpeg on this machine (imageio-ffmpeg binary), stream copy
  rebuild    «Разбор → Сборка» preset: Grok Imagine stills + first/last-frame clips, see rebuild.py

Config (env):
  FAL_KEY                   required. Never logged; only its last 4 characters are ever shown.
  VIDEO_BACKEND             "fal" sends every new video to fal and does not touch RunPod. Unset keeps the GPU.
  VIDEO_BACKEND_FALLBACK    "fal" (default when FAL_KEY is set) or "off"/"none" to disable overflow.
  FAL_WHEN_GPU_BUSY         "1" (default): also use fal while the pod is busy with another video.
  FAL_MAX_CONCURRENCY       parallel fal requests from this process (default 2, new accounts allow 2).
  FAL_VIDEO_RESOLUTION      720p (default), 580p or 480p.
  FAL_RIFE                  "1" (default) interpolate each part to 32 fps on fal.
  FAL_POD_PORT              local port of the patched t2v API (default 19124).
  FAL_WORK_DIR              scratch folder for jobs (default /tmp/fal-t2v).
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

QUEUE_BASE = "https://queue.fal.run"
WAN_TURBO = "fal-ai/wan/v2.2-a14b/image-to-video/turbo"
FLUX_T2I = "fal-ai/flux/dev"
FLUX_I2I = "fal-ai/flux/dev/image-to-image"
RIFE = "fal-ai/rife/video"

# List prices (fal model pages, Dec 2026). Used for the owner cost report only.
WAN_TURBO_PRICE = {"720p": 0.10, "580p": 0.075, "480p": 0.05}
FLUX_T2I_PER_MP = 0.025
FLUX_I2I_PER_MP = 0.03
RIFE_PER_CLIP_EST = 0.01

ID_PREFIX = "fal-"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _key() -> str:
    return _env("FAL_KEY")


def key_hint() -> str:
    key = _key()
    return ("…" + key[-4:]) if key else ""


def forced() -> bool:
    """VIDEO_BACKEND=fal: every new video goes to fal. Unset or anything else keeps RunPod."""
    return _env("VIDEO_BACKEND").lower() == "fal"


def enabled() -> bool:
    """fal is available when FAL_KEY is set. Overflow can be switched off unless VIDEO_BACKEND=fal."""
    if not _key():
        return False
    if forced():
        return True
    mode = _env("VIDEO_BACKEND_FALLBACK", "fal").lower()
    return mode in {"fal", "1", "true", "yes", "on", ""}


def when_gpu_busy() -> bool:
    return _env("FAL_WHEN_GPU_BUSY", "1").lower() in {"1", "true", "yes", "on"}


def port() -> int:
    return int(_env("FAL_POD_PORT", "19124") or 19124)


def local_base() -> str:
    return f"http://127.0.0.1:{port()}"


def work_dir() -> Path:
    return Path(_env("FAL_WORK_DIR", "/tmp/fal-t2v") or "/tmp/fal-t2v")


def resolution() -> str:
    value = _env("FAL_VIDEO_RESOLUTION", "720p").lower()
    return value if value in WAN_TURBO_PRICE else "720p"


def rife_enabled() -> bool:
    return _env("FAL_RIFE", "1").lower() in {"1", "true", "yes", "on"}


def is_fal_job(job_id: str | None) -> bool:
    return isinstance(job_id, str) and job_id.startswith(ID_PREFIX)


def studio_id(local_id: str) -> str:
    return local_id if is_fal_job(local_id) else ID_PREFIX + local_id


def local_id(job_id: str) -> str:
    return job_id[len(ID_PREFIX):] if is_fal_job(job_id) else job_id


_FAL_PATH = re.compile(r"^/(status|video|cancel|videos|jobs|media)/fal-([A-Za-z0-9._-]+)(/.*)?$")


def route(path: str) -> tuple[bool, str]:
    """(is_fal, local path) for a pod API path such as /status/fal-<id> or /media/fal-<id>/video.mp4."""
    m = _FAL_PATH.match(path or "")
    if not m:
        return False, path
    return True, f"/{m.group(1)}/{m.group(2)}{m.group(3) or ''}"


# ---- account health -------------------------------------------------------
# A 401/403 from fal (bad key, exhausted balance, locked user) pauses the overflow for a while,
# so new videos get the normal "no GPU" answer instead of a debit and a sure failure.

_health = {"blocked_until": 0.0, "reason": ""}
BLOCK_SECONDS = 600


def healthy() -> bool:
    return time.time() >= _health["blocked_until"]


def block(reason: str) -> None:
    _health["blocked_until"] = time.time() + BLOCK_SECONDS
    _health["reason"] = reason[:200]


def health_info() -> dict[str, Any]:
    return {
        "enabled": enabled(),
        "healthy": healthy(),
        "reason": _health["reason"] if not healthy() else "",
        "key": key_hint(),
        "resolution": resolution(),
        "rife": rife_enabled(),
        "running": _server_started.is_set(),
    }


# ---- fal queue client (sync, used from the pipeline threads) ---------------

class FalError(RuntimeError):
    pass


class FalAuthError(FalError):
    pass


_slots: threading.BoundedSemaphore | None = None
_slots_lock = threading.Lock()


def _semaphore() -> threading.BoundedSemaphore:
    global _slots
    with _slots_lock:
        if _slots is None:
            _slots = threading.BoundedSemaphore(max(1, int(_env("FAL_MAX_CONCURRENCY", "2") or 2)))
        return _slots


def _headers() -> dict[str, str]:
    return {"Authorization": "Key " + _key(), "Content-Type": "application/json"}


def _error_text(res: httpx.Response) -> str:
    try:
        data = res.json()
        detail = data.get("detail") if isinstance(data, dict) else data
        return json.dumps(detail, ensure_ascii=False)[:300]
    except Exception:
        return (res.text or "")[:300]


class FalClient:
    """Minimal fal queue API client: submit, poll, fetch, cancel. Retries 429/5xx."""

    def __init__(self, transport: httpx.BaseTransport | None = None, sleep=time.sleep) -> None:
        self._transport = transport
        self._sleep = sleep

    def _client(self, timeout: float = 60.0) -> httpx.Client:
        return httpx.Client(timeout=timeout, transport=self._transport, follow_redirects=True)

    def submit(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        delay = 2.0
        last = ""
        for _ in range(12):
            try:
                with self._client() as client:
                    res = client.post(f"{QUEUE_BASE}/{endpoint}", json=payload, headers=_headers())
            except httpx.HTTPError as exc:
                last = f"network: {exc.__class__.__name__}"
                self._sleep(delay)
                delay = min(delay * 2, 30.0)
                continue
            if res.status_code in (401, 403):
                text = _error_text(res)
                block(f"fal {res.status_code}: {text}")
                raise FalAuthError(f"fal отказал ({res.status_code}): {text}")
            if res.status_code == 429 or res.status_code >= 500:
                last = f"{res.status_code}: {_error_text(res)}"
                self._sleep(delay)
                delay = min(delay * 2, 30.0)
                continue
            if res.status_code >= 400:
                raise FalError(f"fal {res.status_code}: {_error_text(res)}")
            data = res.json()
            if not data.get("request_id"):
                raise FalError("fal did not return a request id")
            return data
        raise FalError(f"fal is busy, gave up submitting ({last})")

    def status(self, handle: dict[str, Any]) -> dict[str, Any]:
        with self._client(timeout=30.0) as client:
            res = client.get(handle["status_url"], headers=_headers())
        if res.status_code in (401, 403):
            raise FalAuthError(f"fal отказал ({res.status_code}): {_error_text(res)}")
        if res.status_code >= 400 and res.status_code != 202:
            raise httpx.HTTPStatusError("status", request=res.request, response=res)
        return res.json()

    def result(self, handle: dict[str, Any]) -> dict[str, Any]:
        with self._client(timeout=60.0) as client:
            res = client.get(handle["response_url"], headers=_headers())
        if res.status_code >= 400:
            raise FalError(f"fal request failed ({res.status_code}): {_error_text(res)}")
        return res.json()

    def cancel(self, handle: dict[str, Any]) -> None:
        url = handle.get("cancel_url")
        if not url:
            return
        try:
            with self._client(timeout=15.0) as client:
                client.put(url, headers=_headers())
        except httpx.HTTPError:
            pass

    def download(self, url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        for attempt in range(4):
            try:
                with self._client(timeout=120.0) as client:
                    with client.stream("GET", url) as res:
                        res.raise_for_status()
                        with tmp.open("wb") as fh:
                            for chunk in res.iter_bytes(1 << 16):
                                fh.write(chunk)
                tmp.replace(dest)
                return dest
            except httpx.HTTPError:
                if attempt == 3:
                    raise
                self._sleep(2.0 * (attempt + 1))
        return dest

    def run(self, endpoint: str, payload: dict[str, Any], *, should_cancel=None, on_wait=None,
            timeout: float = 900.0, poll: float = 2.0) -> dict[str, Any]:
        """Submit and wait for one request, holding a concurrency slot the whole time."""
        slots = _semaphore()
        while not slots.acquire(timeout=1.0):
            if should_cancel and should_cancel():
                raise _canceled()
            if on_wait:
                on_wait()
        try:
            handle = self.submit(endpoint, payload)
            started = time.monotonic()
            misses = 0
            while True:
                if should_cancel and should_cancel():
                    self.cancel(handle)
                    raise _canceled()
                if on_wait:
                    on_wait()
                try:
                    st = self.status(handle)
                    misses = 0
                except FalAuthError:
                    raise
                except (httpx.HTTPError, ValueError):
                    misses += 1
                    if misses > 30:
                        raise FalError("lost contact with fal while waiting")
                    self._sleep(poll)
                    continue
                state = str(st.get("status") or "").upper()
                if state == "COMPLETED":
                    return self.result(handle)
                if state in {"FAILED", "CANCELLED", "CANCELED"}:
                    detail = st.get("error") or st.get("detail") or ""
                    if isinstance(detail, dict):
                        detail = detail.get("message") or detail.get("error") or ""
                    raise FalError(f"fal {state.lower()}: {detail}".strip().rstrip(":"))
                if time.monotonic() - started > timeout:
                    self.cancel(handle)
                    raise FalError(f"fal request timed out after {int(timeout)}s")
                self._sleep(poll)
        finally:
            slots.release()


def _canceled() -> Exception:
    t2v = _t2v_module
    if t2v is not None:
        return t2v.JobCanceled(t2v.current_job_id() or "")
    return FalError("canceled")


# ---- helpers ---------------------------------------------------------------

def ffmpeg_exe() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def ensure_ffmpeg_on_path(root: Path) -> None:
    """t2v calls plain "ffmpeg". Render's Python image has none, so link the imageio-ffmpeg binary."""
    if shutil.which("ffmpeg"):
        return
    exe = ffmpeg_exe()
    if not exe or not Path(exe).is_file():
        return
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    link = bin_dir / "ffmpeg"
    if not link.exists():
        try:
            link.symlink_to(exe)
        except OSError:
            shutil.copy2(exe, link)
            link.chmod(0o755)
    os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")


def probe_duration(path: Path) -> float:
    """Duration in seconds via `ffmpeg -i` (no ffprobe on Render)."""
    try:
        r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=30)
    except Exception:
        return 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def data_uri(path: Path) -> str:
    """JPEG data URI for an input still (fal accepts data URIs; keeps the request small)."""
    jpg = path.with_name(path.stem + "_fal.jpg")
    r = subprocess.run(
        [ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(path), "-q:v", "2", str(jpg)],
        capture_output=True, text=True,
    )
    src, mime = (jpg, "image/jpeg") if r.returncode == 0 and jpg.is_file() else (path, "image/png")
    return f"data:{mime};base64," + base64.b64encode(src.read_bytes()).decode("ascii")


def rife_parts_ready(futures) -> bool:
    """True when every background RIFE job finished and replaced its part.

    A part that is still the raw 16 fps clip must not be stream-copied next to a 32 fps one.
    """
    for fut in futures:
        if not fut.done():
            return False
        try:
            if fut.result() is not True:
                return False
        except Exception:
            return False
    return True


def concat_copy(parts: list[Path], dest: Path) -> Path:
    ff = ffmpeg_exe()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if len(parts) == 1:
        shutil.copy2(parts[0], dest)
        return dest
    lst = dest.with_suffix(".parts.txt")
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    tmp = dest.with_name(dest.stem + ".tmp.mp4")
    r = subprocess.run([ff, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                        "-c", "copy", "-movflags", "+faststart", str(tmp)], capture_output=True, text=True)
    if r.returncode != 0:
        r = subprocess.run([ff, "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                            "-threads", "2", "-an", "-movflags", "+faststart", str(tmp)], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"ffmpeg concat failed: {r.stderr[-300:]}")
    tmp.replace(dest)
    return dest


# ---- per-job cost (owner report) -------------------------------------------

_costs: dict[str, float] = {}
_costs_lock = threading.Lock()


def add_cost(job_id: str | None, usd: float) -> None:
    if not job_id:
        return
    with _costs_lock:
        _costs[job_id] = round(_costs.get(job_id, 0.0) + usd, 4)


def job_cost(job_id: str | None) -> float:
    with _costs_lock:
        return _costs.get(job_id or "", 0.0)


def estimate_video_cost(seconds: int, mode: str = "video", res: str | None = None) -> float:
    """List-price estimate for one video on fal (stills + clips + RIFE)."""
    n = max(1, int(round(max(5, int(seconds)) / 5.0)))
    mp = 720 * 1280 / 1e6
    clip = WAN_TURBO_PRICE.get(res or resolution(), 0.10)
    stills = FLUX_T2I_PER_MP * mp + (n * FLUX_I2I_PER_MP * mp if mode == "transform" else 0.0)
    rife = n * RIFE_PER_CLIP_EST if rife_enabled() else 0.0
    return round(n * clip + stills + rife, 3)


# ---- the patched pod pipeline ----------------------------------------------

_t2v_module = None
_server_started = threading.Event()
_server_lock = threading.Lock()
_client = FalClient()
_rife_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="fal-rife")
_rife_jobs: dict[str, list[Future]] = {}
_rife_lock = threading.Lock()
_clip_urls: dict[tuple[str, int], str] = {}


def _seed(value: Any) -> int:
    try:
        return int(value) & 0x7FFFFFFF
    except (TypeError, ValueError):
        return 0


def load_t2v(root: Path | None = None):
    """Import pod/t2v.py with its paths pointed at the scratch folder, then patch it for fal."""
    global _t2v_module
    if _t2v_module is not None:
        return _t2v_module
    root = Path(root or work_dir())
    root.mkdir(parents=True, exist_ok=True)
    os.environ["T2V_ROOT"] = str(root)
    os.environ.setdefault("T2V_PUBLIC_BASE", local_base())
    os.environ.setdefault("T2V_T2I_BACKEND", "flux")
    pod_dir = str(Path(__file__).resolve().parent / "pod")
    if pod_dir not in sys.path:
        sys.path.insert(0, pod_dir)
    ensure_ffmpeg_on_path(root)
    t2v = importlib.import_module("t2v")
    patch(t2v, root)
    _t2v_module = t2v
    return t2v


def patch(t2v, root: Path, client: FalClient | None = None) -> None:
    """Swap every ComfyUI touch point of t2v for fal. Prompts, plan and job logic stay as they are."""
    fal = client or _client
    root = Path(root)
    t2v.WORKSPACE = root
    t2v.COMFY_INPUT = root / "ComfyUI" / "input"
    t2v.OUT_DIR = root / "out"
    t2v.JOBS_DIR = root / "jobs"
    t2v.FINISH_SH = root / "no-finish_video.sh"
    t2v.PUBLIC_BASE = os.environ.get("T2V_PUBLIC_BASE") or local_base()
    out_dir = root / "ComfyUI" / "output" / "fal"
    out_dir.mkdir(parents=True, exist_ok=True)

    # ETAs: fal turbo clips take ~1-2 min, stills ~10 s, finishing is a stream copy.
    t2v.EST_T2I_S = 12
    t2v.EST_I2I_S = 12
    t2v.EST_I2V_S = 90
    t2v.EST_PART_FINISH_S = 2
    t2v.EST_FINISH_S_PER_OUTPUT = 1
    t2v.EST_FINISH_S_MIN = 30

    def job() -> str | None:
        return t2v.current_job_id()

    def cancelled() -> bool:
        return t2v.is_canceled(job())

    def heartbeat() -> None:
        try:
            t2v.heartbeat_job()
        except Exception:
            pass

    t2v.comfy_ok = lambda: True
    t2v.comfy_queue = lambda: {"queue_running": [], "queue_pending": []}
    t2v.free_comfy_memory = lambda: None
    t2v.missing_system_tools = lambda: [] if shutil.which("ffmpeg") else ["ffmpeg"]
    t2v._probe_duration_s = probe_duration

    def _first_image(result: dict[str, Any]) -> str:
        images = result.get("images") or []
        if not images or not images[0].get("url"):
            raise RuntimeError("fal FLUX returned no image")
        return images[0]["url"]

    def generate_first_frame(prompt, prefix, seed, w, h, negative, dest, steps=None, free_before=True, free_after=True):
        t2v.log(f"  T2I backend=fal flux/dev  {w}x{h}")
        result = fal.run(FLUX_T2I, {
            "prompt": prompt,
            "image_size": {"width": int(w), "height": int(h)},
            "num_inference_steps": 28,
            "guidance_scale": 3.5,
            "seed": _seed(seed),
            "num_images": 1,
            "enable_safety_checker": False,
            "output_format": "png",
        }, should_cancel=cancelled, on_wait=heartbeat, timeout=600)
        raw = Path(dest).with_name(Path(dest).stem + "_fal_raw.png")
        fal.download(_first_image(result), raw)
        add_cost(job(), FLUX_T2I_PER_MP * int(w) * int(h) / 1e6)
        t2v.fit_first_frame(raw, Path(dest), sharpen=True, w=w, h=h)
        return "flux"

    def generate_flux_i2i(src, prompt, prefix, seed, w, h, negative, dest, denoise=None, steps=None, cfg=None,
                          free_before=False, free_after=False):
        strength = float(denoise if denoise is not None else t2v.FLUX_I2I_DENOISE)
        strength = max(0.3, min(0.95, strength))
        t2v.log(f"  Flux i2i (fal)  strength={strength:.2f}")
        result = fal.run(FLUX_I2I, {
            "image_url": data_uri(Path(src)),
            "prompt": prompt,
            "strength": strength,
            "num_inference_steps": 40,
            "guidance_scale": 3.5,
            "seed": _seed(seed),
            "num_images": 1,
            "enable_safety_checker": False,
            "output_format": "png",
        }, should_cancel=cancelled, on_wait=heartbeat, timeout=600)
        raw = Path(dest).with_name(Path(dest).stem + "_fal_raw.png")
        fal.download(_first_image(result), raw)
        add_cost(job(), FLUX_I2I_PER_MP * int(w) * int(h) / 1e6)
        t2v.fit_first_frame(raw, Path(dest), sharpen=True, w=w, h=h)

    def wf_i2v(start_name, prompt, prefix, seed, w, h, length, steps=None, negative=None):
        return {"_fal": "i2v", "start": start_name, "prompt": prompt, "prefix": prefix, "seed": seed}

    def wf_flf2v(start_name, end_name, prompt, prefix, seed, w, h, length, steps=None):
        return {"_fal": "flf2v", "start": start_name, "end": end_name, "prompt": prompt, "prefix": prefix, "seed": seed}

    pending: dict[str, dict[str, Any]] = {}
    pending_lock = threading.Lock()

    def submit_workflow(graph, prefix):
        if not isinstance(graph, dict) or "_fal" not in graph:
            raise RuntimeError("this ComfyUI workflow has no fal equivalent")
        token = f"fal:{prefix}:{time.time_ns()}"
        with pending_lock:
            pending[token] = graph
        return token

    def wait_workflow(pid, timeout=900):
        with pending_lock:
            graph = pending.pop(pid, None)
        if graph is None:
            raise RuntimeError(f"unknown fal workflow {pid}")
        payload = {
            "image_url": data_uri(t2v.COMFY_INPUT / graph["start"]),
            "prompt": graph["prompt"],
            "seed": _seed(graph["seed"]),
            "resolution": resolution(),
            "aspect_ratio": "auto",
            "enable_safety_checker": False,
            "video_quality": "high",
        }
        if graph["_fal"] == "flf2v":
            payload["end_image_url"] = data_uri(t2v.COMFY_INPUT / graph["end"])
        attempts = 0
        while True:
            try:
                result = fal.run(WAN_TURBO, payload, should_cancel=cancelled, on_wait=heartbeat, timeout=timeout)
                break
            except FalAuthError:
                raise
            except FalError:
                attempts += 1
                if attempts >= 2 or cancelled():
                    raise
                t2v.log("  fal clip failed, retrying once")
        url = ((result.get("video") or {}).get("url"))
        if not url:
            raise RuntimeError("fal Wan returned no video")
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(graph["prefix"])) + ".mp4"
        dest = out_dir / name
        fal.download(url, dest)
        m = re.search(r"_(?:clip|flf)(\d+)$", str(graph["prefix"]))
        if m and job():
            _clip_urls[(job(), int(m.group(1)))] = url
        add_cost(job(), WAN_TURBO_PRICE.get(resolution(), 0.10))
        return {"outputs": {"fal": {"videos": [{"filename": name, "subfolder": "fal", "type": "output"}]}},
                "status": {"completed": True, "status_str": "success"}}

    def _rife_part(job_id: str, clip_url: str, part_path: Path) -> bool:
        try:
            result = fal.run(RIFE, {"video_url": clip_url, "num_frames": 1, "use_calculated_fps": True},
                             timeout=600)
            url = ((result.get("video") or {}).get("url"))
            if not url:
                return False
            tmp = part_path.with_name(part_path.stem + ".rife.mp4")
            fal.download(url, tmp)
            tmp.replace(part_path)
            add_cost(job_id, RIFE_PER_CLIP_EST)
            return True
        except Exception as exc:
            t2v.log(f"  RIFE skipped for {part_path.name}: {exc}")
            return False

    def finish_video(src, dest, style="vivid", on_progress=None):
        src, dest = Path(src), Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        jid = job() or dest.parent.name
        if re.match(r"^part-\d+\.mp4$", dest.name):
            # Preview part: publish the raw clip now; RIFE (32 fps) replaces it in the background.
            shutil.copy2(src, dest)
            clip_url = _clip_urls.pop((jid, int(dest.stem.split("-")[1])), None)
            if clip_url and rife_enabled():
                fut = _rife_pool.submit(_rife_part, jid, clip_url, dest)
                with _rife_lock:
                    _rife_jobs.setdefault(jid, []).append(fut)
            return dest
        # Final: wait for the 32 fps parts, then stitch them (stream copy).
        with _rife_lock:
            futures = _rife_jobs.pop(jid, [])
        deadline = time.monotonic() + 600
        for fut in futures:
            while not fut.done() and time.monotonic() < deadline:
                if cancelled():
                    raise t2v.JobCanceled(jid)
                heartbeat()
                if on_progress:
                    try:
                        on_progress(0.5, 0, 0)
                    except Exception:
                        pass
                time.sleep(1.0)
        work = dest.parent
        clips = sorted(work.glob("clip*_raw.mp4"), key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
        parts = [work / f"part-{i}.mp4" for i in range(1, len(clips) + 1)]
        # Only stitch the parts when every RIFE replacement finished. Otherwise keep the
        # even-fps assembly already in src; mixed 16 fps and 32 fps parts do not stream-copy.
        if rife_parts_ready(futures) and clips and all(p.is_file() for p in parts):
            concat_copy(parts, dest)
        else:
            shutil.copy2(src, dest)
        return dest

    def soft_ending(video, secs=None):
        mp = t2v._mp
        secs = float(secs if secs is not None else getattr(mp, "SOFT_END_S", 1.0))
        video = Path(video)
        d = probe_duration(video)
        if d <= 0:
            return False
        tmp = video.with_name(video.stem + "_fade.mp4")
        r = subprocess.run([ffmpeg_exe(), "-y", "-loglevel", "error", "-i", str(video),
                            "-vf", f"fade=t=out:st={max(0.0, d - secs):.3f}:d={secs}",
                            "-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                            "-threads", "2", "-an", str(tmp)], capture_output=True, text=True)
        if r.returncode != 0 or not tmp.is_file():
            return False
        tmp.replace(video)
        return True

    original_status = t2v.status_payload

    def status_payload(job_rec: dict) -> dict:
        payload = original_status(job_rec)
        payload["backend"] = "fal"
        payload["falCostUsd"] = job_cost(job_rec.get("id"))
        return payload

    def run_rebuild(job_rec: dict) -> dict:
        import rebuild  # studio-server/rebuild.py: «Разбор → Сборка»

        return rebuild.run_job(t2v, fal, job_rec, ffmpeg=ffmpeg_exe())

    t2v.REBUILD_RUNNER = run_rebuild
    t2v.generate_first_frame = generate_first_frame
    t2v.generate_flux_i2i = generate_flux_i2i
    t2v.wf_i2v = wf_i2v
    t2v.wf_flf2v = wf_flf2v
    t2v.submit_workflow = submit_workflow
    t2v.wait_workflow = wait_workflow
    t2v.finish_video = finish_video
    t2v.status_payload = status_payload
    if getattr(t2v, "_mp", None) is not None:
        t2v._mp.soft_ending = soft_ending


def running() -> bool:
    return _server_started.is_set()


def prune(root: Path, keep_days: float | None = None) -> int:
    """Drop local job folders older than FAL_KEEP_DAYS (default 3). Finished videos are already in storage."""
    days = float(keep_days if keep_days is not None else (_env("FAL_KEEP_DAYS", "3") or 3))
    cutoff = time.time() - days * 86400
    removed = 0
    for folder in (root / "out", root / "jobs", root / "ComfyUI" / "input", root / "ComfyUI" / "output" / "fal"):
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            try:
                if item.stat().st_mtime < cutoff:
                    shutil.rmtree(item) if item.is_dir() else item.unlink()
                    removed += 1
            except OSError:
                continue
    return removed


def start_server() -> bool:
    """Start the patched t2v API on 127.0.0.1 in a daemon thread. Idempotent."""
    if not enabled():
        return False
    with _server_lock:
        if _server_started.is_set():
            return True
        t2v = load_t2v()
        ready = threading.Event()

        def serve() -> None:
            from http.server import ThreadingHTTPServer

            t2v.OUT_DIR.mkdir(parents=True, exist_ok=True)
            t2v.JOBS_DIR.mkdir(parents=True, exist_ok=True)
            try:
                prune(t2v.WORKSPACE)
            except Exception:
                pass
            try:
                t2v.reload_jobs_on_start()
            except Exception:
                pass
            httpd = ThreadingHTTPServer(("127.0.0.1", port()), t2v.Handler)
            httpd.daemon_threads = True
            ready.set()
            httpd.serve_forever()

        threading.Thread(target=serve, name="fal-t2v-api", daemon=True).start()
        if not ready.wait(10):
            return False
        _server_started.set()
        return True
