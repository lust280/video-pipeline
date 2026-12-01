"""Video Studio auth, credits and pod-API proxy.

Serves the existing frontend and exposes /auth/* and /api/* on the same origin
so Google OAuth can use https://video.klarraumapp.com/auth/google/callback.
"""

from __future__ import annotations

import json
import math
import os
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
import psycopg
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

POD_API_BASE = os.environ.get("POD_API_BASE", "https://4x64rlqm554zsm-19123.proxy.runpod.net").rstrip("/")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "https://video.klarraumapp.com").rstrip("/")
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET", "")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
WELCOME_CREDITS = int(os.environ.get("WELCOME_CREDITS", "3"))
COOKIE_NAME = "vs_session"
COOKIE_MAX_AGE = 60 * 60 * 24 * 30
FRONTEND_DIR = Path(os.environ.get("FRONTEND_DIR") or (Path(__file__).resolve().parent.parent / "frontend")).resolve()

STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
CREDIT_PACKS = {
    "starter": {"credits": 10, "amount": 499, "currency": "usd", "name": "10 кредитов", "env": "STRIPE_PRICE_STARTER"},
    "studio": {"credits": 50, "amount": 1999, "currency": "usd", "name": "50 кредитов", "env": "STRIPE_PRICE_STUDIO"},
    "pro": {"credits": 100, "amount": 3499, "currency": "usd", "name": "100 кредитов", "env": "STRIPE_PRICE_PRO"},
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
CREATE TABLE IF NOT EXISTS credit_ledger (
    id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    delta INTEGER NOT NULL,
    reason TEXT NOT NULL,
    stripe_session_id TEXT UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


def credit_cost(seconds: int) -> int:
    return max(1, math.ceil(max(5, int(seconds or 5)) / 5))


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


def connect():
    return psycopg.connect(DATABASE_URL, autocommit=True)


def ensure_schema() -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(SCHEMA)


def set_session(response: Response, user_id: int) -> None:
    token = signer().dumps({"uid": user_id})
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        secure=PUBLIC_BASE_URL.startswith("https://"),
        samesite="lax",
        path="/",
    )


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
        "packs": [
            {
                "id": key,
                "name": pack["name"],
                "credits": pack["credits"],
                "amount": pack["amount"],
                "currency": pack["currency"],
                "available": bool(os.environ.get(pack["env"]) and STRIPE_SECRET_KEY),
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
    return out


async def pod_request(method: str, path: str, **kwargs: Any) -> httpx.Response:
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        return await client.request(method, POD_API_BASE + path, **kwargs)


app = FastAPI(title="Video Studio API", docs_url=None, redoc_url=None)


@app.on_event("startup")
def startup() -> None:
    require_config()
    ensure_schema()


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "public_base": PUBLIC_BASE_URL}


@app.get("/auth/google")
def auth_google() -> RedirectResponse:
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
                       VALUES (%s, %s, %s, %s, %s) RETURNING id""",
                    (google_id, email, name, picture, WELCOME_CREDITS),
                )
                user_id = cur.fetchone()[0]
                if WELCOME_CREDITS:
                    cur.execute(
                        "INSERT INTO credit_ledger (user_id, delta, reason) VALUES (%s, %s, %s)",
                        (user_id, WELCOME_CREDITS, "welcome"),
                    )
    response = RedirectResponse(PUBLIC_BASE_URL + "/", status_code=302)
    set_session(response, user_id)
    response.delete_cookie("vs_oauth_state", path="/")
    return response


@app.post("/auth/logout")
def auth_logout() -> Response:
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE_NAME, path="/")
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


@app.post("/api/generate")
async def api_generate(request: Request) -> Any:
    uid = require_user(request)
    body = await request.json()
    seconds = max(5, int(body.get("seconds") or 5))
    cost = credit_cost(seconds)
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT credits, email FROM users WHERE id = %s FOR UPDATE", (uid,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=401, detail="Войди через Google, чтобы продолжить.")
            credits, email = row
            unlimited = is_free_email(email)
            if not unlimited:
                if credits < cost:
                    raise HTTPException(
                        status_code=402,
                        detail=f"Не хватает кредитов: нужно {cost}, сейчас {credits}.",
                    )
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
    payload = {
        "prompt": body.get("prompt"),
        "seconds": seconds,
        "image": body.get("image"),
    }
    if body.get("mode") and body.get("mode") != "video":
        payload["mode"] = body.get("mode")
    if body.get("before"):
        payload["before"] = body.get("before")
    if body.get("after"):
        payload["after"] = body.get("after")
    try:
        res = await pod_request("POST", "/generate", json=payload)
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
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO videos (id, user_id, prompt, seconds, mode, state, message)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (id) DO UPDATE SET user_id = EXCLUDED.user_id, prompt = EXCLUDED.prompt""",
                (job_id, uid, body.get("prompt"), seconds, body.get("mode") or "video", "queued", "Принято"),
            )
    user = fetch_user(uid)
    return {"id": job_id, "credits": user["credits"], "unlimited": is_free_email(user.get("email"))}


def _refund(uid: int, amount: int, reason: str) -> None:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET credits = credits + %s WHERE id = %s", (amount, uid))
            cur.execute(
                "INSERT INTO credit_ledger (user_id, delta, reason) VALUES (%s, %s, %s)",
                (uid, amount, reason),
            )


@app.get("/api/status/{job_id}")
async def api_status(request: Request, job_id: str) -> Any:
    uid = require_user(request)
    if not _owns(uid, job_id):
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    res = await pod_request("GET", "/status/" + job_id)
    if res.status_code == 404:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    if res.status_code >= 400:
        raise HTTPException(status_code=res.status_code, detail="Не удалось получить статус.")
    data = res.json()
    _update_video_from_status(job_id, data)
    if isinstance(data, dict) and data.get("state") == "done":
        video_res = await pod_request("GET", "/video/" + job_id)
        if video_res.status_code == 200:
            _save_pod_video(uid, job_id, video_res.json() or {})
    if isinstance(data, dict) and data.get("partUrls"):
        data = dict(data)
        data["partUrls"] = [f"/api/media/{job_id}/video" for _ in data["partUrls"]]
    return data


@app.get("/api/video/{job_id}")
async def api_video(request: Request, job_id: str) -> Any:
    uid = require_user(request)
    video = _load_video(uid, job_id)
    if not video:
        raise HTTPException(status_code=404, detail="Видео не найдено.")
    if video.get("state") != "done":
        res = await pod_request("GET", "/video/" + job_id)
        if res.status_code == 200:
            data = res.json() or {}
            _save_pod_video(uid, job_id, data)
            video = _load_video(uid, job_id) or video
    return rewrite_media(video) if video.get("state") == "done" or video.get("url") else None


@app.get("/api/videos")
async def api_videos(request: Request) -> Any:
    uid = current_user_id(request)
    if not uid:
        return []
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT id, prompt, seconds, mode, state, url, download_url, poster, image_url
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
        }
        if item["state"] == "done" and item["url"]:
            videos.append(rewrite_media(item))
    return videos


@app.delete("/api/videos/{job_id}")
async def api_delete_video(request: Request, job_id: str) -> Response:
    uid = require_user(request)
    if not _owns(uid, job_id):
        raise HTTPException(status_code=404, detail="Видео не найдено.")
    try:
        await pod_request("DELETE", "/videos/" + job_id)
    except httpx.HTTPError:
        pass
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM videos WHERE id = %s AND user_id = %s", (job_id, uid))
    return Response(status_code=204)


@app.get("/api/media/{job_id}/{kind}")
async def api_media(request: Request, job_id: str, kind: str) -> StreamingResponse:
    uid = require_user(request)
    video = _load_video(uid, job_id)
    if not video:
        raise HTTPException(status_code=404, detail="Видео не найдено.")
    mapping = {
        "video": ("url", f"/media/{job_id}/video.mp4", "video/mp4", "inline"),
        "download": ("download_url", f"/media/{job_id}/download.mp4", "video/mp4", "attachment"),
        "poster": ("poster", f"/media/{job_id}/poster.jpg", "image/jpeg", "inline"),
        "image": ("image_url", f"/media/{job_id}/image.png", "image/png", "inline"),
    }
    if kind not in mapping:
        raise HTTPException(status_code=404, detail="Файл не найден.")
    field, fallback, content_type, disposition = mapping[kind]
    source = video.get(field) or (POD_API_BASE + fallback)
    if source.startswith("/"):
        source = POD_API_BASE + source if source.startswith("/media/") else PUBLIC_BASE_URL + source
        if source.startswith(PUBLIC_BASE_URL):
            source = POD_API_BASE + fallback
    headers = {}
    range_header = request.headers.get("range")
    if range_header:
        headers["Range"] = range_header
    client = httpx.AsyncClient(timeout=60.0, follow_redirects=True)
    try:
        req = client.build_request("GET", source, headers=headers)
        res = await client.send(req, stream=True)
    except httpx.HTTPError:
        await client.aclose()
        raise HTTPException(status_code=502, detail="Не удалось получить файл.")
    if res.status_code >= 400:
        await res.aclose()
        await client.aclose()
        raise HTTPException(status_code=res.status_code, detail="Файл недоступен.")
    out_headers = {
        "Content-Type": res.headers.get("content-type", content_type),
        "Content-Disposition": res.headers.get("content-disposition")
        or f'{disposition}; filename="{job_id}.{"mp4" if "mp4" in content_type else kind}"',
    }
    if res.headers.get("content-length"):
        out_headers["Content-Length"] = res.headers["content-length"]
    if res.headers.get("content-range"):
        out_headers["Content-Range"] = res.headers["content-range"]
    if res.headers.get("accept-ranges"):
        out_headers["Accept-Ranges"] = res.headers["accept-ranges"]

    async def stream():
        try:
            async for chunk in res.aiter_bytes():
                yield chunk
        finally:
            await res.aclose()
            await client.aclose()

    return StreamingResponse(stream(), status_code=res.status_code, headers=out_headers, media_type=content_type)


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
    if not STRIPE_SECRET_KEY or not price_id:
        raise HTTPException(
            status_code=503,
            detail="Оплата ещё не настроена: нужен тестовый ключ Stripe и цены пакетов.",
        )
    import stripe
    stripe.api_key = STRIPE_SECRET_KEY
    user = fetch_user(uid)
    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            success_url=PUBLIC_BASE_URL + "/?credits=success",
            cancel_url=PUBLIC_BASE_URL + "/?credits=cancel",
            customer_email=user.get("email") or None,
            line_items=[{"price": price_id, "quantity": 1}],
            metadata={"user_id": str(uid), "pack": pack_id, "credits": str(pack["credits"])},
            client_reference_id=str(uid),
        )
    except Exception:
        raise HTTPException(status_code=502, detail="Не удалось создать оплату Stripe.")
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
    if event["type"] not in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
        return {"ok": True}
    session = event["data"]["object"]
    if session.get("payment_status") not in {"paid", "no_payment_required"} and event["type"] != "checkout.session.completed":
        return {"ok": True}
    metadata = session.get("metadata") or {}
    try:
        uid = int(metadata.get("user_id") or session.get("client_reference_id") or 0)
        credits = int(metadata.get("credits") or 0)
    except (TypeError, ValueError):
        return {"ok": True}
    session_id = session.get("id")
    if not uid or credits <= 0 or not session_id:
        return {"ok": True}
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM credit_ledger WHERE stripe_session_id = %s", (session_id,))
            if cur.fetchone():
                return {"ok": True}
            cur.execute(
                """INSERT INTO credit_ledger (user_id, delta, reason, stripe_session_id)
                   VALUES (%s, %s, %s, %s)""",
                (uid, credits, "stripe:" + str(metadata.get("pack") or "pack"), session_id),
            )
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
                """SELECT id, prompt, seconds, mode, state, message, url, download_url, poster, image_url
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
    }


def _update_video_from_status(job_id: str, status: dict[str, Any]) -> None:
    state = (status or {}).get("state")
    message = (status or {}).get("message")
    if not state:
        return
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE videos SET state = %s, message = %s, updated_at = NOW() WHERE id = %s",
                (state, message, job_id),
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


@app.get("/")
def index() -> FileResponse:
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/{path:path}")
def static_or_spa(path: str) -> FileResponse:
    if path.startswith("api/") or path.startswith("auth/"):
        raise HTTPException(status_code=404, detail="Not found")
    file = _safe_file(path)
    if file:
        return FileResponse(file)
    return FileResponse(FRONTEND_DIR / "index.html")


@app.exception_handler(HTTPException)
async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
    message = exc.detail if isinstance(exc.detail, str) else "Ошибка запроса"
    return JSONResponse({"error": message, "message": message}, status_code=exc.status_code)
