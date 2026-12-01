"""FastAPI app: static single-page UI + a small JSON job API.

    uvicorn webapp.main:app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations


import hmac
import json
import logging
import os
import threading
from typing import Literal
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import WEBAPP_DIR, get_settings
from .shared_manager import SharedJobManager, create_job_manager
from .manifest import ManifestError, default_manifest, load_and_normalize, to_director_manifest
from .planner import plan_video
from .wan_chat import prepare_wan_job
from .vast import VastClient, VastError, check_config

log = logging.getLogger("video-pipeline")

app = FastAPI(title="video-pipeline", version=__version__)
jobs = create_job_manager()
STATIC = WEBAPP_DIR / "static"


class JobRequest(BaseModel):
    manifest: str = Field(..., description="JSON or YAML manifest, or a plain-text prompt")
    backend: str = Field("preview", description="preview | vast")
    automatic: bool = False


class RenovationRequest(BaseModel):
    brief: str = Field(max_length=2500)
    duration: int
    frames: list[str] = Field(min_length=7, max_length=7)


class FixedCameraRequest(BaseModel):
    brief: str = Field(max_length=2500)
    actions: list[str] = Field(min_length=4, max_length=4)
    frames: list[str] = Field(min_length=5, max_length=5)
    width: Literal[1080, 2160] | None = None


class UpscaleRequest(BaseModel):
    width: Literal[1080, 2160] = 1080
    fps: Literal[30, 60] = 30


class ManifestRequest(BaseModel):
    manifest: str


@app.exception_handler(ManifestError)
async def _manifest_error(_, exc: ManifestError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(VastError)
async def _vast_error(_, exc: VastError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


def _destroy_orphans(reason: str, *, force: bool = False) -> list[int]:
    """Destroy video-pipeline-* Vast instances.

    In normal mode, every instance that no running job owns is destroyed (startup orphan cleanup).
    In VAST_KEEP_INSTANCE mode, startup cleanup is skipped so the warm GPU stays up; pass force=True
    (the admin cleanup endpoint) to destroy kept instances on demand, including one a job still owns.
    """
    s = get_settings()
    if not s.vast_key_ok():
        return []
    if s.vast_keep_instance and not force:
        return []
    active = {f"video-pipeline-{j['id']}" for j in jobs.list() if j.get("state") in ("queued", "running")}
    gone = []
    c = VastClient(s.vast_api_key, s.vast_api_base)
    for inst in c.list_instances():
        label = str(inst.get("label") or "")
        if not label.startswith("video-pipeline-"):
            continue
        if not force and label in active:
            continue
        c.destroy(int(inst["id"]))
        gone.append(int(inst["id"]))
        job_id = label.removeprefix("video-pipeline-")
        if job_id.isalnum() and job_id != "keep":
            if force:
                msg = f"Vast instance {inst['id']} was destroyed via /api/vast/cleanup."
            else:
                msg = (
                    "The web server restarted while this GPU job was running (Render free plan sleep/redeploy), "
                    f"so the job was lost. Its Vast instance {inst['id']} was destroyed to stop billing. "
                    "Start the job again."
                )
            jobs.add_lost(job_id, msg)
        log.warning("destroyed orphan Vast instance %s (%s, %s)", inst["id"], label, reason)
    return gone


@app.on_event("shutdown")
def stop_shared_worker():
    if isinstance(jobs, SharedJobManager):
        jobs.stop()


@app.on_event("startup")
def _startup_cleanup() -> None:
    if isinstance(jobs, SharedJobManager):
        jobs.start()
        return
    # A restart/redeploy kills running jobs, so any video-pipeline-* instance now is an orphan that costs money.
    def run():
        try:
            _destroy_orphans("startup")
        except Exception as e:  # pragma: no cover - never block startup on the Vast API
            log.warning("orphan cleanup failed: %s", e)
    threading.Thread(target=run, daemon=True).start()


def _admin(token: str | None) -> bool:
    want = get_settings().admin_token
    return bool(want and token and hmac.compare_digest(want, token))


@app.get("/api/vast/status")
def api_vast_status(x_admin_token: str | None = Header(None)):
    """Rented video-pipeline GPUs right now (public), plus account credit (only with X-Admin-Token)."""
    s = get_settings()
    if not s.vast_key_ok():
        return {"configured": False, "instances": []}
    c = VastClient(s.vast_api_key, s.vast_api_base)
    every = c.list_instances()
    insts = [{"id": i.get("id"), "label": i.get("label"), "status": i.get("actual_status"),
              "gpu": i.get("gpu_name"), "dph_total": i.get("dph_total")}
             for i in every if str(i.get("label") or "").startswith("video-pipeline-")]
    out = {"configured": True, "instances": insts}
    if _admin(x_admin_token):
        out["all_instances_count"] = len(every)
        out["credit_usd"] = c.credit()
    return out


@app.post("/api/vast/cleanup")
def api_vast_cleanup(x_admin_token: str | None = Header(None)):
    if not _admin(x_admin_token):
        raise HTTPException(403, "X-Admin-Token required")
    return {"destroyed": _destroy_orphans("manual cleanup", force=True)}


@app.get("/api/health")
@app.get("/healthz")
def healthz():
    return {"status": "ok", "version": __version__}


@app.head("/healthz")
def healthz_head():
    return Response(status_code=200)


@app.head("/")
def index_head():
    return Response(status_code=200)


def seedvr_enabled(settings):
    return (os.environ.get("COMFY_SEEDVR2_ENABLED") == "1"
            and isinstance(jobs, SharedJobManager)
            and (settings.comfy_url_ok() or settings.vast_key_ok()))


def fixed_seedvr_max_width():
    return 1080 if os.environ.get("SEEDVR_MAX_WIDTH") == "1080" else 2160


@app.get("/api/config")
def api_config():
    s = get_settings()
    vast_err = check_config(s)
    return {
        "seedvr": seedvr_enabled(s),
        "fixed_seedvr_max_width": fixed_seedvr_max_width(),
        "backends": {
            "preview": {"available": True, "description": "CPU storyboard render (ffmpeg), no keys needed"},
            "vast": {
                "available": vast_err is None,
                "mode": (
                    "existing COMFYUI_URL" if s.comfy_url_ok()
                    else "reuse a kept Vast.ai GPU" if s.vast_keep_instance
                    else "rent a Vast.ai GPU"
                ),
                "keep_instance": s.vast_keep_instance,
                "scene_chain": s.vast_scene_chain,
                "reason": vast_err,
            },
        },
        "version": __version__,
    }


@app.get("/api/default-manifest")
def api_default_manifest():
    return default_manifest()


@app.post("/api/validate")
def api_validate(req: ManifestRequest):
    m = load_and_normalize(req.manifest)
    return {"ok": True, "total_s": m["brief"]["length_s"], "scenes": len(m["scenes"]), "manifest": m}


@app.post("/api/video-plan")
def api_video_plan(req: ManifestRequest):
    if len(req.manifest) > 12000:
        raise HTTPException(400, "Keep the video brief under 12,000 characters.")
    plan, method = plan_video(req.manifest)
    return {"plan": plan, "method": method}


@app.post("/api/director-manifest")
def api_director_manifest(req: ManifestRequest):
    """Export the same brief as a manifest for the upstream `video-director` skill."""
    return to_director_manifest(load_and_normalize(req.manifest))


@app.post("/api/jobs", status_code=202)
def api_create_job(req: JobRequest):
    job = jobs.create(req.manifest, req.backend.lower(), automatic=req.automatic)
    return job.public()


@app.post("/api/renovation-jobs", status_code=202)
def api_create_renovation_job(req: RenovationRequest):
    return jobs.create_renovation(req.brief, req.duration, req.frames).public()


@app.post("/api/fixed-camera-jobs", status_code=202)
def api_create_fixed_camera_job(req: FixedCameraRequest):
    if not isinstance(jobs, SharedJobManager):
        raise HTTPException(503, "Fixed-camera jobs require the shared video worker.")
    if req.width and not seedvr_enabled(get_settings()):
        raise HTTPException(503, "SeedVR2 requires a provisioned ComfyUI worker.")
    if req.width and req.width > fixed_seedvr_max_width():
        raise HTTPException(400, "The configured SeedVR2 worker currently supports Full HD.")
    return jobs.create_fixed_camera(req.brief, req.actions, req.frames, req.width).public()


@app.post("/api/jobs/{job_id}/upscale", status_code=202)
def api_upscale_job(job_id: str, req: UpscaleRequest):
    if not seedvr_enabled(get_settings()):
        raise HTTPException(503, "SeedVR2 requires a provisioned ComfyUI worker.")
    if req.width > fixed_seedvr_max_width():
        raise HTTPException(400, "The configured SeedVR2 worker currently supports Full HD.")
    return jobs.create_upscale(job_id, req.width, req.fps).public()


@app.get("/api/jobs")
def api_list_jobs():
    return jobs.list()


class DeleteVideosRequest(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=1000)


@app.post("/api/library/delete")
def api_delete_videos(req: DeleteVideosRequest, x_video_library_token: str | None = Header(None)):
    token = os.environ.get("VIDEO_LIBRARY_TOKEN")
    if not token or not x_video_library_token or not hmac.compare_digest(token.encode(), x_video_library_token.encode()):
        raise HTTPException(403, "Требуется ключ владельца библиотеки.")
    if not isinstance(jobs, SharedJobManager):
        raise HTTPException(503, "Хранилище роликов недоступно.")
    if any(not (value.isascii() and value.isalnum() and len(value) <= 64) for value in req.ids):
        raise HTTPException(400, "Недопустимый ID ролика.")
    return jobs.delete_completed_videos(req.ids)


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str):
    job = jobs.get(job_id) if job_id.isalnum() else None
    if not job:
        raise HTTPException(404, "Unknown job")
    return job.public()


@app.post("/api/jobs/{job_id}/cancel")
def api_cancel(job_id: str):
    if not job_id.isalnum() or not jobs.cancel(job_id):
        raise HTTPException(409, "Job is not running")
    return {"ok": True}


@app.get("/api/jobs/{job_id}/video")
def api_video(job_id: str, download: int = 0):
    if job_id.isalnum() and isinstance(jobs, SharedJobManager):
        url = jobs.video_url(job_id, bool(download))
        if not url:
            raise HTTPException(404, "No video for this job (yet)")
        return RedirectResponse(url, headers={"Cache-Control": "private, no-store"})
    p = jobs.video_path(job_id) if job_id.isalnum() else None
    if not p:
        raise HTTPException(404, "No video for this job (yet)")
    if download:
        return FileResponse(p, media_type="video/mp4", filename=f"video-pipeline-{job_id}.mp4")
    return FileResponse(p, media_type="video/mp4")  # inline, Range-capable for the <video> element


class WanChatRequest(BaseModel):
    prompt: str = Field(max_length=2500)
    frames: list[str] = Field(min_length=2, max_length=9)
    actions: list[str] = Field(default_factory=list, max_length=8)
    music: bool = True


@app.post("/api/chat/wan", status_code=202)
def api_create_wan_chat_job(req: WanChatRequest):
    if not isinstance(jobs, SharedJobManager):
        raise HTTPException(503, "Wan requires the shared render worker.")
    try:
        manifest, frames = prepare_wan_job(req.prompt, req.frames, req.actions, req.music)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    job = jobs._create(manifest, "wan", frames)
    return job.public()


@app.get("/")
def index():
    return FileResponse(WEBAPP_DIR / "chat.html", headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
