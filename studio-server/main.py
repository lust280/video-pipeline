"""Video Studio auth, credits and pod-API proxy.

Serves the existing frontend and exposes /auth/* and /api/* on the same origin
so Google OAuth can use https://video.klarraumapp.com/auth/google/callback.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import time
import math
import os
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from costs import (
    TERMINAL_STATES,
    avg_cost_per_5s,
    compute_gpu_cost,
    estimate_revenue,
    gpu_seconds_from_status,
    summarize_days,
)
from assets import parse_asset
import fal_backend
import media_store
import rebuild
from media_store import archiver
from gpu_wake import GpuError, enabled as gpu_autosleep_enabled, gpu, media_key, presign_get, rebase_pod_url
from planner import TEMPLATES, create_plan, generation_seconds

import httpx
import psycopg
from psycopg.types.json import Json
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

POD_API_BASE = os.environ.get("POD_API_BASE", "https://4x64rlqm554zsm-19123.proxy.runpod.net").rstrip("/")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://video.klarraumapp.com").rstrip("/")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
GPU_COST_PER_HOUR = float(os.environ.get("GPU_COST_PER_HOUR", "0.89"))
OWNER_DIR = Path(__file__).resolve().parent
COOKIE_NAME = "vs_session"
COOKIE_MAX_AGE = 60 * 60 * 24 * 30
FRONTEND_DIR = Path(os.environ.get("FRONTEND_DIR") or (Path(__file__).resolve().parent.parent / "frontend")).resolve()

STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
CREDIT_PACKS = {
    "start": {"credits": 20, "amount": 999, "currency": "usd", "name": "Start · 20 кредитов", "env": "STRIPE_PRICE_START"},
    "creator": {"credits": 100, "amount": 4999, "currency": "usd", "name": "Creator · 100 кредитов", "env": "STRIPE_PRICE_CREATOR"},
    "studio": {"credits": 250, "amount": 9999, "currency": "usd", "name": "Studio · 250 кредитов", "env": "STRIPE_PRICE_STUDIO"},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id BIGSERIAL PRIMARY KEY,
    google_id TEXT NOT NULL UNIQUE,
    email TEXT,
    name TEXT,
    picture TEXT,
    credits INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    prompt TEXT,
    seconds INTEGER,
    mode TEXT,
    state TEXT NOT NULL DEFAULT 'queued',
    message TEXT,
    url TEXT,
    download_url TEXT,
    poster TEXT,
    image_url TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS videos_user_id_created_at_idx ON videos (user_id, created_at DESC);
CREATE TABLE IF NOT EXISTS assets (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    content_type TEXT NOT NULL,
    data BYTEA NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS assets_user_id_created_at_idx ON assets (user_id, created_at DESC);
CREATE TABLE IF NOT EXISTS workspaces (
    user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    chats JSONB NOT NULL DEFAULT '[]'::jsonb,
    drafts JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS credit_ledger (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    delta INTEGER NOT NULL,
    reason TEXT NOT NULL,
    stripe_session_id TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

VIDEO_COST_MIGRATIONS = """
ALTER TABLE videos ADD COLUMN IF NOT EXISTS started_at TIMESTAMPTZ;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS ended_at TIMESTAMPTZ;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS gpu_seconds DOUBLE PRECISION;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS credits_charged INTEGER NOT NULL DEFAULT 0;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS compute_cost NUMERIC(12, 6);
ALTER TABLE videos ADD COLUMN IF NOT EXISTS revenue NUMERIC(12, 6);
ALTER TABLE videos ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS archived_bytes BIGINT;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS r2_at TIMESTAMPTZ;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS r2_parts INTEGER;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS r2_bytes BIGINT;
ALTER TABLE videos ADD COLUMN IF NOT EXISTS source_id TEXT;
"""


def credit_cost(seconds: int) -> int:
    # Same formula for video and transform: 1 credit per started 5 seconds.
    return max(1, math.ceil(max(5, int(seconds or 5)) / 5))


def stripe_livemode_allowed(livemode: Any, secret_key: str) -> bool:
    """Match the Stripe key to the event. Test keys only see livemode false."""
    key = secret_key or ""
    if key.startswith(("sk_test_", "rk_test_")):
        return livemode is False
    if key.startswith(("sk_live_", "rk_live_")):
        return livemode is True
    return livemode is True


def session_id_suffix(session_id: str | None, length: int = 8) -> str:
    text = str(session_id or "").strip()
    if len(text) <= length:
        return text
    return text[-length:]


def payment_from_ledger(
    created_at: Any,
    delta: Any,
    reason: str | None,
    stripe_session_id: str | None,
    packs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """One paid credit purchase. Welcome grants and generation debits are not payments."""
    text = str(reason or "").strip()
    if not text.startswith("stripe:"):
        return None
    session_id = str(stripe_session_id or "").strip()
    if not session_id:
        return None
    try:
        credits = int(delta)
    except (TypeError, ValueError):
        return None
    if credits <= 0:
        return None
    pack_id = text.split(":", 1)[1].strip()
    pack = (packs if packs is not None else CREDIT_PACKS).get(pack_id) or {}
    when = created_at
    if isinstance(when, datetime):
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        date = when.isoformat()
    else:
        date = str(when) if when else None
    amount = pack.get("amount")
    return {
        "date": date,
        "pack": pack.get("name") or pack_id or "Пакет",
        "credits": credits,
        "amount": int(amount) if amount is not None else None,
        "currency": pack.get("currency") or "usd",
        "sessionSuffix": session_id_suffix(session_id),
    }


def payments_from_ledger(rows: list[tuple]) -> list[dict[str, Any]]:
    items = []
    for row in rows:
        item = payment_from_ledger(row[0], row[1], row[2], row[3])
        if item:
            items.append(item)
    items.sort(key=lambda item: item.get("date") or "", reverse=True)
    return items


def parse_free_emails(raw: str | None = None) -> set[str]:
    text = os.environ.get("FREE_EMAILS", "") if raw is None else raw
    return {part.strip().lower() for part in str(text).split(",") if part.strip()}


def is_free_email(email: str | None, emails: set[str] | None = None) -> bool:
    if not email:
        return False
    allowed = parse_free_emails() if emails is None else emails
    return email.strip().lower() in allowed


def require_config() -> None:
    missing = [name for name, value in {
        "DATABASE_URL": DATABASE_URL,
        "GOOGLE_CLIENT_ID": GOOGLE_CLIENT_ID,
        "GOOGLE_CLIENT_SECRET": GOOGLE_CLIENT_SECRET,
        "SESSION_SECRET": SESSION_SECRET,
    }.items() if not value]
    if missing:
        raise RuntimeError("Missing required environment variables: " + ", ".join(missing))


def signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(SESSION_SECRET, salt="video-studio-session")


def connect(*, transactional: bool = False):
    return psycopg.connect(DATABASE_URL, autocommit=not transactional)


def ensure_schema() -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)
            cur.execute(VIDEO_COST_MIGRATIONS)
            from mcp_auth import SCHEMA as MCP_SCHEMA
            cur.execute(MCP_SCHEMA)
            from shop import SCHEMA as SHOP_SCHEMA
            cur.execute(SHOP_SCHEMA)


def _cookie_flags() -> dict[str, Any]:
    return {
        "path": "/",
        "httponly": True,
        "secure": PUBLIC_BASE_URL.startswith("https://"),
        "samesite": "lax",
    }


def _clear_cookie(response: Response, name: str) -> None:
    # Secure, HttpOnly, and SameSite must match the cookie that was set, or the browser keeps it.
    response.delete_cookie(name, **_cookie_flags())


def set_session(response: Response, user_id: int) -> None:
    token = signer().dumps({"uid": user_id})
    response.set_cookie(COOKIE_NAME, token, max_age=COOKIE_MAX_AGE, **_cookie_flags())


def current_user_id(request: Request) -> int | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    try:
        data = signer().loads(token, max_age=COOKIE_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    uid = data.get("uid")
    return int(uid) if uid else None


def require_user(request: Request) -> int:
    uid = current_user_id(request)
    if not uid:
        raise HTTPException(status_code=401, detail="Войди через Google, чтобы продолжить.")
    return uid


def require_owner(request: Request) -> dict[str, Any]:
    uid = require_user(request)
    user = fetch_user(uid)
    if not user or not is_free_email(user.get("email")):
        raise HTTPException(status_code=403, detail="Недостаточно прав.")
    return user


def _generate_block(uid: int, seconds: int) -> JSONResponse | None:
    """402 when this account cannot pay for a clip. Does not debit.

    Wake and generate both call this before starting the GPU. The debit still happens
    under the row lock once the pod can accept the job.
    """
    user = fetch_user(uid)
    if not user:
        raise HTTPException(status_code=401, detail="Войди через Google, чтобы продолжить.")
    cost = credit_cost(seconds)
    credits = int(user["credits"] or 0)
    if is_free_email(user.get("email")) or credits >= cost:
        return None
    return JSONResponse(
        status_code=402,
        content={
            "message": f"Не хватает кредитов: нужно {cost}, сейчас {credits}.",
            "credits": credits,
            "requiredCredits": cost,
        },
    )


def fetch_user(uid: int) -> dict[str, Any] | None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, name, picture, credits FROM users WHERE id = %s",
                (uid,),
            )
            row = cur.fetchone()
    if not row:
        return None
    return {"id": row[0], "email": row[1], "name": row[2], "picture": row[3], "credits": row[4]}


def public_user(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "email": row["email"],
        "name": row["name"],
        "picture": row["picture"],
        "credits": row["credits"],
        "unlimited": is_free_email(row.get("email")),
        "owner": is_free_email(row.get("email")),
        "packs": [
            {
                "id": key,
                "name": pack["name"],
                "credits": pack["credits"],
                "amount": pack["amount"],
                "currency": pack["currency"],
                "available": bool(os.environ.get(pack["env"]) and STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET),
            }
            for key, pack in CREDIT_PACKS.items()
        ],
    }


def rewrite_media(video: dict[str, Any]) -> dict[str, Any]:
    vid = video.get("id")
    if not vid:
        return video
    base = f"/api/media/{vid}"
    out = dict(video)
    if video.get("url"):
        out["url"] = f"{base}/video"
    if video.get("download_url") or video.get("downloadUrl") or video.get("url"):
        out["downloadUrl"] = f"{base}/download"
        out.pop("download_url", None)
    if video.get("poster"):
        out["poster"] = f"{base}/poster"
    if video.get("image_url") or video.get("imageUrl"):
        out["imageUrl"] = f"{base}/image"
        out.pop("image_url", None)
    if video.get("source_id"):
        out["sourceId"] = video["source_id"]
    return out


class PodAsleep(httpx.TransportError):
    """The on-demand GPU pod is not running (GPU_AUTOSLEEP_ENABLED only)."""


async def pod_base() -> str:
    if not gpu_autosleep_enabled():
        return POD_API_BASE
    try:
        base = await gpu.ready_base()
    except (GpuError, httpx.HTTPError, ValueError):
        base = None
    if not base:
        raise PodAsleep("GPU pod is asleep")
    return base


def _pod_never_got_the_job(exc: BaseException) -> bool:
    """The generate call never left this process, so another backend will not duplicate it.

    ConnectTimeout is not a ConnectError in this httpx. PodAsleep is raised before any request.
    A read timeout is not included: the pod may already have accepted the job.
    """
    if isinstance(exc, PodAsleep):
        return True
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))


async def pod_request(method: str, path: str, **kwargs: Any) -> httpx.Response:
    is_fal, local_path = fal_backend.route(path)
    base = fal_backend.local_base() if is_fal else await pod_base()
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        return await client.request(method, base + local_path, **kwargs)


async def fal_request(method: str, path: str, **kwargs: Any) -> httpx.Response:
    """The fal overflow backend: the pod's own t2v API, patched for fal, on 127.0.0.1."""
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        return await client.request(method, fal_backend.local_base() + path, **kwargs)


def fal_ready() -> bool:
    return fal_backend.enabled() and fal_backend.healthy() and fal_backend.running()


log = logging.getLogger("studio")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Tests import the app with no database. A real deploy always has DATABASE_URL.
    if DATABASE_URL:
        require_config()
        ensure_schema()
        if media_store.storage_enabled():
            asyncio.get_event_loop().create_task(_backfill_archive())
        if media_store.remote_enabled() and media_store.enabled():
            asyncio.get_event_loop().create_task(_move_disk_to_storage())
        # A restart must not lose track of a generation that is still running on the pod.
        asyncio.get_event_loop().create_task(_track_running_jobs())
    if fal_backend.enabled():
        try:
            await asyncio.to_thread(fal_backend.start_server)
        except Exception as exc:
            log.warning("fal overflow did not start: %s", exc.__class__.__name__)
    import mcp_http
    mcp_http.open_transport()
    async with mcp_http.studio.session_manager.run():
        yield


app = FastAPI(title="Video Studio API", docs_url=None, redoc_url=None, lifespan=lifespan)


_remote_usage_cache: tuple[float, dict | None] = (0.0, None)


async def _remote_usage_brief() -> dict[str, Any] | None:
    global _remote_usage_cache
    now = time.monotonic()
    if now - _remote_usage_cache[0] > 30:
        _remote_usage_cache = (now, await media_store.remote_get_json("/usage"))
    return _remote_usage_cache[1]


def _disk_usage_brief() -> dict[str, Any]:
    try:
        u = media_store.usage()
        folder = media_store.media_dir()
        used = sum(f.stat().st_size for f in folder.rglob("*") if f.is_file()) if folder else 0
        return {"jobs": u.get("jobs"), "mediaBytes": used, "diskTotalBytes": u.get("totalBytes"), "diskFreeBytes": u.get("freeBytes")}
    except OSError:
        return {"error": "unreadable"}


@app.get("/api/health")
async def health() -> dict[str, Any]:
    store: dict[str, Any] = {"disk": media_store.enabled(), "r2": media_store.r2_enabled(), "storage": media_store.remote_enabled()}
    if media_store.enabled():
        store["usage"] = _disk_usage_brief()
    if media_store.remote_enabled():
        remote = await _remote_usage_brief()
        store["storageUsage"] = remote if remote is not None else {"error": "unreachable"}
    gpu_off = fal_backend.forced()
    body = {"ok": True, "public_base": PUBLIC_BASE_URL, "mediaStore": store,
            "gpuAutosleep": False if gpu_off else gpu_autosleep_enabled(),
            "falFallback": {k: v for k, v in fal_backend.health_info().items() if k != "key"}, "build": _build_id()}
    if gpu_off:
        body["gpu"] = "disabled"
        body["videoBackend"] = "fal"
    return body


# ---- finished media on our own persistent disk (MEDIA_DIR) ---------------

_POD_TO_VOLUME = {"video.mp4": "final.mp4", "download.mp4": "final.mp4", "image.png": "first_frame.png"}


async def _pod_media_url(pod_path: str) -> str | None:
    """Full URL for a pod path like /media/<id>/video.mp4: the pod, or the network volume via S3 while it sleeps."""
    is_fal, local_path = fal_backend.route(pod_path)
    if is_fal:
        return fal_backend.local_base() + local_path
    try:
        return await pod_base() + pod_path
    except PodAsleep:
        parts = pod_path.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "media":
            return None
        return presign_get(f"t2v/out/{parts[1]}/{_POD_TO_VOLUME.get(parts[2], parts[2])}")


def _record_archive(job_id: str, result: dict[str, Any]) -> None:
    """Mark the copy in the DB only after every object is stored (the manifest is written last)."""
    try:
        with connect() as conn:
            with conn.cursor() as cur:
                if result.get("disk") or result.get("remote"):
                    cur.execute(
                        "UPDATE videos SET archived_at = COALESCE(archived_at, NOW()), archived_bytes = %s WHERE id = %s",
                        (int(result.get("bytes") or 0), job_id),
                    )
                if result.get("r2"):
                    cur.execute(
                        "UPDATE videos SET r2_at = COALESCE(r2_at, NOW()), r2_parts = %s, r2_bytes = %s WHERE id = %s",
                        (int(result.get("parts") or 0), int(result.get("bytes") or 0), job_id),
                    )
    except Exception:
        pass  # the stored copy itself is the source of truth; the next backfill re-marks it


def _archive_url_for(job_id: str, media_id: str | None = None):
    """Map /media/<studio id>/… to the pod path. Enhanced files live under /media/pp-<id>/."""
    folder = media_id or job_id

    async def url_for(pod_path: str) -> str | None:
        prefix = f"/media/{job_id}/"
        if folder != job_id and isinstance(pod_path, str) and pod_path.startswith(prefix):
            pod_path = f"/media/{folder}/" + pod_path[len(prefix):]
        return await _pod_media_url(pod_path)

    return url_for


def _schedule_archive(job_id: str, parts: Any = None, *, media_id: str | None = None, stills: int = 0) -> None:
    try:
        count = int(parts) if parts else None
    except (TypeError, ValueError):
        count = None
    if stills:
        archiver.schedule(job_id, _archive_url_for(job_id, media_id), parts=count, on_done=_record_archive, stills=stills)
    else:
        archiver.schedule(job_id, _archive_url_for(job_id, media_id), parts=count, on_done=_record_archive)


async def _backfill_archive() -> None:
    """Copy finished videos that are not in R2 / on our disk yet (older ones, missed polls), one at a time.

    Runs at startup and then every 30 minutes; does nothing while the pod is unreachable.
    """
    await asyncio.sleep(20)
    while True:
        try:
            with connect() as conn:
                with conn.cursor() as cur:
                    missing = []
                    if media_store.enabled() or media_store.remote_enabled():
                        missing.append("archived_at IS NULL")
                    if media_store.r2_enabled():
                        missing.append("r2_at IS NULL")
                    cur.execute(
                        "SELECT id, mode FROM videos WHERE state = 'done' AND (" + " OR ".join(missing or ["FALSE"])
                        + ") ORDER BY created_at DESC LIMIT 500"
                    )
                    ids = [(row[0], row[1]) for row in cur.fetchall()]
        except Exception:
            ids = []
        for job_id, mode in ids:
            try:
                media_id = f"pp-{job_id}" if mode == "enhance" else None
                extra = {"stills": rebuild.N_STILLS} if mode == REBUILD_MODE else {}
                result = await media_store.archive_job(job_id, _archive_url_for(job_id, media_id), **extra)
            except Exception:
                continue
            if result:
                _record_archive(job_id, result)
        await asyncio.sleep(1800)


async def _move_disk_to_storage() -> dict[str, Any]:
    """Copy every complete job on the old local disk (MEDIA_DIR) to the storage service. Idempotent.

    Runs at startup while both MEDIA_DIR and STORAGE_URL are set; local files are never deleted here.
    """
    report: dict[str, Any] = {"copied": [], "failed": []}
    root = media_store.media_dir()
    if not root or not root.is_dir() or not media_store.remote_enabled():
        return report
    for folder in sorted(root.iterdir()):
        if not (folder / "manifest.json").is_file():
            continue

        async def no_pod(path: str) -> str | None:
            return None  # every file must come from the local copy

        try:
            result = await media_store.archive_job(folder.name, no_pod)
        except Exception as exc:
            result = None
            log.warning("move %s to storage failed: %s", folder.name, exc)
        (report["copied"] if result else report["failed"]).append(folder.name)
    log.warning("disk -> storage service: %s", report)
    return report


TRACK_MAX_AGE_HOURS = 6
TRACK_EVERY_S = 20


def _running_jobs() -> list[tuple[str, int, str | None]]:
    """Jobs the database still shows as unfinished: (id, user id, mode). Recent ones only.

    A row marked done with no file URL is unfinished too: the status arrived before the file.
    """
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, user_id, mode FROM videos
                   WHERE (
                     state NOT IN ('done', 'error', 'failed', 'cancelled', 'canceled')
                     OR (state = 'done' AND COALESCE(url, '') = '')
                   )
                   AND COALESCE(updated_at, started_at, created_at) > NOW() - make_interval(hours => %s)
                   ORDER BY created_at DESC LIMIT 50""",
                (TRACK_MAX_AGE_HOURS,),
            )
            return [(row[0], int(row[1]), row[2]) for row in cur.fetchall()]


async def _store_ready_video(uid: int, job_id: str, status: dict[str, Any], *, media_id: str | None = None) -> bool:
    """Write done only after the pod returns a file URL. Otherwise the row stays unfinished."""
    if status.get("state") != "done":
        await asyncio.to_thread(_update_video_from_status, job_id, status)
        return False
    try:
        video_res = await pod_request("GET", "/video/" + job_id)
        payload = video_res.json() if video_res.status_code == 200 and video_res.content else {}
    except (httpx.HTTPError, ValueError):
        payload = {}
    if not isinstance(payload, dict) or not payload.get("url"):
        existing = await asyncio.to_thread(_load_video, uid, job_id)
        if existing and existing.get("url"):
            return True
        waiting = dict(status)
        waiting["state"] = "finishing"
        await asyncio.to_thread(_update_video_from_status, job_id, waiting)
        return False
    await asyncio.to_thread(_save_pod_video, uid, job_id, payload)
    stills = status.get("stillUrls") if isinstance(status.get("stillUrls"), list) else []
    if stills:
        _schedule_archive(job_id, status.get("parts"), media_id=media_id, stills=len(stills))
    else:
        _schedule_archive(job_id, status.get("parts"), media_id=media_id)
    return True


async def _track_once() -> int:
    """Poll the pod for every unfinished job and store the result, even when no phone is watching.

    The pod owns the job. This only re-reads it, so a restarted API simply picks the job up again.
    A pod that does not answer, or does not know the job, never marks it failed.
    """
    jobs = await asyncio.to_thread(_running_jobs)
    for job_id, uid, mode in jobs:
        try:
            if mode == "enhance":
                video = await asyncio.to_thread(_load_video, uid, job_id)
                if video:
                    await _enhance_poll(uid, job_id, video, missing_ok=True)
                continue
            res = await pod_request("GET", "/status/" + job_id)
            if res.status_code == 404 and fal_backend.is_fal_job(job_id):
                await asyncio.to_thread(_fal_job_lost, job_id)  # this server restarted mid-render
                continue
            if res.status_code != 200:
                continue
            data = res.json()
            if not isinstance(data, dict):
                continue
            if fal_backend.is_fal_job(job_id) and data.get("state") == "error":
                await asyncio.to_thread(_refund_fal_job, job_id)
            await _store_ready_video(uid, job_id, data)
        except (PodAsleep, httpx.HTTPError, ValueError, HTTPException):
            continue
        except Exception:
            continue
    return len(jobs)


async def _track_running_jobs() -> None:
    await asyncio.sleep(5)
    while True:
        try:
            await _track_once()
        except Exception:
            pass
        await asyncio.sleep(TRACK_EVERY_S)


@app.get("/api/owner/storage")
async def api_owner_storage(request: Request) -> dict[str, Any]:
    """Disk usage and what is stored where. Owner only."""
    require_owner(request)
    out: dict[str, Any] = {"disk": media_store.usage(), "r2": media_store.r2_enabled(),
                           "storage": await media_store.remote_get_json("/jobs") if media_store.remote_enabled() else None}
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FILTER (WHERE state = 'done'), COUNT(*) FILTER (WHERE state = 'done' AND archived_at IS NOT NULL) FROM videos")
            done, archived = cur.fetchone()
    out["videos"] = {"done": int(done or 0), "onDisk": int(archived or 0)}
    root = media_store.media_dir()
    if root and root.is_dir():
        out["diskJobs"] = sorted(p.name for p in root.iterdir() if (p / "manifest.json").is_file())
    return out


def _r2_info(job_id: str) -> dict[str, Any] | None:
    """r2_parts is set only after the whole job was uploaded (r2_at)."""
    try:
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT r2_at, r2_parts FROM videos WHERE id = %s", (job_id,))
                row = cur.fetchone()
    except Exception:
        return None
    return {"parts": int(row[1] or 0)} if row and row[0] else None


async def _stored_media(request: Request, job_id: str, kind: str, disposition: str, filename: str) -> Response | None:
    """Our own copy first: local disk, then R2 (redirect to a short-lived presigned URL, Range handled by R2).

    R2_SERVE=proxy streams through this backend instead of redirecting.
    """
    path = media_store.local_file(job_id, kind)
    if path:
        return FileResponse(
            path,
            media_type=media_store.content_type(path),
            headers={"Content-Disposition": f'{disposition}; filename="{filename}"', "Cache-Control": "private, max-age=86400"},
        )
    name = media_store.remote_name(kind)
    remote = media_store.remote_url(job_id, name) if name else None
    if remote:
        ctype = media_store.content_type(Path(name))
        streamed = await _proxy_stream(request, remote, ctype, disposition, filename,
                                       extra_headers=media_store.remote_headers(), missing_ok=True,
                                       cache="private, max-age=86400")
        if streamed is not None:
            return streamed
    store = media_store.r2_store()
    key = media_store.r2_key(job_id, kind) if store else None
    if not store or not key:
        return None
    info = _r2_info(job_id)
    if not info:
        return None
    if kind.startswith("part-") and int(kind[5:]) > info["parts"]:
        return None
    ctype = "video/mp4" if key.endswith(".mp4") else ("image/jpeg" if key.endswith(".jpg") else "image/png")
    url = store.presign(key, content_type=ctype, disposition=f'{disposition}; filename="{filename}"')
    if os.environ.get("R2_SERVE", "").strip().lower() == "proxy":
        return await _proxy_stream(request, url, ctype, disposition, filename)
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "private, no-store"})


@app.exception_handler(PodAsleep)
async def pod_asleep_handler(request: Request, exc: PodAsleep) -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={"state": "asleep", "message": "Сервер генерации спит. Он запустится, когда ты нажмёшь «Сгенерировать»."},
    )


def _wake_message(eta_s: int) -> str:
    minutes = max(1, math.ceil(int(eta_s or 0) / 60))
    return f"Запускаем сервер ~{minutes} мин. Генерация начнётся сама, кредиты спишутся только при старте."


@app.get("/api/gpu/status")
async def api_gpu_status(request: Request) -> dict[str, Any]:
    require_user(request)
    if fal_backend.forced():
        return {"enabled": False, "state": "disabled", "gpu": "disabled", "backend": "fal"}
    try:
        st = await gpu.status()
    except (GpuError, httpx.HTTPError, ValueError):
        return {"enabled": True, "state": "unknown"}
    st.pop("base", None)
    if st.get("state") in {"off", "starting"}:
        st["message"] = _wake_message(st.get("etaSeconds") or 0)
    return st


@app.post("/api/gpu/wake")
async def api_gpu_wake(request: Request) -> Any:
    uid = require_user(request)
    blocked = _generate_block(uid, 5)
    if blocked:
        return blocked
    if fal_backend.forced():
        return {"enabled": False, "state": "disabled", "gpu": "disabled", "backend": "fal"}
    try:
        st = await gpu.wake()
    except GpuError:
        if fal_ready():
            return {"enabled": True, "state": "ready", "backend": "fal"}
        return JSONResponse(status_code=503, content={"state": "unavailable", "message": "Сейчас нет свободной видеокарты. Попробуй через пару минут."})
    st.pop("base", None)
    if st.get("state") != "ready":
        st["message"] = _wake_message(st.get("etaSeconds") or 0)
    return st


@app.get("/api/plan/templates")
def api_plan_templates() -> dict[str, Any]:
    return {
        "templates": [
            {"id": key, "label": item["label"], "mode": item["mode"], "seconds": item["seconds"]}
            for key, item in TEMPLATES.items()
        ]
    }


@app.post("/api/plan")
async def api_plan(request: Request) -> dict[str, Any]:
    require_user(request)
    body = await request.json()
    idea = str(body.get("idea") or body.get("prompt") or "").strip()[:4000]
    template_id = str(body.get("template") or "").strip() or None
    if not idea and not template_id:
        raise HTTPException(status_code=400, detail="Опиши идею или выбери шаблон.")
    mode = body.get("mode") if body.get("mode") in {"video", "transform"} else None
    seconds = body.get("seconds")
    pipeline = "director" if body.get("pipeline") == "director" else None
    scene = body.get("scene") if isinstance(body.get("scene"), dict) else None
    plan = await create_plan(
        idea=idea, template_id=template_id, seconds=seconds, mode=mode, pipeline=pipeline, scene=scene,
    )
    return {"plan": plan}


def _clean_item(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    item_id = str(item.get("id") or "").strip()[:80]
    if not item_id:
        return None
    clean: dict[str, Any] = {"id": item_id}
    prompt = item.get("prompt")
    if isinstance(prompt, str):
        clean["prompt"] = prompt[:4000]
    try:
        if item.get("seconds") is not None:
            clean["seconds"] = max(1, min(120, int(item.get("seconds"))))
    except (TypeError, ValueError):
        pass
    image = item.get("image")
    if isinstance(image, str) and image.startswith("data:image/") and len(image) <= 300_000:
        clean["image"] = image
    mode = item.get("mode")
    if mode in {"video", "transform", "enhance"}:
        clean["mode"] = mode
    for key in ("generationPrompt", "previousId"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            clean[key] = value[:4000]
    if item.get("kind") == "plan" and isinstance(item.get("plan"), dict):
        clean["kind"] = "plan"
        clean["plan"] = item["plan"]
    if item.get("deleted") is True:
        clean["deleted"] = True
    if item.get("secondsLocked") is True:
        clean["secondsLocked"] = True
    if "upscale" in item:
        clean["upscale"] = bool(item.get("upscale"))
    if "interpolate" in item:
        clean["interpolate"] = bool(item.get("interpolate"))
    if item.get("done") is True:
        clean["done"] = True
    stills = item.get("stills")
    if isinstance(stills, list):
        clean["stills"] = [url for url in stills if isinstance(url, str) and len(url) < 2000][:8]
    return clean


def _clean_chats(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    chats = []
    seen = set()
    for chat in raw[:200]:
        if not isinstance(chat, dict):
            continue
        chat_id = str(chat.get("id") or "").strip()[:80]
        if not chat_id or chat_id in seen:
            continue
        seen.add(chat_id)
        items = []
        item_ids = set()
        for item in (chat.get("items") or [])[:100]:
            clean = _clean_item(item)
            if not clean or clean["id"] in item_ids:
                continue
            item_ids.add(clean["id"])
            items.append(clean)
        chats.append({
            "id": chat_id,
            "title": str(chat.get("title") or "")[:120],
            "items": items,
        })
    return chats


def _clean_drafts(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    drafts = {}
    for key, value in list(raw.items())[:50]:
        if not isinstance(value, str) or not value.strip():
            continue
        drafts[str(key)[:80]] = value[:4000]
    return drafts


def merge_workspaces(base_chats: Any, base_drafts: Any, extra_chats: Any, extra_drafts: Any) -> tuple[list, dict]:
    """Keep every chat and item from both copies. The same id is not stored twice."""
    chats = _clean_chats(base_chats)
    by_id = {chat["id"]: chat for chat in chats}
    for chat in _clean_chats(extra_chats):
        current = by_id.get(chat["id"])
        if not current:
            by_id[chat["id"]] = chat
            continue
        have = {item["id"] for item in current["items"]}
        for item in chat["items"]:
            if item["id"] not in have:
                current["items"].append(item)
                have.add(item["id"])
        if not current.get("title") and chat.get("title"):
            current["title"] = chat["title"]
    drafts = _clean_drafts(base_drafts)
    drafts.update(_clean_drafts(extra_drafts))
    return list(by_id.values()), drafts


def _load_workspace(uid: int) -> tuple[list, dict, str | None]:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT chats, drafts, updated_at FROM workspaces WHERE user_id = %s", (uid,))
            row = cur.fetchone()
    if not row:
        return [], {}, None
    chats, drafts, updated_at = row
    stamp = updated_at.isoformat() if updated_at is not None else None
    return chats if isinstance(chats, list) else [], drafts if isinstance(drafts, dict) else {}, stamp


def _save_workspace(uid: int, chats: list, drafts: dict) -> str | None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO workspaces (user_id, chats, drafts)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (user_id) DO UPDATE
                   SET chats = EXCLUDED.chats, drafts = EXCLUDED.drafts, updated_at = NOW()
                   RETURNING updated_at""",
                (uid, Json(chats), Json(drafts)),
            )
            row = cur.fetchone()
    return row[0].isoformat() if row and row[0] is not None else None


def _opened_workspace(row) -> tuple[list, dict, str | None]:
    """A missing row is a new account. Its stamp stays empty so the first save is not a conflict."""
    if not row:
        return [], {}, None
    chats = row[0] if isinstance(row[0], list) else []
    drafts = row[1] if isinstance(row[1], dict) else {}
    stamp = row[2].isoformat() if row[2] is not None else None
    return chats, drafts, stamp


def _edit_workspace(uid: int, editor):
    """Read and write one account's chats under a lock.

    editor(chats, drafts, stamp) returns (chats, drafts) to save, or None to leave the row.
    No row is created until the editor actually saves, so a phone that just read updatedAt null
    can write its first chats. The advisory lock keeps a second save from slipping in between.
    """
    with connect(transactional=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (int(uid),))
            cur.execute(
                "SELECT chats, drafts, updated_at FROM workspaces WHERE user_id = %s FOR UPDATE",
                (uid,),
            )
            chats, drafts, stamp = _opened_workspace(cur.fetchone())
            replacement = editor(chats, drafts, stamp)
            if replacement is None:
                return chats, drafts, stamp
            new_chats, new_drafts = replacement
            cur.execute(
                """INSERT INTO workspaces (user_id, chats, drafts)
                   VALUES (%s, %s, %s)
                   ON CONFLICT (user_id) DO UPDATE
                   SET chats = EXCLUDED.chats, drafts = EXCLUDED.drafts, updated_at = NOW()
                   RETURNING updated_at""",
                (uid, Json(new_chats), Json(new_drafts)),
            )
            saved = cur.fetchone()
    new_stamp = saved[0].isoformat() if saved and saved[0] is not None else stamp
    return new_chats, new_drafts, new_stamp


def remember_workspace_job(uid: int, job_id: str, prompt: str, seconds: int, mode: str) -> None:
    """Show an assistant-started job in the same chat list as a video made in the studio."""
    safe_mode = mode if mode in {"video", "transform", "enhance", REBUILD_MODE} else "video"

    def editor(chats, drafts, _stamp):
        for chat in chats:
            for item in chat.get("items") or []:
                if isinstance(item, dict) and item.get("id") == job_id:
                    return None
        title = " ".join(str(prompt or "").split()[:5])[:120] or "Новый чат"
        added = {
            "id": job_id,
            "title": title,
            "items": [{
                "id": job_id,
                "prompt": str(prompt or "Видео")[:4000],
                "seconds": max(1, min(120, int(seconds or 5))),
                "mode": safe_mode,
            }],
        }
        return _clean_chats([added, *chats]), _clean_drafts(drafts)

    _edit_workspace(uid, editor)


@app.get("/api/workspace")
def api_workspace(request: Request) -> dict[str, Any]:
    uid = require_user(request)
    chats, drafts, updated_at = _load_workspace(uid)
    return {"chats": chats, "drafts": drafts, "updatedAt": updated_at}


@app.put("/api/workspace")
async def api_workspace_save(request: Request) -> dict[str, Any]:
    uid = require_user(request)
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    chats = _clean_chats(body.get("chats"))
    drafts = _clean_drafts(body.get("drafts"))
    client_stamp = body.get("updatedAt")
    held: dict[str, Any] = {}

    def editor(current_chats, current_drafts, stamp):
        if stamp and client_stamp != stamp:
            held["conflict"] = (current_chats, current_drafts, stamp)
            return None
        return chats, drafts

    saved_chats, saved_drafts, updated_at = _edit_workspace(uid, editor)
    if "conflict" in held:
        current_chats, current_drafts, stamp = held["conflict"]
        return {"conflict": True, "chats": current_chats, "drafts": current_drafts, "updatedAt": stamp}
    return {"chats": saved_chats, "drafts": saved_drafts, "updatedAt": updated_at}


@app.post("/api/workspace/migrate")
async def api_workspace_migrate(request: Request) -> dict[str, Any]:
    """Fold this device's guest or older copy into the account. Repeating it does not duplicate."""
    uid = require_user(request)
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    extra_chats, extra_drafts = body.get("chats"), body.get("drafts")

    def editor(current_chats, current_drafts, _stamp):
        return merge_workspaces(current_chats, current_drafts, extra_chats, extra_drafts)

    chats, drafts, updated_at = _edit_workspace(uid, editor)
    return {"chats": chats, "drafts": drafts, "updatedAt": updated_at}


@app.get("/api/assets")
def api_assets(request: Request) -> dict[str, Any]:
    uid = require_user(request)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, kind, name, content_type, created_at
                   FROM assets WHERE user_id = %s ORDER BY created_at DESC""",
                (uid,),
            )
            rows = cur.fetchall()
    return {"assets": [
        {"id": row[0], "kind": row[1], "name": row[2], "contentType": row[3], "createdAt": row[4].isoformat()}
        for row in rows
    ]}


@app.post("/api/assets")
async def api_asset_create(request: Request) -> dict[str, Any]:
    uid = require_user(request)
    body = await request.json()
    try:
        kind, name, content_type, data = parse_asset(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO assets (user_id, kind, name, content_type, data)
                   VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                (uid, kind, name, content_type, data),
            )
            asset_id = cur.fetchone()[0]
    return {"id": asset_id, "kind": kind, "name": name, "contentType": content_type}


@app.get("/api/assets/{asset_id}")
def api_asset_file(request: Request, asset_id: int) -> Response:
    uid = require_user(request)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT content_type, data FROM assets WHERE id = %s AND user_id = %s",
                (asset_id, uid),
            )
            row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Материал не найден.")
    return Response(content=bytes(row[1]), media_type=row[0])


@app.delete("/api/assets/{asset_id}")
def api_asset_delete(request: Request, asset_id: int) -> Response:
    uid = require_user(request)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM assets WHERE id = %s AND user_id = %s RETURNING id",
                (asset_id, uid),
            )
            deleted = cur.fetchone()
    if not deleted:
        raise HTTPException(status_code=404, detail="Материал не найден.")
    return Response(status_code=204)


def _director_deploy_message() -> str:
    return (
        "Под недоступен для проверки (GET /stills ответил 403). "
        "Вставь studio-server/pod/stills_endpoint.py в /workspace/t2v/t2v.py, "
        "подключи render_still к FLUX и, когда очередь пустая, выполни bash /workspace/t2v/start_api.sh. "
        "Затем задай DIRECTOR_ENABLED=1. Не останавливай API через pkill."
    )


@app.get("/api/director")
def api_director_status(request: Request) -> dict[str, Any]:
    require_user(request)
    from director import director_enabled, film_quote
    return {"available": director_enabled(), "quote": film_quote(5), "deploy": _director_deploy_message()}


@app.post("/api/director/stills")
async def api_director_still(request: Request) -> Any:
    uid = require_user(request)
    from director import director_enabled, scene_prompts
    if not director_enabled():
        raise HTTPException(status_code=503, detail=_director_deploy_message())
    body = await request.json()
    prompts = scene_prompts(body.get("plan") or {}, int(body.get("seed") or 1))
    index = int(body.get("index") or 0)
    if index < 0 or index >= len(prompts):
        raise HTTPException(status_code=400, detail="Нет такого кадра.")
    shot = prompts[index]
    from director import allowed_still_reference
    reference = None
    scene = (body.get("plan") or {}).get("scene") if isinstance((body.get("plan") or {}).get("scene"), dict) else {}
    if index == 0 and scene.get("assetId"):
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT content_type, data FROM assets WHERE id = %s AND user_id = %s",
                    (int(scene["assetId"]), uid),
                )
                row = cur.fetchone()
        if row:
            import base64
            reference = "data:" + row[0] + ";base64," + base64.b64encode(bytes(row[1])).decode()
    elif index > 0:
        reference = allowed_still_reference(body.get("previousUrl"), POD_API_BASE)
    cost = 1
    with connect(transactional=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT credits, email FROM users WHERE id = %s FOR UPDATE", (uid,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="Войди через Google, чтобы продолжить.")
            credits, email = row
            if not is_free_email(email):
                if credits < cost:
                    return JSONResponse(status_code=402, content={
                        "message": f"Не хватает кредитов: нужно {cost}, сейчас {credits}.",
                        "credits": credits,
                        "requiredCredits": cost,
                    })
                cur.execute("UPDATE users SET credits = credits - %s WHERE id = %s", (cost, uid))
                cur.execute(
                    "INSERT INTO credit_ledger (user_id, delta, reason) VALUES (%s, %s, %s)",
                    (uid, -cost, "director_still"),
                )
            else:
                cost = 0
    from director import still_url
    job_id = None
    url = None
    try:
        res = await pod_request("POST", "/stills", json={**shot, "reference": reference})
        if res.status_code >= 400:
            raise HTTPException(status_code=502, detail="На поде нет рабочего /stills. Смотри studio-server/pod/stills_endpoint.py.")
        created = res.json() if res.content else {}
        job_id = created.get("id") if isinstance(created, dict) else None
        url = still_url(created)
        if job_id and not url:
            for _ in range(8):
                await asyncio.sleep(0.5)
                status_res = await pod_request("GET", "/stills/" + str(job_id))
                if status_res.status_code >= 400:
                    break
                payload = status_res.json() if status_res.content else {}
                if isinstance(payload, dict) and payload.get("state") in {"error", "failed", "cancelled", "canceled"}:
                    break
                url = still_url(payload)
                if url:
                    break
        if not url:
            raise HTTPException(status_code=502, detail="Под не вернул адрес кадра.")
    except HTTPException:
        if cost:
            _refund(uid, cost, "director_still_refund")
        raise
    except (httpx.HTTPError, ValueError):
        if cost:
            _refund(uid, cost, "director_still_refund")
        raise HTTPException(status_code=502, detail="Под не принял /stills.")
    return {"shot": shot, "pod": {"id": job_id, "url": url, "state": "done"}}


def _safe_oauth_next(next_path: str | None) -> str | None:
    """Only return to the storefront or our OAuth consent page after Google sign-in."""
    if not next_path or "\\" in next_path or next_path.startswith("//") or "://" in next_path:
        return None
    if next_path == "/shop":
        return next_path
    path, _, query = next_path.partition("?")
    if path != "/oauth/consent" or not query.startswith("ticket=") or "&" in query or len(next_path) > 200:
        return None
    return next_path


@app.get("/auth/google")
def auth_google(request: Request, next: str | None = None) -> RedirectResponse:
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=500, detail="Google OAuth не настроен.")
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": PUBLIC_BASE_URL + "/auth/google/callback",
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "access_type": "online",
        "include_granted_scopes": "true",
        "prompt": "select_account",
    }
    response = RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params))
    safe_next = _safe_oauth_next(next)
    if safe_next:
        response.set_cookie(
            "vs_oauth_next",
            signer().dumps({"next": safe_next}),
            max_age=600,
            httponly=True,
            secure=PUBLIC_BASE_URL.startswith("https://"),
            samesite="lax",
            path="/",
        )
    else:
        # A normal sign-in must not finish on an assistant consent link left by an earlier attempt.
        _clear_cookie(response, "vs_oauth_next")
    response.set_cookie(
        "vs_oauth_state",
        signer().dumps({"state": state}),
        max_age=600,
        httponly=True,
        secure=PUBLIC_BASE_URL.startswith("https://"),
        samesite="lax",
        path="/",
    )
    return response


@app.get("/auth/google/callback")
async def auth_google_callback(request: Request, code: str | None = None, state: str | None = None) -> Response:
    if not code or not state:
        raise HTTPException(status_code=400, detail="Нет кода авторизации.")
    raw = request.cookies.get("vs_oauth_state")
    try:
        expected = signer().loads(raw or "", max_age=600).get("state") if raw else None
    except (BadSignature, SignatureExpired):
        expected = None
    if not expected or expected != state:
        raise HTTPException(status_code=400, detail="Сессия входа устарела. Попробуй ещё раз.")
    async with httpx.AsyncClient(timeout=20.0) as client:
        token_res = await client.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": PUBLIC_BASE_URL + "/auth/google/callback",
                "grant_type": "authorization_code",
            },
        )
        if token_res.status_code != 200:
            raise HTTPException(status_code=502, detail="Не удалось обменять код Google.")
        access_token = token_res.json().get("access_token")
        if not access_token:
            raise HTTPException(status_code=502, detail="Google не вернул токен.")
        info_res = await client.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if info_res.status_code != 200:
            raise HTTPException(status_code=502, detail="Не удалось получить профиль Google.")
        info = info_res.json()
    google_id = info.get("sub")
    if not google_id:
        raise HTTPException(status_code=502, detail="В профиле Google нет идентификатора.")
    email = info.get("email")
    if not email or info.get("email_verified") is not True:
        raise HTTPException(status_code=403, detail="Подтверди адрес электронной почты в Google.")
    name = info.get("name") or (email.split("@")[0] if email else "Пользователь")
    picture = info.get("picture")
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT id, credits FROM users WHERE google_id = %s", (google_id,))
            row = cur.fetchone()
            if row:
                cur.execute(
                    "UPDATE users SET email = %s, name = %s, picture = %s WHERE id = %s",
                    (email, name, picture, row[0]),
                )
                user_id = row[0]
            else:
                cur.execute(
                    """INSERT INTO users (google_id, email, name, picture, credits)
                       VALUES (%s, %s, %s, %s, 0) RETURNING id""",
                    (google_id, email, name, picture),
                )
                user_id = cur.fetchone()[0]

    target = PUBLIC_BASE_URL + "/"
    raw_next = request.cookies.get("vs_oauth_next")
    try:
        nxt = signer().loads(raw_next or "", max_age=600).get("next") if raw_next else None
    except (BadSignature, SignatureExpired):
        nxt = None
    if _safe_oauth_next(nxt if isinstance(nxt, str) else None):
        target = PUBLIC_BASE_URL + nxt
    response = RedirectResponse(target, status_code=302)
    set_session(response, user_id)
    _clear_cookie(response, "vs_oauth_state")
    _clear_cookie(response, "vs_oauth_next")
    return response


@app.post("/auth/logout")
def auth_logout() -> Response:
    response = JSONResponse({"ok": True})
    _clear_cookie(response, COOKIE_NAME)
    return response


@app.get("/api/me")
def api_me(request: Request) -> dict[str, Any]:
    uid = current_user_id(request)
    if not uid:
        packs = public_user({"id": 0, "email": None, "name": None, "picture": None, "credits": 0})["packs"]
        return {"user": None, "credits": 0, "unlimited": False, "packs": packs}
    row = fetch_user(uid)
    if not row:
        packs = public_user({"id": 0, "email": None, "name": None, "picture": None, "credits": 0})["packs"]
        return {"user": None, "credits": 0, "unlimited": False, "packs": packs}
    pub = public_user(row)
    return {"user": pub, "credits": row["credits"], "unlimited": pub["unlimited"], "packs": pub["packs"]}


# One job per user action. The browser sends the same client_request_id for every resend of a
# click (double tap, network retry), so we charge and start the job once and hand the same
# answer back to the duplicates. Single-process cache, entries expire after 15 minutes.
_GENERATE_REQUESTS: dict[tuple[int, str], tuple[float, "asyncio.Future[Any]"]] = {}
_GENERATE_TTL_S = 15 * 60


def _client_request_id(body: dict[str, Any]) -> str | None:
    value = body.get("client_request_id")
    if isinstance(value, str) and 8 <= len(value) <= 100:
        return value
    return None


async def _cached_job(cache: dict, uid: int, request_id: str | None, factory) -> Any:
    """One debit per request id. A retry of the same id waits for that job instead of starting another."""
    if not request_id:
        return await factory()
    now = asyncio.get_running_loop().time()
    for key, (stamp, _) in list(cache.items()):
        if now - stamp > _GENERATE_TTL_S:
            cache.pop(key, None)
    key = (uid, request_id)
    existing = cache.get(key)
    if existing:
        return await asyncio.shield(existing[1])
    task = asyncio.ensure_future(factory())
    cache[key] = (now, task)

    def _drop_unusable(done: asyncio.Future) -> None:
        # A client disconnect cancels this request, not the shielded job. Drop the cache only
        # when that job itself is finished and cannot be reused, so a retry joins it instead
        # of debiting and starting a second one.
        current = cache.get(key)
        if not current or current[1] is not done:
            return
        if done.cancelled() or done.exception() is not None:
            cache.pop(key, None)
            return
        outcome = done.result()
        # 202 = GPU still waking: the same request id must run again.
        if isinstance(outcome, JSONResponse) and (outcome.status_code >= 400 or outcome.status_code == 202):
            cache.pop(key, None)

    task.add_done_callback(_drop_unusable)
    return await asyncio.shield(task)


@app.post("/api/generate")
async def api_generate(request: Request) -> Any:
    uid = require_user(request)
    body = await request.json()
    request_id = _client_request_id(body)
    return await _cached_job(_GENERATE_REQUESTS, uid, request_id, lambda: _generate_impl(uid, body))


REBUILD_MODE = rebuild.MODE  # «Разбор → Сборка»
GENERATE_MODES = {"video", "transform", REBUILD_MODE}


async def _generate_impl(uid: int, body: dict[str, Any]) -> Any:
    mode = body.get("mode") if body.get("mode") in GENERATE_MODES else "video"
    if mode == REBUILD_MODE:
        seconds = rebuild.CREDIT_SECONDS  # fixed format: 6 stills, 5 transitions, ~24 s
    else:
        seconds = generation_seconds(body.get("seconds"), body.get("prompt"), locked=bool(body.get("secondsLocked")))
    cost = credit_cost(seconds)
    backend = "fal" if fal_backend.forced() or mode == REBUILD_MODE else "gpu"
    if backend == "fal":
        # Owner switch (or «Разбор → Сборка», which only runs on fal): never wake the RunPod GPU.
        if not fal_ready():
            message = ("«Разбор → Сборка» сейчас недоступен. Попробуй через пару минут."
                       if mode == REBUILD_MODE else "Сейчас нет свободной видеокарты. Попробуй через пару минут.")
            return JSONResponse(status_code=503, content={"state": "unavailable", "message": message})
    elif gpu_autosleep_enabled():
        # Do not start a paid GPU for an account that cannot generate. Charge nothing
        # until the pod can take the job; the debit below still owns the row lock.
        blocked = _generate_block(uid, seconds)
        if blocked:
            return blocked
        try:
            st = await gpu.wake()
        except GpuError:
            # No free RunPod GPU. With FAL_KEY set the video renders on fal.ai instead.
            if not fal_ready():
                return JSONResponse(status_code=503, content={"state": "unavailable", "message": "Сейчас нет свободной видеокарты. Попробуй через пару минут."})
            backend = "fal"
            st = {"state": "ready"}
        if st.get("state") != "ready":
            return JSONResponse(status_code=202, content={
                "state": "waking",
                "etaSeconds": st.get("etaSeconds"),
                "message": _wake_message(st.get("etaSeconds") or 0),
            })
    if backend == "gpu" and fal_ready() and fal_backend.when_gpu_busy() and await asyncio.to_thread(_gpu_busy):
        backend = "fal"  # the pod is rendering another video; do not make this one wait for it
    with connect(transactional=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT credits, email FROM users WHERE id = %s FOR UPDATE", (uid,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="Войди через Google, чтобы продолжить.")
            credits, email = row
            unlimited = is_free_email(email)
            cur.execute(
                "SELECT delta, reason FROM credit_ledger WHERE user_id = %s ORDER BY id",
                (uid,),
            )
            ledger = [(int(item[0]), item[1]) for item in cur.fetchall()]
            if not unlimited:
                if credits < cost:
                    return JSONResponse(
                        status_code=402,
                        content={
                            "message": f"Не хватает кредитов: нужно {cost}, сейчас {credits}.",
                            "credits": credits,
                            "requiredCredits": cost,
                        },
                    )
                revenue = estimate_revenue(ledger, cost, unlimited=False, packs=CREDIT_PACKS)
                cur.execute(
                    "UPDATE users SET credits = credits - %s WHERE id = %s",
                    (cost, uid),
                )
                cur.execute(
                    "INSERT INTO credit_ledger (user_id, delta, reason) VALUES (%s, %s, %s)",
                    (uid, -cost, "generate"),
                )
            else:
                cost = 0
                revenue = 0.0
            charged, expected_revenue = cost, revenue
    payload = {
        "prompt": body.get("prompt"),
        "seconds": seconds,
        "image": body.get("image"),
    }
    request_id = _client_request_id(body)
    if request_id:
        payload["client_request_id"] = request_id  # pods with idempotent /generate reuse the job
    if mode != "video":
        payload["mode"] = mode
    if body.get("before"):
        payload["before"] = body.get("before")
    if body.get("after"):
        payload["after"] = body.get("after")
    try:
        if backend == "fal":
            res = await fal_request("POST", "/generate", json=payload)
        else:
            try:
                res = await pod_request("POST", "/generate", json=payload)
            except httpx.HTTPError as exc:
                # A timeout can mean the pod already accepted the job and the reply was lost.
                # Starting fal then would render the same video twice. Fall over only when the
                # request cannot have reached the GPU.
                if not fal_ready() or not _pod_never_got_the_job(exc):
                    raise
                backend = "fal"
                res = await fal_request("POST", "/generate", json=payload)
    except httpx.HTTPError:
        if cost:
            _refund(uid, cost, "generate_refund")
        raise HTTPException(status_code=502, detail="Не удалось связаться с генератором.")
    if res.status_code >= 400:
        if cost:
            _refund(uid, cost, "generate_refund")
        try:
            data = res.json()
            message = data.get("message") or data.get("error") or "Ошибка генерации."
        except Exception:
            message = "Ошибка генерации."
        raise HTTPException(status_code=res.status_code, detail=message)
    data = res.json()
    job_id = data.get("id")
    if not job_id:
        if cost:
            _refund(uid, cost, "generate_refund")
        raise HTTPException(status_code=502, detail="Сервер не вернул идентификатор.")
    if backend == "fal":
        job_id = fal_backend.studio_id(job_id)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO videos (
                       id, user_id, prompt, seconds, mode, state, message,
                       started_at, credits_charged, revenue
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, NOW(), %s, %s)
                   ON CONFLICT (id) DO UPDATE SET
                       user_id = EXCLUDED.user_id,
                       prompt = EXCLUDED.prompt,
                       started_at = COALESCE(videos.started_at, EXCLUDED.started_at),
                       credits_charged = EXCLUDED.credits_charged,
                       revenue = EXCLUDED.revenue""",
                (job_id, uid, body.get("prompt"), seconds, mode, "queued", "Принято", charged, expected_revenue),
            )
    user = fetch_user(uid)
    return {"id": job_id, "seconds": seconds, "credits": user["credits"], "unlimited": is_free_email(user.get("email")),
            "backend": backend}


def _gpu_busy() -> bool:
    """True while the pod is rendering another studio job (seen in the last 15 minutes)."""
    try:
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT COUNT(*) FROM videos
                       WHERE id NOT LIKE 'fal-%%'
                         AND state NOT IN ('done', 'error', 'failed', 'cancelled', 'canceled')
                         AND COALESCE(updated_at, started_at, created_at) > NOW() - INTERVAL '15 minutes'"""
                )
                row = cur.fetchone()
        return bool(row and int(row[0] or 0) > 0)
    except Exception:
        return False


FAL_LOST_MESSAGE = "Генерация прервалась: сервер перезапустился. Кредиты вернули, запусти ещё раз."


def _refund_fal_job(job_id: str) -> int:
    """Give back the credits of a fal job that failed or was lost. Runs once per job."""
    if not fal_backend.is_fal_job(job_id):
        return 0
    with connect(transactional=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE videos v SET credits_charged = 0, revenue = 0
                   FROM (SELECT id, user_id, credits_charged AS old FROM videos
                         WHERE id = %s AND credits_charged > 0 FOR UPDATE) o
                   WHERE v.id = o.id RETURNING o.user_id, o.old""",
                (job_id,),
            )
            row = cur.fetchone()
            if not row:
                return 0
            uid, amount = int(row[0]), int(row[1])
            cur.execute("UPDATE users SET credits = credits + %s WHERE id = %s", (amount, uid))
            cur.execute(
                "INSERT INTO credit_ledger (user_id, delta, reason) VALUES (%s, %s, %s)",
                (uid, amount, "generate_refund"),
            )
    return amount


def _fal_job_lost(job_id: str) -> dict[str, Any]:
    status = {"state": "error", "message": FAL_LOST_MESSAGE, "progress": 0, "eta_s": 0,
              "part": 0, "parts": 0, "partUrls": [], "backend": "fal"}
    _update_video_from_status(job_id, status)
    _refund_fal_job(job_id)
    return status


_ENHANCE_REQUESTS: dict[tuple[int, str], tuple[float, "asyncio.Future[Any]"]] = {}


def _flag(body: dict[str, Any], name: str) -> bool:
    if name not in body:
        return True
    return bool(body.get(name))


def _postprocess_target(video: dict[str, Any]) -> dict[str, Any]:
    # Enhanced files stay at /media/pp-<id>/ on the volume. A stored absolute URL
    # points at a pod that autosleep may already have replaced.
    if video.get("mode") == "enhance":
        return {"url": f"/media/pp-{video['id']}/video.mp4"}
    return {"id": video["id"]}


def _fail_enhance(uid: int, job_id: str, message: str) -> None:
    """Refund a charged enhance once. A second poll sees credits_charged already cleared."""
    with connect(transactional=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT credits_charged FROM videos WHERE id = %s AND user_id = %s FOR UPDATE",
                (job_id, uid),
            )
            row = cur.fetchone()
            if not row:
                return
            charged = int(row[0] or 0)
            cur.execute(
                """UPDATE videos
                   SET state = 'failed', message = %s, credits_charged = 0, updated_at = NOW(),
                       ended_at = COALESCE(ended_at, NOW())
                   WHERE id = %s AND user_id = %s""",
                (message, job_id, uid),
            )
            if charged:
                cur.execute("UPDATE users SET credits = credits + %s WHERE id = %s", (charged, uid))
                cur.execute(
                    "INSERT INTO credit_ledger (user_id, delta, reason) VALUES (%s, %s, %s)",
                    (uid, charged, "enhance_refund"),
                )


async def _enhance_poll(uid: int, job_id: str, video: dict[str, Any], *, missing_ok: bool = False) -> dict[str, Any]:
    try:
        res = await pod_request("GET", "/postprocess/" + job_id)
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Не удалось получить статус улучшения.")
    if res.status_code == 404:
        # A restart can briefly forget the job. The background tracker must not refund that.
        if missing_ok:
            return {"id": job_id, "state": video.get("state") or "queued", "mode": "enhance"}
        _fail_enhance(uid, job_id, "Задача улучшения не найдена.")
        raise HTTPException(status_code=404, detail="Задача улучшения не найдена.")
    if res.status_code >= 400:
        raise HTTPException(status_code=502, detail="Не удалось получить статус улучшения.")
    data = res.json() if res.content else {}
    if not isinstance(data, dict):
        data = {}
    state = data.get("state") or "queued"
    if state in {"failed", "error", "cancelled", "canceled"}:
        _fail_enhance(uid, job_id, data.get("message") or "Не удалось улучшить видео.")
        data = dict(data)
        data["state"] = "failed"
        data["mode"] = "enhance"
        return data
    _update_video_from_status(job_id, data)
    if state == "done":
        url = data.get("url") or f"/media/pp-{job_id}/video.mp4"
        _save_pod_video(uid, job_id, {
            "url": url,
            "downloadUrl": data.get("downloadUrl") or data.get("download_url") or url,
            "poster": data.get("poster"),
            "imageUrl": data.get("imageUrl") or data.get("image_url"),
            "seconds": data.get("seconds") or video.get("seconds"),
        })
        _schedule_archive(job_id, data.get("parts"), media_id=f"pp-{job_id}")
    data = dict(data)
    data["mode"] = "enhance"
    return data


async def _enhance_impl(uid: int, source_id: str, body: dict[str, Any]) -> Any:
    upscale = _flag(body, "upscale")
    interpolate = _flag(body, "interpolate")
    if not upscale and not interpolate:
        raise HTTPException(status_code=400, detail="Выбери чёткость или плавность.")
    source = _load_video(uid, source_id)
    if not source:
        raise HTTPException(status_code=404, detail="Видео не найдено.")
    if source.get("state") != "done" or not (source.get("url") or source.get("id")):
        raise HTTPException(status_code=409, detail="Сначала дождись готового ролика.")
    if fal_backend.is_fal_job(source_id):
        # The pod cannot read files of a video rendered on fal (they are already 32 fps).
        raise HTTPException(status_code=409, detail="Этот ролик сделан на запасном сервере, улучшение для него пока недоступно.")
    if fal_backend.forced():
        # The GPU path is switched off, so improvement must not wake or call RunPod.
        raise HTTPException(status_code=409, detail="Улучшение сейчас недоступно: видеокарта отключена.")
    seconds = max(5, int(source.get("seconds") or 5))
    cost = credit_cost(seconds)
    if gpu_autosleep_enabled():
        blocked = _generate_block(uid, seconds)
        if blocked:
            return blocked
        try:
            awake = await gpu.wake()
        except GpuError:
            return JSONResponse(status_code=503, content={"state": "unavailable", "message": "Сейчас нет свободной видеокарты. Попробуй через пару минут."})
        if awake.get("state") != "ready":
            return JSONResponse(status_code=202, content={
                "state": "waking",
                "etaSeconds": awake.get("etaSeconds"),
                "message": _wake_message(awake.get("etaSeconds") or 0),
            })
    charged = 0
    expected_revenue = 0.0
    with connect(transactional=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT credits, email FROM users WHERE id = %s FOR UPDATE", (uid,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="Войди через Google, чтобы продолжить.")
            credits, email = row
            unlimited = is_free_email(email)
            cur.execute(
                "SELECT delta, reason FROM credit_ledger WHERE user_id = %s ORDER BY id",
                (uid,),
            )
            ledger = [(int(item[0]), item[1]) for item in cur.fetchall()]
            if not unlimited:
                if credits < cost:
                    return JSONResponse(status_code=402, content={
                        "message": f"Не хватает кредитов: нужно {cost}, сейчас {credits}.",
                        "credits": credits,
                        "requiredCredits": cost,
                    })
                expected_revenue = estimate_revenue(ledger, cost, unlimited=False, packs=CREDIT_PACKS)
                cur.execute("UPDATE users SET credits = credits - %s WHERE id = %s", (cost, uid))
                cur.execute(
                    "INSERT INTO credit_ledger (user_id, delta, reason) VALUES (%s, %s, %s)",
                    (uid, -cost, "enhance"),
                )
                charged = cost
    try:
        res = await pod_request("POST", "/postprocess", json={
            **_postprocess_target(source),
            "upscale": upscale,
            "interpolate": interpolate,
        })
        if res.status_code >= 400:
            raise HTTPException(status_code=502, detail="Под не принял улучшение.")
        created = res.json() if res.content else {}
        if not isinstance(created, dict):
            created = {}
        new_id = created.get("id")
        if not new_id or created.get("state") in {"failed", "error", "cancelled", "canceled"}:
            raise HTTPException(status_code=502, detail="Под не принял улучшение.")
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO videos (
                           id, user_id, prompt, seconds, mode, state, message, source_id,
                           started_at, credits_charged, revenue
                       ) VALUES (%s, %s, %s, %s, 'enhance', 'queued', %s, %s, NOW(), %s, %s)
                       ON CONFLICT (id) DO NOTHING""",
                    (
                        str(new_id), uid, source.get("prompt") or "", seconds,
                        "Улучшаю качество", source_id, charged, expected_revenue,
                    ),
                )
    except HTTPException:
        if charged:
            _refund(uid, charged, "enhance_refund")
        raise
    except (httpx.HTTPError, ValueError):
        if charged:
            _refund(uid, charged, "enhance_refund")
        raise HTTPException(status_code=502, detail="Не удалось связаться с генератором.")
    user = fetch_user(uid)
    return {
        "id": str(new_id),
        "sourceId": source_id,
        "credits": user["credits"] if user else None,
        "unlimited": bool(user and is_free_email(user.get("email"))),
        "creditsCharged": charged,
    }


@app.post("/api/videos/{job_id}/enhance")
async def api_enhance(request: Request, job_id: str) -> Any:
    uid = require_user(request)
    body = await request.json()
    if not isinstance(body, dict):
        body = {}
    request_id = _client_request_id(body)
    return await _cached_job(_ENHANCE_REQUESTS, uid, request_id, lambda: _enhance_impl(uid, job_id, body))


def _refund(uid: int, amount: int, reason: str) -> None:
    with connect(transactional=True) as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET credits = credits + %s WHERE id = %s", (amount, uid))
            cur.execute(
                "INSERT INTO credit_ledger (user_id, delta, reason) VALUES (%s, %s, %s)",
                (uid, amount, reason),
            )


async def status_for(uid: int, job_id: str) -> Any:
    video = _load_video(uid, job_id)
    if not video:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    if video.get("mode") == "enhance":
        return await _enhance_poll(uid, job_id, video)
    if fal_backend.is_fal_job(job_id) and video.get("state") in TERMINAL_STATES and video.get("state") != "done":
        return {"state": video.get("state"), "message": video.get("message") or "", "progress": 0, "eta_s": 0,
                "part": 0, "parts": 0, "partUrls": [], "backend": "fal"}
    res = await pod_request("GET", "/status/" + job_id)
    if res.status_code == 404 and fal_backend.is_fal_job(job_id):
        if video.get("state") == "done" and video.get("url"):
            return {"state": "done", "message": "Готово", "progress": 1, "eta_s": 0, "part": 0, "parts": 0,
                    "partUrls": [], "backend": "fal"}
        return await asyncio.to_thread(_fal_job_lost, job_id)
    if res.status_code == 404:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    if res.status_code >= 400:
        raise HTTPException(status_code=res.status_code, detail="Не удалось получить статус.")
    data = res.json()
    if isinstance(data, dict) and fal_backend.is_fal_job(job_id) and data.get("state") == "error":
        await asyncio.to_thread(_update_video_from_status, job_id, data)
        await asyncio.to_thread(_refund_fal_job, job_id)
    if isinstance(data, dict) and data.get("state") == "done":
        if not await _store_ready_video(uid, job_id, data):
            data = {**data, "state": "finishing", "message": "Сохраняю готовый видеофайл…"}
    elif isinstance(data, dict):
        _update_video_from_status(job_id, data)
    if isinstance(data, dict) and data.get("partUrls"):
        data = dict(data)
        data["partUrls"] = [f"/api/media/{job_id}/part/{index + 1}" for index, _ in enumerate(data["partUrls"])]
    if isinstance(data, dict) and isinstance(data.get("stillUrls"), list):
        data = dict(data)
        data["stillUrls"] = [f"/api/media/{job_id}/still/{index + 1}" for index, _ in enumerate(data["stillUrls"][:9])]
    return data


@app.get("/api/status/{job_id}")
async def api_status(request: Request, job_id: str) -> Any:
    return await status_for(require_user(request), job_id)


@app.post("/api/cancel/{job_id}")
async def api_cancel(request: Request, job_id: str) -> Any:
    """Stop a running job. Needs the pod's POST /cancel/{id}; older pods answer 501 so the UI can say so."""
    uid = require_user(request)
    if not _owns(uid, job_id):
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    try:
        res = await pod_request("POST", "/cancel/" + job_id)
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Не удалось связаться с генератором.")
    detail = ""
    try:
        payload = res.json()
        detail = payload.get("detail") if isinstance(payload, dict) else ""
    except Exception:
        payload = None
    if res.status_code == 405 or (res.status_code == 404 and detail == "Not Found"):
        return JSONResponse(status_code=501, content={"supported": False, "message": "Остановка пока недоступна на сервере."})
    if res.status_code == 409:
        return JSONResponse(status_code=409, content={"message": "Ролик уже готов."})
    if res.status_code == 404:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    if res.status_code >= 400:
        raise HTTPException(status_code=res.status_code, detail="Не удалось остановить.")
    _update_video_from_status(job_id, {"state": "canceled", "message": "Остановлено"})
    return {"state": "canceled"}


@app.get("/api/media/{job_id}/still/{number}")
async def api_media_still(request: Request, job_id: str, number: int) -> Response:
    """One of the six «Разбор → Сборка» stills, shown in the chat while the clips render."""
    uid = require_user(request)
    if number < 1 or number > 9 or not _owns(uid, job_id):
        raise HTTPException(status_code=404, detail="Файл не найден.")
    stored = await _stored_media(request, job_id, f"still-{number}", "inline", f"{job_id}-still-{number}.jpg")
    if stored:
        return stored
    source = await _pod_media_url(f"/media/{job_id}/still-{number}.jpg")
    if not source:
        raise PodAsleep("GPU pod is asleep")
    return await _proxy_stream(request, source, "image/jpeg", "inline", f"{job_id}-still-{number}.jpg")


@app.get("/api/media/{job_id}/part/{number}")
async def api_media_part(request: Request, job_id: str, number: int) -> Response:
    """A finished scene of a running job, so the chat can preview it before the full video exists."""
    uid = require_user(request)
    if number < 1 or number > 100 or not _owns(uid, job_id):
        raise HTTPException(status_code=404, detail="Файл не найден.")
    stored = await _stored_media(request, job_id, f"part-{number}", "inline", f"{job_id}-part-{number}.mp4")
    if stored:
        return stored
    source = await _pod_media_url(f"/media/{job_id}/part-{number}.mp4")
    if not source:
        raise PodAsleep("GPU pod is asleep")
    return await _proxy_stream(request, source, "video/mp4", "inline", f"{job_id}-part-{number}.mp4")


@app.get("/api/video/{job_id}")
async def api_video(request: Request, job_id: str) -> Any:
    uid = require_user(request)
    video = _load_video(uid, job_id)
    if not video:
        raise HTTPException(status_code=404, detail="Видео не найдено.")
    needs_file = video.get("state") != "done" or not video.get("url")
    if video.get("mode") == "enhance" and needs_file:
        await _enhance_poll(uid, job_id, video)
        video = _load_video(uid, job_id) or video
    elif needs_file:
        res = await pod_request("GET", "/video/" + job_id)
        if res.status_code == 200:
            data = res.json()
            if isinstance(data, dict) and data.get("url"):
                await asyncio.to_thread(_save_pod_video, uid, job_id, data)
                video = _load_video(uid, job_id) or video
    if video.get("state") == "done":
        media_id = f"pp-{job_id}" if video.get("mode") == "enhance" else None
        _schedule_archive(job_id, media_id=media_id)
    return rewrite_media(video) if video.get("url") else None


@app.get("/api/videos")
async def api_videos(request: Request) -> Any:
    uid = current_user_id(request)
    if not uid:
        return []
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, prompt, seconds, mode, state, url, download_url, poster, image_url, source_id
                   FROM videos WHERE user_id = %s ORDER BY created_at DESC""",
                (uid,),
            )
            rows = cur.fetchall()
    videos = []
    for row in rows:
        item = {
            "id": row[0],
            "prompt": row[1],
            "seconds": row[2],
            "mode": row[3],
            "state": row[4],
            "url": row[5],
            "downloadUrl": row[6],
            "poster": row[7],
            "imageUrl": row[8],
            "source_id": row[9],
        }
        if item["url"]:
            item = rewrite_media(item)
        videos.append(item)
    return videos


@app.delete("/api/videos/{job_id}")
async def api_delete_video(request: Request, job_id: str) -> Response:
    uid = require_user(request)
    if not _owns(uid, job_id):
        raise HTTPException(status_code=404, detail="Видео не найдено.")
    if await asyncio.to_thread(shop.has_delivery_commitment, uid, job_id):
        raise HTTPException(status_code=409, detail="Это видео опубликовано или передано покупателю.")
    try:
        await pod_request("DELETE", "/videos/" + job_id)
    except httpx.HTTPError:
        pass
    copy = archiver.forget(job_id)
    if copy is not None and not copy.done():
        try:
            await copy
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    # The cancelled task can return while upload_file is still in a worker thread.
    await media_store.wait_writes(job_id)
    media_store.remove(job_id)
    await media_store.remote_remove(job_id)
    store = media_store.r2_store()
    if store:
        try:
            await asyncio.to_thread(store.delete_prefix, media_store.r2_prefix(job_id))
        except Exception:
            pass  # orphaned objects are harmless; the DB row is gone so nobody can reach them
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM videos WHERE id = %s AND user_id = %s", (job_id, uid))
    return Response(status_code=204)


def media_access_url(job_id: str, kind: str = "download", ttl: int = 6 * 3600) -> str:
    """Short-lived link an assistant can hand to the user. The signature is not a login token."""
    exp = int(time.time()) + ttl
    sig = hmac.new(SESSION_SECRET.encode(), f"{job_id}:{kind}:{exp}".encode(), hashlib.sha256).hexdigest()
    return f"{PUBLIC_BASE_URL}/api/media/{job_id}/{kind}?exp={exp}&sig={sig}"


def media_access_ok(job_id: str, kind: str, exp: str | None, sig: str | None) -> bool:
    try:
        exp_i = int(exp or "")
    except (TypeError, ValueError):
        return False
    now = int(time.time())
    if not sig or not SESSION_SECRET or exp_i < now or exp_i > now + 7 * 24 * 3600:
        return False
    expected = hmac.new(SESSION_SECRET.encode(), f"{job_id}:{kind}:{exp_i}".encode(), hashlib.sha256).hexdigest()
    try:
        return hmac.compare_digest(expected, sig)
    except ValueError:
        return False


def _load_video_any(job_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, prompt, seconds, mode, state, message, url, download_url, poster, image_url, source_id
                   FROM videos WHERE id = %s""",
                (job_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0], "prompt": row[1], "seconds": row[2], "mode": row[3], "state": row[4],
        "message": row[5], "url": row[6], "download_url": row[7], "poster": row[8],
        "image_url": row[9], "source_id": row[10],
    }


@app.get("/api/media/{job_id}/{kind}")
async def api_media(request: Request, job_id: str, kind: str) -> Response:
    if media_access_ok(job_id, kind, request.query_params.get("exp"), request.query_params.get("sig")):
        video = _load_video_any(job_id)
    else:
        uid = require_user(request)
        video = _load_video(uid, job_id)
    if not video:
        raise HTTPException(status_code=404, detail="Видео не найдено.")
    return await _serve_video_media(request, job_id, kind, video)


async def _serve_video_media(request: Request, job_id: str, kind: str, video: dict) -> Response:
    media_id = f"pp-{job_id}" if video.get("mode") == "enhance" else job_id
    mapping = {
        "video": ("url", f"/media/{media_id}/video.mp4", "video/mp4", "inline"),
        "download": ("download_url", f"/media/{media_id}/video.mp4", "video/mp4", "attachment"),
        "poster": ("poster", f"/media/{media_id}/poster.jpg", "image/jpeg", "inline"),
        "image": ("image_url", f"/media/{media_id}/image.png", "image/png", "inline"),
    }
    if kind not in mapping:
        raise HTTPException(status_code=404, detail="Файл не найден.")
    field, fallback, content_type, disposition = mapping[kind]
    stored = await _stored_media(request, job_id, kind, disposition, f'{job_id}.{"mp4" if "mp4" in content_type else kind}')
    if stored:
        return stored
    if fal_backend.is_fal_job(job_id):
        source = await _pod_media_url(fallback)
        return await _proxy_stream(request, source, content_type, disposition, f'{job_id}.{"mp4" if "mp4" in content_type else kind}')
    base = POD_API_BASE
    if gpu_autosleep_enabled():
        try:
            base = await gpu.ready_base() or ""
        except (GpuError, httpx.HTTPError, ValueError):
            base = ""
    source = video.get(field) or (base + fallback)
    if source.startswith("/"):
        source = base + source if source.startswith("/media/") else PUBLIC_BASE_URL + source
        if source.startswith(PUBLIC_BASE_URL):
            source = base + fallback
    if gpu_autosleep_enabled():
        if base:
            source = rebase_pod_url(source, base)
        else:
            # Pod asleep: read the file straight from the network volume (RunPod S3 API).
            # Enhanced clips are stored under t2v/out/pp-<id>/, not the studio job id.
            key = media_key(media_id, kind)
            source = presign_get(key) if key else None
            if not source:
                raise PodAsleep("GPU pod is asleep")
    return await _proxy_stream(request, source, content_type, disposition, f'{job_id}.{"mp4" if "mp4" in content_type else kind}')


async def _proxy_stream(request: Request, source: str, content_type: str, disposition: str, filename: str, *,
                        extra_headers: dict[str, str] | None = None, missing_ok: bool = False,
                        cache: str | None = None) -> StreamingResponse | None:
    headers = dict(extra_headers or {})
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header
    client = httpx.AsyncClient(timeout=60.0, follow_redirects=True)
    try:
        req = client.build_request("GET", source, headers=headers)
        res = await client.send(req, stream=True)
    except httpx.HTTPError:
        await client.aclose()
        if missing_ok:
            return None
        raise HTTPException(status_code=502, detail="Не удалось получить файл.")
    if missing_ok and (res.status_code == 404 or res.status_code >= 500):
        await res.aclose()
        await client.aclose()
        return None
    if res.status_code >= 400:
        await res.aclose()
        await client.aclose()
        raise HTTPException(status_code=res.status_code, detail="Файл недоступен.")
    out_headers = {
        "Content-Type": res.headers.get("content-type", content_type),
        "Content-Disposition": res.headers.get("content-disposition")
        or f'{disposition}; filename="{filename}"',
    }
    if res.headers.get("content-length"):
        out_headers["Content-Length"] = res.headers["content-length"]
    if res.headers.get("content-range"):
        out_headers["Content-Range"] = res.headers["content-range"]
    if res.headers.get("accept-ranges"):
        out_headers["Accept-Ranges"] = res.headers["accept-ranges"]
    if cache:
        out_headers["Cache-Control"] = cache

    async def stream():
        try:
            async for chunk in res.aiter_bytes():
                yield chunk
        finally:
            await res.aclose()
            await client.aclose()

    return StreamingResponse(stream(), status_code=res.status_code, headers=out_headers, media_type=content_type)


@app.get("/api/payments")
def api_payments(request: Request) -> dict[str, Any]:
    uid = require_user(request)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT created_at, delta, reason, stripe_session_id
                   FROM credit_ledger
                   WHERE user_id = %s
                     AND reason LIKE 'stripe:%%'
                     AND stripe_session_id IS NOT NULL
                   ORDER BY created_at DESC, id DESC""",
                (uid,),
            )
            rows = cur.fetchall()
    return {"payments": payments_from_ledger(rows)}


@app.get("/api/credits/packs")
def api_packs(request: Request) -> dict[str, Any]:
    uid = current_user_id(request)
    row = fetch_user(uid) if uid else None
    dummy = {"id": 0, "email": None, "name": None, "picture": None, "credits": 0}
    return {"packs": public_user(row or dummy)["packs"], "credits": (row or dummy)["credits"]}


@app.post("/api/credits/checkout")
async def api_checkout(request: Request) -> dict[str, str]:
    uid = require_user(request)
    body = await request.json()
    pack_id = str(body.get("pack") or "")
    pack = CREDIT_PACKS.get(pack_id)
    if not pack:
        raise HTTPException(status_code=400, detail="Неизвестный пакет кредитов.")
    price_id = os.environ.get(pack["env"], "")
    if not STRIPE_SECRET_KEY or not STRIPE_WEBHOOK_SECRET or not price_id:
        raise HTTPException(
            status_code=503,
            detail="Оплата временно недоступна. Настройки Stripe ещё не подключены.",
        )
    import stripe
    user = fetch_user(uid)
    if not user:
        raise HTTPException(status_code=401, detail="Войди через Google, чтобы продолжить.")
    log = logging.getLogger("uvicorn.error")
    try:
        price = await asyncio.to_thread(stripe.Price.retrieve, price_id, api_key=STRIPE_SECRET_KEY)
    except stripe.StripeError as exc:
        log.warning("Stripe price lookup failed: pack=%s type=%s status=%s", pack_id, type(exc).__name__, exc.http_status)
        raise HTTPException(status_code=502, detail="Stripe не смог подтвердить цену пакета. Оплата не открыта.") from exc
    if (not price.get("active") or price.get("type") != "one_time"
            or price.get("unit_amount") != pack["amount"] or price.get("currency") != pack["currency"]
            or not stripe_livemode_allowed(price.get("livemode"), STRIPE_SECRET_KEY)):
        log.warning("Stripe price configuration does not match Studio pack=%s", pack_id)
        raise HTTPException(status_code=503, detail="Цена пакета в Stripe требует проверки. Оплата не открыта.")
    try:
        session = await asyncio.to_thread(
            stripe.checkout.Session.create,
            api_key=STRIPE_SECRET_KEY,
            mode="payment",
            success_url=PUBLIC_BASE_URL + "/?credits=success",
            cancel_url=PUBLIC_BASE_URL + "/?credits=cancel",
            customer_email=user.get("email") or None,
            line_items=[{"price": price_id, "quantity": 1}],
            metadata={"user_id": str(uid), "pack": pack_id, "credits": str(pack["credits"])},
            client_reference_id=str(uid),
        )
    except stripe.StripeError as exc:
        log.warning("Stripe checkout failed: pack=%s type=%s status=%s", pack_id, type(exc).__name__, exc.http_status)
        raise HTTPException(status_code=502, detail="Stripe не смог открыть оплату. Попробуй позже.") from exc
    if not session.url:
        raise HTTPException(status_code=502, detail="Stripe не вернул ссылку на оплату.")
    return {"url": session.url}


@app.post("/api/stripe/webhook")
async def api_stripe_webhook(request: Request) -> dict[str, bool]:
    if not STRIPE_SECRET_KEY or not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Webhook Stripe не настроен.")
    import stripe
    payload = await request.body()
    signature = request.headers.get("stripe-signature", "")
    try:
        event = stripe.Webhook.construct_event(payload, signature, STRIPE_WEBHOOK_SECRET)
    except Exception:
        raise HTTPException(status_code=400, detail="Неверная подпись webhook.")
    if event["type"] not in {
        "checkout.session.completed", "checkout.session.async_payment_succeeded",
    }:
        return {"ok": True}
    if not stripe_livemode_allowed(event.get("livemode"), STRIPE_SECRET_KEY):
        return {"ok": True}
    session = event["data"]["object"]
    if session.get("mode") != "payment" or session.get("payment_status") != "paid":
        return {"ok": True}
    metadata = session.get("metadata") or {}
    if metadata.get("shop_checkout"):
        if (event.get("livemode") is True and session.get("currency") == "usd"
                and session.get("id") and session.get("client_reference_id") and session.get("amount_total")):
            if not shop.fulfill(session):
                raise HTTPException(status_code=500, detail="Покупка не записана.")
        return {"ok": True}
    pack_id = metadata.get("pack")
    pack = CREDIT_PACKS.get(pack_id)
    session_id = session.get("id")
    try:
        uid = int(metadata.get("user_id") or 0)
    except (TypeError, ValueError):
        return {"ok": True}
    if (uid <= 0 or not session_id or not pack
            or session.get("client_reference_id") != str(uid)
            or session.get("amount_total") != pack["amount"]
            or session.get("currency") != pack["currency"]):
        return {"ok": True}
    credits = pack["credits"]
    with connect(transactional=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO credit_ledger (user_id, delta, reason, stripe_session_id)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (stripe_session_id) DO NOTHING RETURNING id""",
                (uid, credits, "stripe:" + pack_id, session_id),
            )
            if cur.fetchone():
                cur.execute("UPDATE users SET credits = credits + %s WHERE id = %s", (credits, uid))
    return {"ok": True}


def _owns(uid: int, job_id: str) -> bool:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM videos WHERE id = %s AND user_id = %s", (job_id, uid))
            return cur.fetchone() is not None


def _load_video(uid: int, job_id: str) -> dict[str, Any] | None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, prompt, seconds, mode, state, message, url, download_url, poster, image_url, source_id
                   FROM videos WHERE id = %s AND user_id = %s""",
                (job_id, uid),
            )
            row = cur.fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "prompt": row[1],
        "seconds": row[2],
        "mode": row[3],
        "state": row[4],
        "message": row[5],
        "url": row[6],
        "download_url": row[7],
        "poster": row[8],
        "image_url": row[9],
        "source_id": row[10],
    }


def _update_video_from_status(job_id: str, status: dict[str, Any]) -> None:
    state = (status or {}).get("state")
    message = (status or {}).get("message")
    if not state:
        return
    terminal = state in TERMINAL_STATES
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT started_at, ended_at FROM videos WHERE id = %s",
                (job_id,),
            )
            row = cur.fetchone()
            started_at = row[0] if row else None
            ended_at = row[1] if row else None
            if terminal and ended_at is None:
                ended_at = datetime.now(timezone.utc)
            if (status or {}).get("backend") == "fal":
                # fal bills per request, not per GPU hour: store what this job spent there.
                gpu_seconds = None
                fal_cost = (status or {}).get("falCostUsd")
                compute_cost = float(fal_cost) if isinstance(fal_cost, (int, float)) and fal_cost > 0 else None
            else:
                gpu_seconds = gpu_seconds_from_status(status, started_at, ended_at)
                compute_cost = compute_gpu_cost(gpu_seconds, GPU_COST_PER_HOUR) if gpu_seconds is not None else None
            cur.execute(
                """UPDATE videos
                   SET state = %s,
                       message = %s,
                       updated_at = NOW(),
                       ended_at = CASE WHEN %s THEN COALESCE(ended_at, %s) ELSE ended_at END,
                       gpu_seconds = COALESCE(%s, gpu_seconds),
                       compute_cost = COALESCE(%s, compute_cost)
                   WHERE id = %s""",
                (state, message, terminal, ended_at, gpu_seconds, compute_cost, job_id),
            )


def _save_pod_video(uid: int, job_id: str, data: dict[str, Any]) -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE videos
                   SET state = 'done',
                       url = %s,
                       download_url = %s,
                       poster = %s,
                       image_url = %s,
                       prompt = COALESCE(NULLIF(%s, ''), prompt),
                       seconds = COALESCE(%s, seconds),
                       updated_at = NOW()
                   WHERE id = %s AND user_id = %s""",
                (
                    data.get("url"),
                    data.get("downloadUrl") or data.get("download_url"),
                    data.get("poster"),
                    data.get("imageUrl") or data.get("image_url"),
                    data.get("prompt") or "",
                    data.get("seconds"),
                    job_id,
                    uid,
                ),
            )


def _safe_file(path: str) -> Path | None:
    if not path or path.startswith("api/") or path.startswith("auth/"):
        return None
    candidate = (FRONTEND_DIR / path).resolve()
    try:
        candidate.relative_to(FRONTEND_DIR)
    except ValueError:
        return None
    if candidate.is_file():
        return candidate
    return None


@app.get("/api/owner/costs")
def api_owner_costs(request: Request) -> dict[str, Any]:
    require_owner(request)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT v.id, v.user_id, u.email, v.seconds, v.mode, v.state,
                          v.started_at, v.ended_at, v.created_at, v.gpu_seconds,
                          v.credits_charged, v.compute_cost, v.revenue
                   FROM videos v
                   JOIN users u ON u.id = v.user_id
                   ORDER BY COALESCE(v.started_at, v.created_at) DESC"""
            )
            rows = cur.fetchall()
    videos = []
    for row in rows:
        compute_cost = float(row[11] or 0)
        revenue = float(row[12] or 0)
        video_seconds = int(row[3] or 0)
        item = {
            "id": row[0],
            "user_id": row[1],
            "email": row[2],
            "video_seconds": video_seconds,
            "mode": row[4],
            "state": row[5],
            "started_at": row[6].isoformat() if row[6] else None,
            "ended_at": row[7].isoformat() if row[7] else None,
            "created_at": row[8].isoformat() if row[8] else None,
            "gpu_seconds": float(row[9]) if row[9] is not None else None,
            "credits_charged": int(row[10] or 0),
            "compute_cost": round(compute_cost, 6),
            "revenue": round(revenue, 6),
            "margin": round(revenue - compute_cost, 6),
            "avg_cost_per_5s": avg_cost_per_5s(compute_cost, video_seconds),
        }
        videos.append(item)
    day_rows = []
    for video in videos:
        started = datetime.fromisoformat(video["started_at"]) if video["started_at"] else None
        created = datetime.fromisoformat(video["created_at"]) if video["created_at"] else None
        day_rows.append({**video, "started_at": started, "created_at": created})
    days = summarize_days(day_rows)
    totals = {
        "videos": len(videos),
        "video_seconds": sum(v["video_seconds"] for v in videos),
        "gpu_seconds": round(sum(v["gpu_seconds"] or 0 for v in videos), 3),
        "credits_charged": sum(v["credits_charged"] for v in videos),
        "compute_cost": round(sum(v["compute_cost"] for v in videos), 6),
        "revenue": round(sum(v["revenue"] for v in videos), 6),
    }
    totals["margin"] = round(totals["revenue"] - totals["compute_cost"], 6)
    totals["avg_cost_per_5s"] = avg_cost_per_5s(totals["compute_cost"], totals["video_seconds"])
    return {
        "gpu_cost_per_hour": GPU_COST_PER_HOUR,
        "currency": "usd",
        "timezone": "Europe/Berlin",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "idle_note": (
            "Простой пода — отдельная стоимость, она не входит в себестоимость роликов. "
            "Чтобы показать суточную аренду пода и сравнить её с GPU-секундами роликов, "
            "нужен RUNPOD_API_KEY (GraphQL: pod runtime / uptime). Сейчас ключа в сервисе нет, "
            "а публичный API пода этих данных не отдаёт."
        ),
        "pod_uptime_cost": None,
        "videos": videos,
        "days": days,
        "totals": totals,
    }


@app.get("/owner")
def owner_page(request: Request) -> FileResponse:
    uid = current_user_id(request)
    if not uid:
        return RedirectResponse("/auth/google", status_code=302)
    user = fetch_user(uid)
    if not user or not is_free_email(user.get("email")):
        raise HTTPException(status_code=403, detail="Недостаточно прав.")
    return FileResponse(OWNER_DIR / "owner.html")


def _build_id() -> str:
    """Identifies the deployed frontend: the git commit on Render, else the newest file's mtime."""
    commit = (os.environ.get("RENDER_GIT_COMMIT") or "").strip()
    if commit:
        return commit[:8]
    try:
        newest = max((f.stat().st_mtime_ns for f in FRONTEND_DIR.glob("*") if f.is_file()), default=0)
    except OSError:
        newest = 0
    return format(newest // 1_000_000, "x")


NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}
_SHELL_FILES = (".html", ".js", ".css", ".json", ".webmanifest")


def _frontend_file(file: Path) -> Response:
    """Serve the app shell so a phone never reuses a stale copy: always revalidate, and stamp
    the asset URLs with the build id (index.html -> style.css?v=, app.js?v=; app.js -> api.js?v=)."""
    build = _build_id()
    if file.name in ("index.html", "app.js"):
        text = file.read_text(encoding="utf-8")
        if file.name == "index.html":
            text = text.replace('href="style.css"', f'href="style.css?v={build}"').replace('src="app.js"', f'src="app.js?v={build}"')
        else:
            text = text.replace("from './api.js'", f"from './api.js?v={build}'")
        media = "text/html" if file.suffix == ".html" else "text/javascript"
        return Response(text, media_type=media, headers=NO_CACHE)
    if file.suffix in _SHELL_FILES:
        return FileResponse(file, headers=NO_CACHE)
    return FileResponse(file)


import mcp_http

mcp_http.install(app)

import shop

app.include_router(shop.router)


@app.get("/shop")
def shop_page() -> Response:
    return _frontend_file(FRONTEND_DIR / "shop.html")


@app.get("/")
def index() -> Response:
    return _frontend_file(FRONTEND_DIR / "index.html")


@app.get("/{path:path}")
def static_or_spa(path: str) -> Response:
    if (
        path.startswith("api/") or path.startswith("auth/") or path.startswith("oauth/")
        or path.startswith(".well-known/") or path == "mcp" or path.startswith("mcp/")
        or path == "owner" or path.startswith("owner/")
    ):
        raise HTTPException(status_code=404, detail="Not found")
    file = _safe_file(path)
    if file:
        return _frontend_file(file)
    return _frontend_file(FRONTEND_DIR / "index.html")


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
    message = exc.detail if isinstance(exc.detail, str) else "Ошибка запроса"
    return JSONResponse({"error": message, "message": message}, status_code=exc.status_code)
