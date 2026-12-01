"""Video Studio media storage: the only owner of the persistent disk.

Kept separate from the API so the API (no disk) gets zero-downtime deploys; this service is
redeployed rarely. Reachable only on Render's private network.

Env:
  STORAGE_DIR    disk mount (default /var/data/media)
  STORAGE_TOKEN  shared secret; every call except /health needs "Authorization: Bearer <token>"
  MIN_FREE_MB    refuse uploads that would leave less than this free (default 200)

Layout: <STORAGE_DIR>/<job_id>/<name>, e.g. final.mp4, part-3.mp4, poster.jpg, manifest.json.
"""

from __future__ import annotations

import hmac
import os
import re
import shutil
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".png": "image/png", ".json": "application/json"}

app = FastAPI(title="Video Studio storage", docs_url=None, redoc_url=None, openapi_url=None)


def root() -> Path:
    path = Path(os.environ.get("STORAGE_DIR", "/var/data/media"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def min_free() -> int:
    try:
        return int(float(os.environ.get("MIN_FREE_MB", "200")) * 1024 * 1024)
    except ValueError:
        return 200 * 1024 * 1024


def auth(request: Request) -> None:
    token = os.environ.get("STORAGE_TOKEN", "")
    given = request.headers.get("authorization", "")
    if not token or not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


def safe(*parts: str) -> Path:
    for part in parts:
        if not NAME_RE.match(part or "") or part in {".", ".."} or ".." in part:
            raise HTTPException(status_code=400, detail="bad name")
    return root().joinpath(*parts)


def job_listing(folder: Path) -> dict:
    files = {f.name: f.stat().st_size for f in sorted(folder.iterdir()) if f.is_file() and not f.name.endswith(".part")}
    return {"id": folder.name, "files": files, "bytes": sum(files.values()), "complete": "manifest.json" in files}


@app.get("/health")
def health() -> dict:
    total, used, free = shutil.disk_usage(root())
    return {"ok": True, "freeBytes": free}


@app.get("/usage", dependencies=[Depends(auth)])
def usage() -> dict:
    base = root()
    total, used, free = shutil.disk_usage(base)
    jobs = [job_listing(p) for p in base.iterdir() if p.is_dir()]
    return {
        "jobs": sum(1 for j in jobs if j["complete"]),
        "mediaBytes": sum(j["bytes"] for j in jobs),
        "diskTotalBytes": total, "diskUsedBytes": used, "diskFreeBytes": free,
    }


@app.get("/jobs", dependencies=[Depends(auth)])
def jobs() -> dict:
    base = root()
    return {"jobs": sorted((job_listing(p) for p in base.iterdir() if p.is_dir()), key=lambda j: j["id"])}


@app.get("/files/{job_id}", dependencies=[Depends(auth)])
def list_job(job_id: str) -> dict:
    folder = safe(job_id)
    if not folder.is_dir():
        raise HTTPException(status_code=404, detail="not found")
    return job_listing(folder)


@app.api_route("/files/{job_id}/{name}", methods=["GET", "HEAD"], dependencies=[Depends(auth)])
def get_file(job_id: str, name: str) -> Response:
    path = safe(job_id, name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    # FileResponse answers Range requests with 206 + Content-Range (video seeking).
    return FileResponse(path, media_type=TYPES.get(path.suffix.lower(), "application/octet-stream"))


@app.put("/files/{job_id}/{name}", dependencies=[Depends(auth)])
async def put_file(job_id: str, name: str, request: Request) -> JSONResponse:
    path = safe(job_id, name)
    expected = int(request.headers.get("content-length") or 0)
    path.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(path.parent).free - expected < min_free():
        raise HTTPException(status_code=507, detail="disk almost full")
    tmp = path.with_name(path.name + ".part")
    size = 0
    try:
        with tmp.open("wb") as fh:
            async for chunk in request.stream():
                fh.write(chunk)
                size += len(chunk)
        if expected and size != expected:
            raise HTTPException(status_code=400, detail=f"short upload {size}/{expected}")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return JSONResponse({"name": name, "bytes": size}, status_code=201)


@app.delete("/files/{job_id}", dependencies=[Depends(auth)])
def delete_job(job_id: str) -> Response:
    folder = safe(job_id)
    if folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)
    return Response(status_code=204)
