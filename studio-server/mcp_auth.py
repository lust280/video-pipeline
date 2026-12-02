"""OAuth 2.1 for the Klarraum MCP connector, plus personal access tokens.

Tokens are stored as SHA-256 hashes. The plaintext is returned once, to the
assistant during the code exchange or to the user when they create a token.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from psycopg.types.json import Json

SCOPE = "video"
ACCESS_TTL = 60 * 60
REFRESH_TTL = 60 * 60 * 24 * 30
CODE_TTL = 60 * 10
PENDING_TTL = 60 * 10
PAT_LIMIT = 10

SCHEMA = """
CREATE TABLE IF NOT EXISTS mcp_clients (
    client_id TEXT PRIMARY KEY,
    client_secret_hash TEXT,
    client_name TEXT,
    redirect_uris JSONB NOT NULL,
    auth_method TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS mcp_grants (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    client_id TEXT,
    user_id BIGINT REFERENCES users(id) ON DELETE CASCADE,
    scope TEXT NOT NULL DEFAULT 'video',
    resource TEXT,
    code_challenge TEXT,
    redirect_uri TEXT,
    name TEXT,
    prefix TEXT,
    expires_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS mcp_grants_user_idx ON mcp_grants (user_id, kind);
"""


class MemoryDB:
    """Stand-in for Postgres. Tests use it so they never touch a real database."""

    def __init__(self) -> None:
        self.clients: dict[str, dict[str, Any]] = {}
        self.grants: dict[str, dict[str, Any]] = {}

    def save_client(self, row: dict[str, Any]) -> None:
        self.clients[row["client_id"]] = dict(row)

    def client(self, client_id: str) -> dict[str, Any] | None:
        row = self.clients.get(client_id)
        return dict(row) if row else None

    def save_grant(self, row: dict[str, Any]) -> None:
        self.grants[row["token_hash"]] = dict(row)

    def grant(self, token_hash: str, kind: str) -> dict[str, Any] | None:
        row = self.grants.get(token_hash)
        if not row or row.get("kind") != kind or row.get("revoked_at"):
            return None
        exp = row.get("expires_at")
        if exp is not None and exp <= datetime.now(timezone.utc):
            return None
        return dict(row)

    def take_grant(self, token_hash: str, kind: str) -> dict[str, Any] | None:
        row = self.grant(token_hash, kind)
        if row:
            self.grants.pop(token_hash, None)
        return row

    def revoke(self, token_hash: str) -> None:
        row = self.grants.get(token_hash)
        if row:
            row["revoked_at"] = datetime.now(timezone.utc)

    def pats(self, user_id: int) -> list[dict[str, Any]]:
        rows = [
            row for row in self.grants.values()
            if row.get("kind") == "pat" and row.get("user_id") == user_id and not row.get("revoked_at")
        ]
        rows.sort(key=lambda row: row.get("created_at") or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        return rows

    def count_pats(self, user_id: int) -> int:
        return len(self.pats(user_id))


memory: MemoryDB | None = None
_cimd_cache: dict[str, tuple[float, dict[str, Any]]] = {}


def use_memory() -> MemoryDB:
    global memory
    memory = MemoryDB()
    _cimd_cache.clear()
    return memory


def public_base() -> str:
    return os.environ.get("PUBLIC_BASE_URL", "https://video.klarraumapp.com").rstrip("/")


def resource_url() -> str:
    return public_base() + "/mcp"


def issuer() -> str:
    return public_base()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _exp(seconds: int) -> datetime:
    return _now() + timedelta(seconds=seconds)


def pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def pkce_ok(verifier: str, challenge: str) -> bool:
    if not verifier or not 43 <= len(verifier) <= 128:
        return False
    if any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~" for ch in verifier):
        return False
    try:
        return secrets.compare_digest(pkce_s256(verifier), challenge or "")
    except ValueError:
        return False


def _connect():
    from main import connect

    return connect()


def _save_client(row: dict[str, Any]) -> None:
    if memory is not None:
        memory.save_client(row)
        return
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mcp_clients (client_id, client_secret_hash, client_name, redirect_uris, auth_method)
                   VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (client_id) DO NOTHING""",
                (row["client_id"], row.get("client_secret_hash"), row.get("client_name"), Json(row["redirect_uris"]), row["auth_method"]),
            )


def _client_row(client_id: str) -> dict[str, Any] | None:
    if memory is not None:
        return memory.client(client_id)
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT client_id, client_secret_hash, client_name, redirect_uris, auth_method FROM mcp_clients WHERE client_id = %s",
                (client_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    uris = row[3] if isinstance(row[3], list) else []
    return {
        "client_id": row[0],
        "client_secret_hash": row[1],
        "client_name": row[2],
        "redirect_uris": uris,
        "auth_method": row[4],
    }


def _save_grant(row: dict[str, Any]) -> None:
    if memory is not None:
        memory.save_grant(row)
        return
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO mcp_grants (
                       token_hash, kind, client_id, user_id, scope, resource, code_challenge,
                       redirect_uri, name, prefix, expires_at
                   ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    row["token_hash"], row["kind"], row.get("client_id"), row.get("user_id"), row.get("scope") or SCOPE,
                    row.get("resource"), row.get("code_challenge"), row.get("redirect_uri"), row.get("name"),
                    row.get("prefix"), row.get("expires_at"),
                ),
            )


def _grant(token_hash: str, kind: str, *, consume: bool = False) -> dict[str, Any] | None:
    if memory is not None:
        return memory.take_grant(token_hash, kind) if consume else memory.grant(token_hash, kind)
    columns = "client_id, user_id, scope, resource, code_challenge, redirect_uri, name, prefix, expires_at"
    where = """token_hash = %s AND kind = %s AND revoked_at IS NULL
               AND (expires_at IS NULL OR expires_at > NOW())"""
    sql = (
        f"DELETE FROM mcp_grants WHERE {where} RETURNING {columns}"
        if consume
        else f"SELECT {columns} FROM mcp_grants WHERE {where}"
    )
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (token_hash, kind))
            row = cur.fetchone()
    if not row:
        return None
    exp = row[8]
    return {
        "client_id": row[0],
        "user_id": row[1],
        "scope": row[2],
        "resource": row[3],
        "code_challenge": row[4],
        "redirect_uri": row[5],
        "name": row[6],
        "prefix": row[7],
        "expires_at": int(exp.timestamp()) if isinstance(exp, datetime) else None,
    }


def _revoke(token_hash: str) -> None:
    if memory is not None:
        memory.revoke(token_hash)
        return
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE mcp_grants SET revoked_at = NOW() WHERE token_hash = %s", (token_hash,))


def authorization_metadata() -> dict[str, Any]:
    base = issuer()
    return {
        "issuer": base,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "registration_endpoint": base + "/oauth/register",
        "revocation_endpoint": base + "/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": [SCOPE],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    }


def protected_resource_metadata() -> dict[str, Any]:
    return {
        "resource": resource_url(),
        "authorization_servers": [issuer()],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": "Klarraum Video Studio",
    }


def _resolves_public(host: str) -> bool:
    if not _host_is_public(host):
        return False
    import socket

    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return bool(infos)


def _host_is_public(host: str) -> bool:
    name = (host or "").strip("[]").lower()
    if not name or name in {"localhost", "metadata.google.internal"} or name.endswith((".local", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return True
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def acceptable_redirect(uri: str) -> bool:
    parsed = urlparse(uri or "")
    if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.fragment or parsed.username:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http":
        return host in {"localhost", "127.0.0.1"}
    return _host_is_public(host)


def normalize_resource(value: str | None) -> str | None:
    if value is None or value == "":
        return resource_url()
    text = str(value).rstrip("/")
    allowed = {resource_url().rstrip("/"), issuer().rstrip("/")}
    if text not in allowed:
        return None
    return resource_url()


def _blocked_cimd(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return True
    return not _host_is_public(parsed.hostname or "")


def fetch_cimd(client_id: str) -> dict[str, Any] | None:
    """Load a client-id metadata document. Only public https URLs are fetched."""
    if _blocked_cimd(client_id) or not _resolves_public(urlparse(client_id).hostname or ""):
        return None
    cached = _cimd_cache.get(client_id)
    if cached and cached[0] > time.time():
        return dict(cached[1])
    try:
        with httpx.Client(timeout=8.0, follow_redirects=False) as client:
            res = client.get(client_id, headers={"Accept": "application/json"})
    except httpx.HTTPError:
        return None
    if res.status_code != 200:
        return None
    if len(res.content) > 65536:
        return None
    try:
        data = res.json()
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("client_id") != client_id:
        return None
    uris = data.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(item, str) and acceptable_redirect(item) for item in uris):
        return None
    methods = data.get("token_endpoint_auth_methods_supported")
    method = data.get("token_endpoint_auth_method") or "none"
    supported = [item for item in methods if isinstance(item, str)] if isinstance(methods, list) else [method]
    if "none" not in supported and method != "none":
        return None
    row = {
        "client_id": client_id,
        "client_secret_hash": None,
        "client_name": str(data.get("client_name") or "Ассистент")[:120],
        "redirect_uris": uris,
        "auth_method": "none",
    }
    _cimd_cache[client_id] = (time.time() + 600, row)
    return dict(row)


def resolve_client(client_id: str) -> dict[str, Any] | None:
    if not client_id or len(client_id) > 500:
        return None
    row = _client_row(client_id)
    if row:
        return row
    if client_id.startswith("https://"):
        return fetch_cimd(client_id)
    return None


def register_client(body: dict[str, Any]) -> dict[str, Any] | tuple[int, dict[str, Any]]:
    uris = body.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > 10:
        return 400, {"error": "invalid_client_metadata", "error_description": "redirect_uris is required"}
    if not all(isinstance(item, str) and acceptable_redirect(item) for item in uris):
        return 400, {"error": "invalid_redirect_uri", "error_description": "redirect_uris must be https, or http://localhost"}
    grants = body.get("grant_types") or ["authorization_code"]
    responses = body.get("response_types") or ["code"]
    if "authorization_code" not in grants or "code" not in responses:
        return 400, {"error": "invalid_client_metadata", "error_description": "authorization_code and code are required"}
    method = body.get("token_endpoint_auth_method") or "none"
    if method not in {"none", "client_secret_post", "client_secret_basic"}:
        return 400, {"error": "invalid_client_metadata", "error_description": "unsupported token_endpoint_auth_method"}
    secret = secrets.token_urlsafe(32) if method != "none" else None
    client_id = "kvc_" + secrets.token_urlsafe(18)
    _save_client({
        "client_id": client_id,
        "client_secret_hash": _hash(secret) if secret else None,
        "client_name": str(body.get("client_name") or "Ассистент")[:120],
        "redirect_uris": uris,
        "auth_method": method,
    })
    issued = int(time.time())
    result = {
        "client_id": client_id,
        "client_id_issued_at": issued,
        "client_name": str(body.get("client_name") or "Ассистент")[:120],
        "redirect_uris": uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": method,
        "scope": SCOPE,
    }
    if secret:
        result["client_secret"] = secret
        result["client_secret_expires_at"] = 0
    return result


def client_secret_matches(client: dict[str, Any], presented: str | None) -> bool:
    if client.get("auth_method") == "none":
        return presented in {None, ""}
    stored = client.get("client_secret_hash")
    if not stored or not presented:
        return False
    try:
        return secrets.compare_digest(stored, _hash(presented))
    except ValueError:
        return False


def redirect_allowed(client: dict[str, Any], redirect_uri: str) -> bool:
    return bool(redirect_uri) and redirect_uri in (client.get("redirect_uris") or []) and acceptable_redirect(redirect_uri)


def begin_authorization(client: dict[str, Any], params: dict[str, Any]) -> str:
    ticket = secrets.token_urlsafe(24)
    _save_grant({
        "token_hash": _hash(ticket),
        "kind": "pending",
        "client_id": client["client_id"],
        "user_id": None,
        "scope": SCOPE,
        "resource": params.get("resource"),
        "code_challenge": params["code_challenge"],
        "redirect_uri": params["redirect_uri"],
        "name": params.get("state"),
        "expires_at": _exp(PENDING_TTL),
        "created_at": _now(),
    })
    return ticket


def pending(ticket: str) -> dict[str, Any] | None:
    if not ticket:
        return None
    return _grant(_hash(ticket), "pending")


def finish_authorization(ticket: str, user_id: int, approve: bool) -> dict[str, Any] | None:
    row = _grant(_hash(ticket), "pending", consume=True)
    if not row:
        return None
    if not approve:
        return row
    code = secrets.token_urlsafe(32)
    _save_grant({
        "token_hash": _hash(code),
        "kind": "code",
        "client_id": row["client_id"],
        "user_id": user_id,
        "scope": SCOPE,
        "resource": row.get("resource"),
        "code_challenge": row.get("code_challenge"),
        "redirect_uri": row.get("redirect_uri"),
        "expires_at": _exp(CODE_TTL),
        "created_at": _now(),
    })
    row["code"] = code
    return row


def _issue_pair(client_id: str, user_id: int, resource: str | None) -> dict[str, Any]:
    access = "kva_" + secrets.token_urlsafe(32)
    refresh = "kvr_" + secrets.token_urlsafe(32)
    _save_grant({
        "token_hash": _hash(access),
        "kind": "access",
        "client_id": client_id,
        "user_id": user_id,
        "scope": SCOPE,
        "resource": resource or resource_url(),
        "prefix": access[:12],
        "expires_at": _exp(ACCESS_TTL),
        "created_at": _now(),
    })
    _save_grant({
        "token_hash": _hash(refresh),
        "kind": "refresh",
        "client_id": client_id,
        "user_id": user_id,
        "scope": SCOPE,
        "resource": resource or resource_url(),
        "expires_at": _exp(REFRESH_TTL),
        "created_at": _now(),
    })
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL,
        "refresh_token": refresh,
        "scope": SCOPE,
    }


def exchange_code(client: dict[str, Any], code: str, verifier: str, redirect_uri: str) -> dict[str, Any] | tuple[int, dict[str, Any]]:
    row = _grant(_hash(code), "code", consume=True) if code else None
    if not row or row.get("client_id") != client["client_id"] or row.get("redirect_uri") != redirect_uri:
        return 400, {"error": "invalid_grant", "error_description": "Код недействителен."}
    if not pkce_ok(verifier, row.get("code_challenge") or ""):
        return 400, {"error": "invalid_grant", "error_description": "PKCE не совпал."}
    if not row.get("user_id"):
        return 400, {"error": "invalid_grant", "error_description": "Код не привязан к аккаунту."}
    return _issue_pair(client["client_id"], int(row["user_id"]), row.get("resource"))


def exchange_refresh(client: dict[str, Any], refresh_token: str) -> dict[str, Any] | tuple[int, dict[str, Any]]:
    row = _grant(_hash(refresh_token), "refresh", consume=True) if refresh_token else None
    if not row or row.get("client_id") != client["client_id"] or not row.get("user_id"):
        return 400, {"error": "invalid_grant", "error_description": "Токен обновления недействителен."}
    return _issue_pair(client["client_id"], int(row["user_id"]), row.get("resource"))


def lookup_bearer(token: str) -> dict[str, Any] | None:
    if not token or len(token) > 200:
        return None
    kind = "pat" if token.startswith("kvs_") else "access" if token.startswith("kva_") else ""
    if not kind:
        return None
    row = _grant(_hash(token), kind)
    if not row or not row.get("user_id"):
        return None
    scopes = [part for part in str(row.get("scope") or "").split() if part]
    exp = row.get("expires_at")
    if isinstance(exp, datetime):
        exp = int(exp.timestamp())
    return {
        "client_id": row.get("client_id") or "personal",
        "user_id": int(row["user_id"]),
        "scopes": scopes or [SCOPE],
        "resource": row.get("resource") or resource_url(),
        "expires_at": exp,
    }


def create_pat(user_id: int, name: str) -> dict[str, Any] | None:
    if memory is not None:
        if memory.count_pats(user_id) >= PAT_LIMIT:
            return None
    else:
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM mcp_grants WHERE user_id = %s AND kind = 'pat' AND revoked_at IS NULL",
                    (user_id,),
                )
                if int(cur.fetchone()[0]) >= PAT_LIMIT:
                    return None
    token = "kvs_" + secrets.token_urlsafe(32)
    created = _now()
    public_id = _hash(token)[:16]
    label = (name or "Ассистент")[:40]
    _save_grant({
        "token_hash": _hash(token),
        "kind": "pat",
        "client_id": "personal",
        "user_id": user_id,
        "scope": SCOPE,
        "resource": resource_url(),
        "name": label,
        "prefix": public_id,
        "expires_at": None,
        "created_at": created,
    })
    return {"token": token, "name": label, "id": public_id, "createdAt": created.isoformat()}


def list_pats(user_id: int) -> list[dict[str, Any]]:
    if memory is not None:
        rows = memory.pats(user_id)
        return [{"name": row.get("name"), "prefix": row.get("prefix"), "createdAt": (row.get("created_at") or _now()).isoformat(), "id": row.get("prefix")} for row in rows]
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT name, prefix, created_at FROM mcp_grants
                   WHERE user_id = %s AND kind = 'pat' AND revoked_at IS NULL
                   ORDER BY created_at DESC""",
                (user_id,),
            )
            rows = cur.fetchall()
    return [
        {"name": row[0], "prefix": row[1], "createdAt": row[2].isoformat() if row[2] else None, "id": row[1]}
        for row in rows
    ]


def revoke_pat(user_id: int, prefix: str) -> bool:
    if not prefix:
        return False
    if memory is not None:
        for row in memory.grants.values():
            if row.get("kind") == "pat" and row.get("user_id") == user_id and row.get("prefix") == prefix and not row.get("revoked_at"):
                row["revoked_at"] = _now()
                return True
        return False
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE mcp_grants SET revoked_at = NOW()
                   WHERE user_id = %s AND kind = 'pat' AND prefix = %s AND revoked_at IS NULL""",
                (user_id, prefix),
            )
            return cur.rowcount > 0


def revoke_bearer(token: str) -> None:
    if token:
        _revoke(_hash(token))


def consent_redirect(row: dict[str, Any], *, code: str | None = None, error: str | None = None) -> str:
    params: dict[str, str] = {"iss": issuer()}
    if row.get("name"):
        params["state"] = str(row["name"])[:2000]
    if code:
        params["code"] = code
    if error:
        params["error"] = error
    return str(row.get("redirect_uri")) + ("&" if "?" in str(row.get("redirect_uri")) else "?") + urlencode(params)
