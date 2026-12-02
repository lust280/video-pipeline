"""Remote MCP endpoint for Klarraum Video Studio.

Streamable HTTP comes from the official Python MCP SDK. OAuth 2.1 and personal
access tokens live in mcp_auth and map every call onto the signed-in account.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from typing import Any
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware, get_access_token
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AnyHttpUrl
from starlette.middleware.authentication import AuthenticationMiddleware

import mcp_auth

studio = MCPServer(
    "Klarraum Video Studio",
    instructions=(
        "Make videos on the signed-in Klarraum account. plan_video is free. "
        "create_video and enhance_video spend the account's credits: 1 credit per started 5 seconds. "
        "Accounts on the studio's free list are not charged. Jobs appear in that account's studio."
    ),
)

_OAUTH = {"securitySchemes": [{"type": "oauth2", "scopes": ["video"]}]}
_READ = {"securitySchemes": [{"type": "oauth2", "scopes": ["video"]}], "readOnly": True}


def _uid() -> int:
    token = get_access_token()
    if token is None or not token.subject:
        raise ValueError("Нужен вход в Klarraum.")
    return int(token.subject)


def _aspect_note(aspect: str | None, mode: str) -> str:
    # Transform keeps the prompt the studio already sends. Aspect is only a hint for a normal clip.
    if mode == "transform":
        return ""
    notes = {"9:16": "Кадр вертикальный, 9:16.", "16:9": "Кадр горизонтальный, 16:9.", "1:1": "Кадр квадратный, 1:1."}
    return notes.get((aspect or "").strip(), "")


def _image_url(value: str | None) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or len(text) > 2000:
        raise ValueError("Адрес картинки должен быть https-ссылкой.")
    return text


def _stable_request_id(*parts: object) -> str:
    raw = "\n".join("" if part is None else str(part) for part in parts)
    return "mcp" + hashlib.sha256(raw.encode()).hexdigest()[:40]


async def _call_generate(uid: int, body: dict[str, Any]) -> dict[str, Any]:
    from main import HTTPException as StudioHTTP
    from main import _GENERATE_REQUESTS, _cached_job, _generate_impl, remember_workspace_job

    try:
        result = await _cached_job(_GENERATE_REQUESTS, uid, body.get("client_request_id"), lambda: _generate_impl(uid, body))
    except StudioHTTP as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "Не удалось создать видео."
        raise ValueError(detail) from exc
    if isinstance(result, JSONResponse):
        try:
            payload = json.loads(result.body)
        except (TypeError, ValueError):
            payload = {}
        message = payload.get("message") or "Генерация не запустилась."
        if result.status_code == 202:
            return {"state": "waking", "message": message, "etaSeconds": payload.get("etaSeconds")}
        raise ValueError(message)
    job_id = str(result.get("id") or "")
    if job_id:
        await asyncio.to_thread(
            remember_workspace_job, uid, job_id, str(body.get("prompt") or ""), int(result.get("seconds") or body.get("seconds") or 5),
            str(body.get("mode") or "video"),
        )
    return {
        "id": job_id,
        "seconds": result.get("seconds"),
        "credits": result.get("credits"),
        "unlimited": result.get("unlimited"),
        "state": "queued",
    }


async def _call_enhance(uid: int, job_id: str, upscale: bool, smooth: bool) -> dict[str, Any]:
    from main import HTTPException as StudioHTTP
    from main import _ENHANCE_REQUESTS, _cached_job, _enhance_impl, _load_video, remember_workspace_job

    request_id = _stable_request_id("enhance", uid, job_id, upscale, smooth)
    try:
        result = await _cached_job(_ENHANCE_REQUESTS, uid, request_id, lambda: _enhance_impl(uid, job_id, {
            "upscale": upscale,
            "interpolate": smooth,
            "client_request_id": request_id,
        }))
    except StudioHTTP as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "Не удалось улучшить видео."
        raise ValueError(detail) from exc
    if isinstance(result, JSONResponse):
        try:
            payload = json.loads(result.body)
        except (TypeError, ValueError):
            payload = {}
        message = payload.get("message") or "Улучшение не запустилось."
        if result.status_code == 202:
            return {"state": "waking", "message": message, "etaSeconds": payload.get("etaSeconds")}
        raise ValueError(message)
    new_id = str(result.get("id") or "")
    source = await asyncio.to_thread(_load_video, uid, job_id)
    prompt = (source or {}).get("prompt") or "Улучшенное видео"
    seconds = int((source or {}).get("seconds") or 5)
    if new_id:
        await asyncio.to_thread(remember_workspace_job, uid, new_id, prompt, seconds, "enhance")
    return {
        "id": new_id,
        "sourceId": result.get("sourceId"),
        "credits": result.get("credits"),
        "unlimited": result.get("unlimited"),
        "creditsCharged": result.get("creditsCharged"),
        "state": "queued",
    }


@studio.tool(meta=_READ)
async def get_account() -> dict[str, Any]:
    """Return the signed-in Klarraum account: email and credits left. Use this before creating a video. 1 credit equals 5 seconds. Unlimited accounts are not charged."""
    from main import fetch_user, is_free_email

    user = await asyncio.to_thread(fetch_user, _uid())
    if not user:
        raise ValueError("Аккаунт не найден.")
    unlimited = is_free_email(user.get("email"))
    return {
        "email": user.get("email"),
        "name": user.get("name"),
        "credits": None if unlimited else int(user.get("credits") or 0),
        "unlimited": unlimited,
    }


@studio.tool(meta=_READ)
async def plan_video(brief: str, seconds: int | None = None, mode: str | None = None) -> dict[str, Any]:
    """Turn a short brief into a video plan and prompt. Planning is free and does not start generation or spend credits."""
    from main import create_plan

    idea = (brief or "").strip()
    if not idea:
        raise ValueError("Опиши, какое видео нужно.")
    chosen = mode if mode in {"video", "transform"} else None
    plan = await create_plan(idea=idea[:4000], seconds=seconds, mode=chosen)
    return {"plan": plan, "charged": False}


@studio.tool(meta=_OAUTH)
async def create_video(
    prompt: str = "",
    seconds: int | None = None,
    aspect: str | None = None,
    image_url: str | None = None,
    mode: str | None = None,
    plan: dict[str, Any] | None = None,
    plan_prompt: str | None = None,
    plan_seconds: int | None = None,
    plan_mode: str | None = None,
) -> dict[str, Any]:
    """Start a video on the signed-in account. Charges 1 credit per started 5 seconds, the same as the studio. Returns a job id. Repeating the same request returns that job and is not charged again. Does not charge when the account is out of credits or the GPU is still waking."""
    from main import generation_seconds

    if isinstance(plan, dict):
        plan_prompt = plan_prompt or str(plan.get("prompt") or "")
        if plan_seconds is None and plan.get("seconds") is not None:
            plan_seconds = plan.get("seconds")
        plan_mode = plan_mode or (plan.get("mode") if plan.get("mode") in {"video", "transform"} else None)
    text = (plan_prompt or prompt or "").strip()
    if not text:
        raise ValueError("Нужен текст ролика.")
    chosen = plan_mode if plan_mode in {"video", "transform"} else mode if mode in {"video", "transform"} else "video"
    note = _aspect_note(aspect, chosen)
    if note and note not in text:
        text = (text + " " + note).strip()
    duration = plan_seconds if plan_seconds is not None else seconds
    body = {
        "prompt": text[:4000],
        "seconds": generation_seconds(duration, text, locked=duration is not None),
        "secondsLocked": duration is not None,
        "mode": chosen,
        "image": _image_url(image_url),
    }
    uid = _uid()
    body["client_request_id"] = _stable_request_id(uid, body["mode"], body["seconds"], body["prompt"], body.get("image") or "")
    return await _call_generate(uid, body)


@studio.tool(meta=_READ)
async def get_video_status(job_id: str) -> dict[str, Any]:
    """Read one video job: state, progress, and a download URL when the file is ready."""
    from fastapi import HTTPException
    from main import status_for

    try:
        data = await status_for(_uid(), (job_id or "").strip())
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "Задача не найдена."
        raise ValueError(detail) from exc
    return _public_status(job_id, data if isinstance(data, dict) else {})


@studio.tool(meta=_READ)
async def list_videos(limit: int = 20) -> dict[str, Any]:
    """List the account's recent videos, newest first, including jobs started from an assistant."""
    from main import connect, rewrite_media

    cap = max(1, min(50, int(limit or 20)))
    uid = _uid()

    def query() -> list[dict[str, Any]]:
        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT id, prompt, seconds, mode, state, message, url, source_id
                       FROM videos WHERE user_id = %s ORDER BY created_at DESC LIMIT %s""",
                    (uid, cap),
                )
                return [
                    {
                        "id": row[0], "prompt": row[1], "seconds": row[2], "mode": row[3],
                        "state": row[4], "message": row[5], "url": row[6], "source_id": row[7],
                    }
                    for row in cur.fetchall()
                ]

    rows = await asyncio.to_thread(query)
    videos = []
    for row in rows:
        item = rewrite_media(row) if row.get("url") else row
        videos.append(_public_status(str(row["id"]), item))
    return {"videos": videos}


@studio.tool(meta=_OAUTH)
async def enhance_video(job_id: str, upscale: bool = True, smooth: bool = True) -> dict[str, Any]:
    """Improve a finished video (1080p sharpness and/or double frame rate). Charges the same as the source video, 1 credit per started 5 seconds, and saves a new video on the account. Repeating the same improvement returns that job and is not charged again."""
    if not upscale and not smooth:
        raise ValueError("Выбери чёткость или плавность.")
    if not (job_id or "").strip():
        raise ValueError("Нужен id готового ролика.")
    return await _call_enhance(_uid(), job_id.strip(), bool(upscale), bool(smooth))


def _public_status(job_id: str, data: dict[str, Any]) -> dict[str, Any]:
    from main import media_access_url

    state = data.get("state")
    out = {
        "id": data.get("id") or job_id,
        "state": state,
        "message": data.get("message"),
        "progress": data.get("progress"),
        "seconds": data.get("seconds"),
        "mode": data.get("mode"),
        "prompt": data.get("prompt"),
    }
    if state == "done" and (data.get("url") or data.get("downloadUrl") or data.get("download_url")):
        out["downloadUrl"] = media_access_url(str(out["id"]))
    if data.get("sourceId") or data.get("source_id"):
        out["sourceId"] = data.get("sourceId") or data.get("source_id")
    return {key: value for key, value in out.items() if value is not None}


class StudioVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        row = await asyncio.to_thread(mcp_auth.lookup_bearer, token.strip())
        if not row:
            return None
        expected = mcp_auth.resource_url()
        if row.get("resource") and str(row["resource"]).rstrip("/") != expected.rstrip("/"):
            return None
        return AccessToken(
            token=token,
            client_id=str(row["client_id"]),
            scopes=list(row["scopes"]),
            expires_at=row.get("expires_at"),
            resource=expected,
            subject=str(row["user_id"]),
        )


def _metadata_url() -> str:
    return mcp_auth.issuer() + "/.well-known/oauth-protected-resource/mcp"


def _security() -> TransportSecuritySettings:
    hosts = ["testserver", "testserver:*", "localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "https://chatgpt.com", "https://claude.ai", "https://claude.com"]
    for raw in (mcp_auth.public_base(), os.environ.get("RENDER_EXTERNAL_URL", ""), "https://" + os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")):
        parsed = urlparse(raw)
        if parsed.hostname:
            hosts.extend([parsed.hostname, parsed.hostname + ":*"])
            origins.append(f"{parsed.scheme}://{parsed.hostname}")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


class _StartOnce:
    """Normalize /mcp to the path the streamable transport reads. The session itself starts in the app lifespan."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http":
            scope = dict(scope)
            scope["path"] = "/"
            scope["raw_path"] = b"/"
        await self.app(scope, receive, send)


def _html(title: str, body: str) -> HTMLResponse:
    page = f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ margin: 0; background: #fafafa; color: #18181a; font: 16px/1.5 Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }}
main {{ max-width: 420px; margin: 10vh auto; padding: 24px; background: #fff; border: 1px solid #dfdfe2; border-radius: 16px; }}
h1 {{ font-size: 1.25rem; margin: 0 0 8px; }}
p {{ margin: 0 0 16px; color: #65656c; }}
button {{ min-height: 44px; border: 0; border-radius: 12px; padding: 0 16px; font: inherit; cursor: pointer; }}
.yes {{ background: #6f40d7; color: #fff; }}
.no {{ background: transparent; color: #18181a; }}
form {{ display: flex; gap: 8px; }}
</style></head><body><main>{body}</main></body></html>"""
    return HTMLResponse(page)


def _esc(value: str) -> str:
    return (value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def open_transport() -> None:
    """A session manager can be started once. Each process lifespan gets a new one."""
    studio.streamable_http_app(
        streamable_http_path="/",
        json_response=True,
        stateless_http=True,
        host="0.0.0.0",
        transport_security=_security(),
    )


def install(app: FastAPI) -> None:
    @app.get("/.well-known/oauth-authorization-server")
    @app.get("/.well-known/oauth-authorization-server/mcp")
    def oauth_metadata() -> dict[str, Any]:
        return mcp_auth.authorization_metadata()

    @app.get("/.well-known/oauth-protected-resource")
    @app.get("/.well-known/oauth-protected-resource/mcp")
    def oauth_resource() -> dict[str, Any]:
        return mcp_auth.protected_resource_metadata()

    @app.post("/oauth/register")
    async def oauth_register(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_client_metadata", "error_description": "JSON object required"}, status_code=400)
        result = await asyncio.to_thread(mcp_auth.register_client, body)
        if isinstance(result, tuple):
            return JSONResponse(result[1], status_code=result[0])
        return JSONResponse(result, status_code=201)

    @app.get("/oauth/authorize")
    async def oauth_authorize(request: Request) -> Any:
        from main import current_user_id

        params = request.query_params
        client_id = params.get("client_id") or ""
        redirect_uri = params.get("redirect_uri") or ""
        client = await asyncio.to_thread(mcp_auth.resolve_client, client_id)
        if params.get("response_type") != "code" or params.get("code_challenge_method", "S256") != "S256":
            return JSONResponse({"error": "invalid_request", "error_description": "Нужны response_type=code и S256."}, status_code=400)
        if not client or not mcp_auth.redirect_allowed(client, redirect_uri):
            return JSONResponse({"error": "invalid_request", "error_description": "Неизвестный клиент или адрес возврата."}, status_code=400)
        if not params.get("code_challenge"):
            return RedirectResponse(mcp_auth.consent_redirect({"redirect_uri": redirect_uri, "name": params.get("state")}, error="invalid_request"), status_code=302)
        resource = mcp_auth.normalize_resource(params.get("resource"))
        if params.get("resource") and resource is None:
            return RedirectResponse(mcp_auth.consent_redirect({"redirect_uri": redirect_uri, "name": params.get("state")}, error="invalid_target"), status_code=302)
        parts = [part for part in (params.get("scope") or mcp_auth.SCOPE).split() if part]
        if parts != [mcp_auth.SCOPE]:
            return RedirectResponse(mcp_auth.consent_redirect({"redirect_uri": redirect_uri, "name": params.get("state")}, error="invalid_scope"), status_code=302)
        ticket = await asyncio.to_thread(mcp_auth.begin_authorization, client, {
            "redirect_uri": redirect_uri,
            "code_challenge": params.get("code_challenge"),
            "state": (params.get("state") or "")[:2000] or None,
            "resource": resource,
        })
        nxt = "/oauth/consent?ticket=" + ticket
        if not current_user_id(request):
            from urllib.parse import quote
            return RedirectResponse("/auth/google?next=" + quote(nxt, safe=""), status_code=302)
        return RedirectResponse(nxt, status_code=302)

    @app.get("/oauth/consent")
    async def oauth_consent(request: Request, ticket: str = "") -> Any:
        from main import current_user_id, fetch_user

        row = await asyncio.to_thread(mcp_auth.pending, ticket)
        if not row:
            return _html("Klarraum", "<h1>Ссылка устарела</h1><p>Открой подключение в ассистенте ещё раз.</p>")
        if not current_user_id(request):
            from urllib.parse import quote
            return RedirectResponse("/auth/google?next=" + quote("/oauth/consent?ticket=" + ticket, safe=""), status_code=302)
        user = await asyncio.to_thread(fetch_user, current_user_id(request) or 0)
        client = await asyncio.to_thread(mcp_auth.resolve_client, row.get("client_id") or "")
        name = _esc((client or {}).get("client_name") or "Ассистент")
        who = _esc((user or {}).get("email") or (user or {}).get("name") or "аккаунт")
        body = (
            f"<h1>Подключить {name}</h1>"
            f"<p>{name} сможет смотреть баланс, планировать и создавать видео в аккаунте {who}. "
            "Списываются кредиты этого аккаунта, как в студии.</p>"
            f"<form method=\"post\" action=\"/oauth/consent\">"
            f"<input type=\"hidden\" name=\"ticket\" value=\"{_esc(ticket)}\">"
            f"<button class=\"yes\" name=\"decision\" value=\"approve\">Разрешить</button>"
            f"<button class=\"no\" name=\"decision\" value=\"deny\">Отмена</button></form>"
        )
        return _html("Подключить ассистента", body)

    @app.post("/oauth/consent")
    async def oauth_consent_post(request: Request) -> Any:
        from main import current_user_id

        form = await request.form()
        ticket = str(form.get("ticket") or "")
        uid = current_user_id(request)
        if not uid:
            from urllib.parse import quote
            return RedirectResponse("/auth/google?next=" + quote("/oauth/consent?ticket=" + ticket, safe=""), status_code=302)
        approve = form.get("decision") == "approve"
        row = await asyncio.to_thread(mcp_auth.finish_authorization, ticket, uid, approve)
        if not row:
            return _html("Klarraum", "<h1>Ссылка устарела</h1><p>Открой подключение в ассистенте ещё раз.</p>")
        if not approve:
            return RedirectResponse(mcp_auth.consent_redirect(row, error="access_denied"), status_code=302)
        return RedirectResponse(mcp_auth.consent_redirect(row, code=row.get("code")), status_code=302)

    @app.post("/oauth/token")
    async def oauth_token(request: Request) -> JSONResponse:
        raw = (await request.body()).decode("utf-8", "replace")
        form = {key: values[-1] for key, values in parse_qs(raw).items()}
        client_id = form.get("client_id") or ""
        secret = form.get("client_secret")
        header = request.headers.get("authorization") or ""
        if header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(header[6:]).decode("utf-8")
                basic_id, basic_secret = decoded.split(":", 1)
                client_id = client_id or basic_id
                secret = secret or basic_secret
            except (ValueError, UnicodeDecodeError):
                return JSONResponse({"error": "invalid_client"}, status_code=401)
        client = await asyncio.to_thread(mcp_auth.resolve_client, client_id)
        if not client or not mcp_auth.client_secret_matches(client, secret):
            return JSONResponse({"error": "invalid_client"}, status_code=401, headers={"WWW-Authenticate": "Basic"})
        grant = form.get("grant_type")
        if grant == "authorization_code":
            result = await asyncio.to_thread(
                mcp_auth.exchange_code, client, form.get("code") or "", form.get("code_verifier") or "", form.get("redirect_uri") or "",
            )
        elif grant == "refresh_token":
            result = await asyncio.to_thread(mcp_auth.exchange_refresh, client, form.get("refresh_token") or "")
        else:
            result = (400, {"error": "unsupported_grant_type"})
        if isinstance(result, tuple):
            return JSONResponse(result[1], status_code=result[0])
        return JSONResponse(result)

    @app.post("/oauth/revoke")
    async def oauth_revoke(request: Request) -> JSONResponse:
        raw = (await request.body()).decode("utf-8", "replace")
        form = {key: values[-1] for key, values in parse_qs(raw).items()}
        token = form.get("token") or ""
        await asyncio.to_thread(mcp_auth.revoke_bearer, token)
        return JSONResponse({}, status_code=200)

    @app.get("/api/tokens")
    def api_tokens(request: Request) -> dict[str, Any]:
        from main import require_user

        uid = require_user(request)
        return {"mcpUrl": mcp_auth.resource_url(), "tokens": mcp_auth.list_pats(uid)}

    @app.post("/api/tokens")
    async def api_token_create(request: Request) -> Any:
        from main import require_user

        uid = require_user(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            body = {}
        if not isinstance(body, dict):
            body = {}
        created = await asyncio.to_thread(mcp_auth.create_pat, uid, str(body.get("name") or "Ассистент"))
        if not created:
            raise HTTPException(status_code=400, detail="Можно хранить не больше 10 токенов. Удали старый.")
        return created

    @app.delete("/api/tokens/{token_id}")
    def api_token_delete(request: Request, token_id: str) -> Any:
        from main import require_user

        uid = require_user(request)
        if not mcp_auth.revoke_pat(uid, token_id):
            raise HTTPException(status_code=404, detail="Токен не найден.")
        return JSONResponse({"ok": True})

    open_transport()

    class _Direct:
        async def __call__(self, scope, receive, send):
            await studio.session_manager.handle_request(scope, receive, send)

    protected = RequireAuthMiddleware(_Direct(), ["video"], AnyHttpUrl(_metadata_url()))
    protected = AuthContextMiddleware(protected)
    protected = AuthenticationMiddleware(protected, backend=BearerAuthBackend(StudioVerifier()))
    from starlette.routing import Route

    app.router.routes.append(Route("/mcp", endpoint=_StartOnce(protected), methods=["GET", "POST", "DELETE"]))
