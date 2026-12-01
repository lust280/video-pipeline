import asyncio
import datetime as dt
import json

import httpx
import pytest

import gpu_wake
from gpu_wake import GpuManager, deploy_input, media_key, presign_get, rebase_pod_url


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("GPU_AUTOSLEEP_ENABLED", "1")
    monkeypatch.setenv("RUNPOD_API_KEY", "YOUR_RUNPOD_API_KEY")
    monkeypatch.setenv("RUNPOD_NETWORK_VOLUME_ID", "vol123")
    monkeypatch.setenv("RUNPOD_GPU_TYPES", "NVIDIA GeForce RTX 4090,NVIDIA RTX PRO 4500 Blackwell")
    return monkeypatch


def run(coro):
    return asyncio.run(coro)


def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv("GPU_AUTOSLEEP_ENABLED", raising=False)
    assert gpu_wake.enabled() is False
    assert run(GpuManager().status()) == {"enabled": False, "state": "ready"}


def test_wake_deploys_once_and_falls_back(env):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        calls.append(body)
        q = body.get("query", "")
        if "myself" in q:
            return httpx.Response(200, json={"data": {"myself": {"pods": []}}})
        gpu_type = body["variables"]["input"]["gpuTypeId"]
        if gpu_type == "NVIDIA GeForce RTX 4090":
            return httpx.Response(200, json={"errors": [{"message": "no instances available"}]})
        return httpx.Response(200, json={"data": {"podFindAndDeployOnDemand": {"id": "newpod", "name": "video-studio-gpu"}}})

    mgr = GpuManager(transport=httpx.MockTransport(handler))
    st = run(mgr.wake())
    assert st["state"] == "starting"
    assert st["podId"] == "newpod"
    assert st["base"] == "https://newpod-19123.proxy.runpod.net"
    deploys = [c for c in calls if "podFindAndDeployOnDemand" in c["query"]]
    assert [d["variables"]["input"]["gpuTypeId"] for d in deploys] == [
        "NVIDIA GeForce RTX 4090", "NVIDIA RTX PRO 4500 Blackwell"]
    inp = deploys[0]["variables"]["input"]
    assert inp["networkVolumeId"] == "vol123" and inp["volumeMountPath"] == "/workspace"
    assert "exec /start.sh" in inp["dockerArgs"]


def test_wake_reuses_running_pod(env):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.runpod.io":
            body = json.loads(request.content)
            assert "podFindAndDeployOnDemand" not in body["query"]
            return httpx.Response(200, json={"data": {"myself": {"pods": [
                {"id": "other", "name": "something-else", "desiredStatus": "RUNNING"},
                {"id": "abc", "name": "video-studio-gpu", "desiredStatus": "RUNNING", "runtime": {"uptimeInSeconds": 50}},
            ]}}})
        assert str(request.url) == "https://abc-19123.proxy.runpod.net/health"
        return httpx.Response(200, json={"ok": True})

    st = run(GpuManager(transport=httpx.MockTransport(handler)).wake())
    assert st["state"] == "ready" and st["podId"] == "abc"


def test_starting_when_health_fails(env):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.runpod.io":
            return httpx.Response(200, json={"data": {"myself": {"pods": [
                {"id": "abc", "name": "video-studio-gpu", "desiredStatus": "RUNNING", "runtime": None}]}}})
        raise httpx.ConnectError("down")

    st = run(GpuManager(transport=httpx.MockTransport(handler)).status())
    assert st["state"] == "starting" and st["etaSeconds"] >= 30


def test_media_key_and_rebase():
    assert media_key("j1", "video") == "t2v/out/j1/final.mp4"
    assert media_key("j1", "image") == "t2v/out/j1/first_frame.png"
    assert media_key("j1", "evil") is None
    assert rebase_pod_url("https://old-19123.proxy.runpod.net/media/j1/video.mp4", "https://new-19123.proxy.runpod.net") \
        == "https://new-19123.proxy.runpod.net/media/j1/video.mp4"
    assert rebase_pod_url("/api/media/j1/video", "https://x") == "/api/media/j1/video"


def test_presign_matches_aws_reference_shape(env):
    env.setenv("RUNPOD_S3_ACCESS_KEY", "user_test")
    env.setenv("RUNPOD_S3_SECRET_KEY", "secret")
    url = presign_get("t2v/out/j1/final.mp4", now=dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc))
    assert url.startswith("https://s3api-eur-is-1.runpod.io/vol123/t2v/out/j1/final.mp4?X-Amz-Algorithm=AWS4-HMAC-SHA256")
    assert "X-Amz-Credential=user_test%2F20261201%2FEUR-IS-1%2Fs3%2Faws4_request" in url
    assert len(url.rsplit("X-Amz-Signature=", 1)[1]) == 64


def test_presign_needs_keys(env):
    env.delenv("RUNPOD_S3_ACCESS_KEY", raising=False)
    assert presign_get("t2v/out/j1/final.mp4") is None


def test_waking_answer_is_not_cached_for_retries(monkeypatch):
    import main
    from fastapi.testclient import TestClient

    calls = []

    async def fake_impl(uid, body):
        calls.append(1)
        if len(calls) == 1:
            return main.JSONResponse(status_code=202, content={"state": "waking"})
        return {"id": "job1"}

    monkeypatch.setattr(main, "require_user", lambda request: 1)
    monkeypatch.setattr(main, "_generate_impl", fake_impl)
    client = TestClient(main.app)
    body = {"prompt": "x", "seconds": 5, "client_request_id": "req-12345678"}
    assert client.post("/api/generate", json=body).status_code == 202
    assert client.post("/api/generate", json=body).json() == {"id": "job1"}
    assert client.post("/api/generate", json=body).json() == {"id": "job1"}
    assert len(calls) == 2


def test_wake_route_starts_only_when_the_account_can_pay(monkeypatch):
    import main
    from fastapi.testclient import TestClient

    wakes = []

    async def fake_wake():
        wakes.append(1)
        return {"state": "ready", "etaSeconds": 0}

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main.gpu, "wake", fake_wake)
    monkeypatch.setattr(
        main, "_generate_block",
        lambda uid, seconds: main.JSONResponse(status_code=402, content={"credits": 0, "requiredCredits": 1}),
    )
    assert TestClient(main.app).post("/api/gpu/wake").status_code == 402
    assert wakes == []
    monkeypatch.setattr(main, "_generate_block", lambda uid, seconds: None)
    assert TestClient(main.app).post("/api/gpu/wake").json()["state"] == "ready"
    assert wakes == [1]


def test_generate_checks_credits_before_waking(monkeypatch):
    import main
    from fastapi.testclient import TestClient

    wakes = []

    async def fake_wake():
        wakes.append(1)
        return {"state": "starting", "etaSeconds": 60}

    monkeypatch.setattr(main, "require_user", lambda request: 7)
    monkeypatch.setattr(main, "gpu_autosleep_enabled", lambda: True)
    monkeypatch.setattr(main.gpu, "wake", fake_wake)
    monkeypatch.setattr(
        main, "_generate_block",
        lambda uid, seconds: main.JSONResponse(status_code=402, content={"credits": 0, "requiredCredits": 2}),
    )
    response = TestClient(main.app).post("/api/generate", json={"prompt": "x", "seconds": 10})
    assert response.status_code == 402
    assert wakes == []


def test_wake_refuses_when_another_pod_runs(env):
    deploys = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if "podFindAndDeployOnDemand" in body.get("query", ""):
            deploys.append(1)
            return httpx.Response(200, json={"data": {"podFindAndDeployOnDemand": {"id": "new"}}})
        return httpx.Response(200, json={"data": {"myself": {"pods": [
            {"id": "old", "name": "wan22-test", "desiredStatus": "RUNNING"}]}}})

    with pytest.raises(gpu_wake.GpuError, match="another pod"):
        run(GpuManager(transport=httpx.MockTransport(handler)).wake())
    assert deploys == []


def test_max_pods_can_be_raised(env):
    env.setenv("RUNPOD_MAX_PODS", "2")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if "podFindAndDeployOnDemand" in body.get("query", ""):
            return httpx.Response(200, json={"data": {"podFindAndDeployOnDemand": {"id": "new", "name": "video-studio-gpu"}}})
        return httpx.Response(200, json={"data": {"myself": {"pods": [
            {"id": "old", "name": "wan22-test", "desiredStatus": "RUNNING"}]}}})

    assert run(GpuManager(transport=httpx.MockTransport(handler)).wake())["podId"] == "new"
