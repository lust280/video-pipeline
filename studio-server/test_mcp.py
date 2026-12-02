"""MCP connector: discovery, OAuth code + PKCE, and a scripted client. No GPU job is started."""

import json

import mcp_auth
import main
from fastapi.testclient import TestClient
from mcp_auth import pkce_s256


def _client():
    mcp_auth.use_memory()
    return TestClient(main.app)


def _rpc(client, token, method, params=None, req_id=1):
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = "Bearer " + token
    response = client.post("/mcp", json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_oauth_discovery_documents():
    client = _client()
    auth = client.get("/.well-known/oauth-authorization-server").json()
    resource = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert auth["issuer"].startswith("https://")
    assert auth["authorization_endpoint"].endswith("/oauth/authorize")
    assert auth["token_endpoint"].endswith("/oauth/token")
    assert auth["registration_endpoint"].endswith("/oauth/register")
    assert "S256" in auth["code_challenge_methods_supported"]
    assert "none" in auth["token_endpoint_auth_methods_supported"]
    assert auth["client_id_metadata_document_supported"] is True
    assert auth["authorization_response_iss_parameter_supported"] is True
    assert resource["resource"].endswith("/mcp")
    assert resource["authorization_servers"] == [auth["issuer"]]
    assert resource["scopes_supported"] == ["video"]
    assert client.get("/.well-known/oauth-authorization-server/mcp").json()["issuer"] == auth["issuer"]


def test_authorization_code_with_pkce_issues_a_bearer_for_that_user(monkeypatch):
    monkeypatch.setattr(main, "fetch_user", lambda uid: {"id": uid, "email": "a@example.com", "name": "A", "picture": None, "credits": 4})
    client = _client()
    registered = client.post("/oauth/register", json={
        "client_name": "Test",
        "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    })
    assert registered.status_code == 201
    client_id = registered.json()["client_id"]
    verifier = "a" * 50
    challenge = pkce_s256(verifier)
    client.cookies.set("vs_session", main.signer().dumps({"uid": 7}))
    start = client.get("/oauth/authorize", params={
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        "scope": "video",
        "resource": mcp_auth.resource_url(),
    }, follow_redirects=False)
    assert start.status_code == 302
    assert start.headers["location"].startswith("/oauth/consent?ticket=")
    page = client.get(start.headers["location"])
    assert page.status_code == 200
    assert "Разрешить" in page.text
    ticket = start.headers["location"].split("ticket=", 1)[1]
    done = client.post("/oauth/consent", data={"ticket": ticket, "decision": "approve"}, follow_redirects=False)
    assert done.status_code == 302
    location = done.headers["location"]
    assert "code=" in location and "iss=" in location and "state=xyz" in location
    code = location.split("code=", 1)[1].split("&", 1)[0]
    token = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
        "client_id": client_id,
        "code_verifier": verifier,
        "resource": mcp_auth.resource_url(),
    })
    body = token.json()
    assert token.status_code == 200
    assert body["token_type"] == "Bearer"
    assert mcp_auth.lookup_bearer(body["access_token"])["user_id"] == 7
    again = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
        "client_id": client_id,
        "code_verifier": verifier,
    })
    assert again.status_code == 400


def test_mcp_requires_a_token_and_lists_tools_for_the_account(monkeypatch):
    monkeypatch.setattr(main, "fetch_user", lambda uid: {"id": uid, "email": "a@example.com", "name": "A", "picture": None, "credits": 4})
    calls = []

    async def fake_generate(uid, body):
        calls.append((uid, body))
        return {"id": "job-1", "seconds": body["seconds"], "credits": 3, "unlimited": False}

    monkeypatch.setattr(main, "_generate_impl", fake_generate)
    monkeypatch.setattr(main, "remember_workspace_job", lambda *args: calls.append(("workspace", args)))

    async def explode(*args, **kwargs):
        raise AssertionError("pod must not be called")

    monkeypatch.setattr(main, "pod_request", explode)
    main._GENERATE_REQUESTS.clear()
    mcp_auth.use_memory()
    created = mcp_auth.create_pat(7, "Тест")
    with TestClient(main.app) as client:
        missing = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers={"Accept": "application/json"})
        assert missing.status_code == 401, missing.text
        assert "oauth-protected-resource" in missing.headers["www-authenticate"]
        listed = _rpc(client, created["token"], "tools/list")
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert names == {"get_account", "plan_video", "create_video", "get_video_status", "list_videos", "enhance_video"}
        account = _rpc(client, created["token"], "tools/call", {"name": "get_account", "arguments": {}})
        text = account["result"]["content"][0]["text"]
        assert json.loads(text)["email"] == "a@example.com"
        assert json.loads(text)["credits"] == 4
        video = _rpc(client, created["token"], "tools/call", {"name": "create_video", "arguments": {"prompt": "двор вечером", "seconds": 5, "aspect": "9:16"}})
        payload = json.loads(video["result"]["content"][0]["text"])
        again = _rpc(client, created["token"], "tools/call", {"name": "create_video", "arguments": {"prompt": "двор вечером", "seconds": 5, "aspect": "9:16"}}, req_id=4)
        repeated = json.loads(again["result"]["content"][0]["text"])
    assert payload["id"] == "job-1"
    assert repeated["id"] == "job-1"
    assert [item[0] for item in calls if isinstance(item[0], int)] == [7]
    assert calls[0][0] == 7
    assert calls[0][1]["mode"] == "video"
    assert "9:16" in calls[0][1]["prompt"]
    assert not any(item == "pod" for item in calls)


def test_plain_login_drops_a_leftover_assistant_redirect(monkeypatch):
    monkeypatch.setattr(main, "GOOGLE_CLIENT_ID", "client")
    client = TestClient(main.app)
    client.cookies.set("vs_oauth_next", main.signer().dumps({"next": "/oauth/consent?ticket=abc"}))
    response = client.get("/auth/google", follow_redirects=False)
    assert response.status_code in {302, 307}
    cleared = response.headers.get_list("set-cookie")
    assert any(
        item.startswith("vs_oauth_next=") and "Max-Age=0" in item and "Secure" in item
        for item in cleared
    )


def test_personal_token_is_not_stored_in_plaintext():
    client = _client()
    client.cookies.set("vs_session", main.signer().dumps({"uid": 3}))
    created = client.post("/api/tokens", json={"name": "Ассистент"})
    assert created.status_code == 200
    token = created.json()["token"]
    assert token not in repr(mcp_auth.memory.grants)
    listed = client.get("/api/tokens").json()
    assert listed["mcpUrl"].endswith("/mcp")
    assert token not in json.dumps(listed)
    assert client.delete("/api/tokens/" + created.json()["id"]).status_code == 200
    assert mcp_auth.lookup_bearer(token) is None
