"""Finished videos on the backend's own persistent disk.

Set MEDIA_DIR to a persistent mount (for example a Render disk at /var/data/media).
When a job is done the backend copies the final video, every scene part, the first
frame and the poster from the GPU pod into MEDIA_DIR/<job_id>/ and serves them from
there. The pod (or the RunPod S3 API) is only a fallback, so users can watch their
videos while the GPU sleeps, and the disk doubles as a backup.

With MEDIA_DIR unset everything behaves as before (media proxied from the pod).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Awaitable, Callable

import httpx

log = logging.getLogger("media_store")

JOB_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
MAX_PARTS = 48
MIN_FREE_BYTES = 200 * 1024 * 1024

# kind requested by /api/media -> (file on our disk, path on the pod API)
FIXED = {
    "video": ("final.mp4", "video.mp4"),
    "download": ("final.mp4", "download.mp4"),
    "poster": ("poster.jpg", "poster.jpg"),
    "image": ("first_frame.png", "image.png"),
}
CONTENT_TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".png": "image/png"}


def media_dir() -> Path | None:
    raw = os.environ.get("MEDIA_DIR", "").strip()
    return Path(raw) if raw else None


def enabled() -> bool:
    return media_dir() is not None


def job_dir(job_id: str) -> Path | None:
    root = media_dir()
    if not root or not JOB_ID_RE.match(job_id or "") or job_id in {".", ".."}:
        return None
    return root / job_id


def local_file(job_id: str, kind: str) -> Path | None:
    """Path of a stored file for /api/media kinds ('video', 'poster', ...) or 'part-N'."""
    folder = job_dir(job_id)
    if not folder:
        return None
    if kind in FIXED:
        name = FIXED[kind][0]
    elif re.fullmatch(r"part-[1-9][0-9]?", kind):
        name = kind + ".mp4"
    else:
        return None
    path = folder / name
    return path if path.is_file() and path.stat().st_size > 0 else None


def content_type(path: Path) -> str:
    return CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def manifest(job_id: str) -> dict | None:
    folder = job_dir(job_id)
    if not folder:
        return None
    try:
        return json.loads((folder / "manifest.json").read_text())
    except (OSError, ValueError):
        return None


def remove(job_id: str) -> None:
    folder = job_dir(job_id)
    if folder and folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)


def usage() -> dict:
    root = media_dir()
    if not root:
        return {"enabled": False}
    root.mkdir(parents=True, exist_ok=True)
    total, used, free = shutil.disk_usage(root)
    jobs = [p for p in root.iterdir() if (p / "manifest.json").is_file()]
    return {"enabled": True, "jobs": len(jobs), "totalBytes": total, "usedBytes": used, "freeBytes": free}


UrlFor = Callable[[str], Awaitable[str | None]]


async def _download(client: httpx.AsyncClient, url: str, dest: Path) -> bool:
    tmp = dest.with_name(dest.name + ".part")
    async with client.stream("GET", url) as res:
        if res.status_code == 404:
            return False
        res.raise_for_status()
        expected = int(res.headers.get("content-length") or 0)
        free = shutil.disk_usage(dest.parent).free
        if free - expected < MIN_FREE_BYTES:
            raise OSError(f"disk almost full ({free} bytes free)")
        size = 0
        with tmp.open("wb") as fh:
            async for chunk in res.aiter_bytes(1024 * 1024):
                fh.write(chunk)
                size += len(chunk)
    if expected and size != expected:
        tmp.unlink(missing_ok=True)
        raise OSError(f"short download {size}/{expected}")
    if size == 0:
        tmp.unlink(missing_ok=True)
        return False
    os.replace(tmp, dest)
    return True


async def archive_job(
    job_id: str,
    url_for: UrlFor,
    *,
    parts: int | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict | None:
    """Copy a finished job's media to MEDIA_DIR. Idempotent; returns the manifest or None.

    url_for(pod_path) returns a full URL for a pod path like '/media/<id>/video.mp4',
    or None when the pod is unreachable.
    """
    folder = job_dir(job_id)
    if not folder:
        return None
    done = manifest(job_id)
    if done and done.get("complete"):
        return done
    folder.mkdir(parents=True, exist_ok=True)
    files: dict[str, int] = {}
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=True, transport=transport) as client:
        seen = set()
        for kind, (name, pod_name) in FIXED.items():
            if name in seen:
                continue
            seen.add(name)
            dest = folder / name
            if not dest.is_file():
                url = await url_for(f"/media/{job_id}/{pod_name}")
                if not url:
                    return None
                if not await _download(client, url, dest):
                    if name == "final.mp4":
                        return None  # nothing to keep yet
                    continue
            files[name] = dest.stat().st_size
        limit = min(parts or MAX_PARTS, MAX_PARTS)
        count = 0
        for number in range(1, limit + 1):
            dest = folder / f"part-{number}.mp4"
            if not dest.is_file():
                url = await url_for(f"/media/{job_id}/part-{number}.mp4")
                if not url:
                    return None
                if not await _download(client, url, dest):
                    break
            files[dest.name] = dest.stat().st_size
            count = number
    data = {
        "id": job_id,
        "complete": True,
        "parts": count,
        "files": files,
        "bytes": sum(files.values()),
        "savedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    tmp = folder / "manifest.json.part"
    tmp.write_text(json.dumps(data))
    os.replace(tmp, folder / "manifest.json")
    return data


class Archiver:
    """Runs archive_job in the background, one task per job."""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}

    def schedule(self, job_id: str, url_for: UrlFor, *, parts: int | None = None,
                 on_done: Callable[[str, dict], None] | None = None) -> None:
        if not enabled() or job_id in self._tasks or (manifest(job_id) or {}).get("complete"):
            return

        async def run() -> None:
            try:
                result = await archive_job(job_id, url_for, parts=parts)
                if result and on_done:
                    on_done(job_id, result)
            except Exception as exc:  # keep serving from the pod; retry on next status/video call
                log.warning("archive %s failed: %s", job_id, exc)
            finally:
                self._tasks.pop(job_id, None)

        self._tasks[job_id] = asyncio.ensure_future(run())

    async def wait(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)


archiver = Archiver()
