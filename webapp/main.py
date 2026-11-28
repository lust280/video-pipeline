"""FastAPI app: static single-page UI + a small JSON job API.

    uvicorn webapp.main:app --host 0.0.0.0 --port $PORT
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .config import WEBAPP_DIR, get_settings
from .jobs import JobManager
from .manifest import ManifestError, default_manifest, load_and_normalize, to_director_manifest
from .vast import VastError, check_config

app = FastAPI(title="video-pipeline", version=__version__)
jobs = JobManager()
STATIC = WEBAPP_DIR / "static"


class JobRequest(BaseModel):
    manifest: str = Field(..., description="JSON or YAML manifest, or a plain-text prompt")
    backend: str = Field("preview", description="preview | vast")


class ManifestRequest(BaseModel):
    manifest: str


@app.exception_handler(ManifestError)
async def _manifest_error(_, exc: ManifestError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.exception_handler(VastError)
async def _vast_error(_, exc: VastError):
    return JSONResponse({"detail": str(exc)}, status_code=400)


@app.get("/healthz")
def healthz():
    return {"status": "ok", "version": __version__}


@app.head("/healthz")
def healthz_head():
    return Response(status_code=200)


@app.head("/")
def index_head():
    return Response(status_code=200)


@app.get("/api/config")
def api_config():
    s = get_settings()
    vast_err = check_config(s)
    return {
        "backends": {
            "preview": {"available": True, "description": "CPU storyboard render (ffmpeg), no keys needed"},
            "vast": {
                "available": vast_err is None,
                "mode": "existing COMFYUI_URL" if s.comfy_url_ok() else "rent a Vast.ai GPU",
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


@app.post("/api/director-manifest")
def api_director_manifest(req: ManifestRequest):
    """Export the same brief as a manifest for the upstream `video-director` skill."""
    return to_director_manifest(load_and_normalize(req.manifest))


@app.post("/api/jobs", status_code=202)
def api_create_job(req: JobRequest):
    job = jobs.create(req.manifest, req.backend.lower())
    return job.public()


@app.get("/api/jobs")
def api_list_jobs():
    return jobs.list()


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
    p = jobs.video_path(job_id) if job_id.isalnum() else None
    if not p:
        raise HTTPException(404, "No video for this job (yet)")
    if download:
        return FileResponse(p, media_type="video/mp4", filename=f"video-pipeline-{job_id}.mp4")
    return FileResponse(p, media_type="video/mp4")  # inline, Range-capable for the <video> element


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
