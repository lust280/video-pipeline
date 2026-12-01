"""On-demand GPU pod for Video Studio (sleep when idle, wake on Generate).

Off by default. With GPU_AUTOSLEEP_ENABLED unset the backend keeps using the
fixed POD_API_BASE exactly as before.

When enabled:
* The GPU pod is found by name (RUNPOD_POD_NAME) through the RunPod GraphQL API,
  so the backend keeps no state of its own and survives Render restarts.
* If no pod is running, wake() deploys a new on-demand pod with the same network
  volume (models, ComfyUI and /workspace/t2v live there). Pods with a network
  volume cannot be "stopped" on RunPod, only terminated; terminating loses
  nothing that is on the volume.
* The pod terminates itself after N idle minutes (studio-server/pod/idle_watchdog.py).
* Finished media can be read straight from the network volume through RunPod's
  S3-compatible API while the pod sleeps (presigned GET, no extra dependency).

Secrets only come from the environment. Never commit real values:
RUNPOD_API_KEY=YOUR_RUNPOD_API_KEY, RUNPOD_S3_ACCESS_KEY=YOUR_RUNPOD_S3_USER_ID,
RUNPOD_S3_SECRET_KEY=YOUR_RUNPOD_S3_SECRET.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import os
import time
from typing import Any
from urllib.parse import quote

import httpx

GRAPHQL_URL = "https://api.runpod.io/graphql"
TERMINAL_POD_STATES = {"TERMINATED", "EXITED"}


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def enabled() -> bool:
    return _env("GPU_AUTOSLEEP_ENABLED").lower() in {"1", "true", "yes", "on"}


def config() -> dict[str, Any]:
    return {
        "api_key": _env("RUNPOD_API_KEY"),
        "pod_name": _env("RUNPOD_POD_NAME", "video-studio-gpu"),
        "port": int(_env("RUNPOD_API_PORT", "19123")),
        "volume_id": _env("RUNPOD_NETWORK_VOLUME_ID"),
        "datacenter": _env("RUNPOD_DATACENTER", "EUR-IS-1"),
        # Comma-separated, tried in order. Keep only the 4090 unless the owner approves others.
        "gpu_types": [g.strip() for g in _env("RUNPOD_GPU_TYPES", "NVIDIA GeForce RTX 4090").split(",") if g.strip()],
        "image": _env("RUNPOD_IMAGE", "runpod/pytorch:2.8.0-py3.11-cuda12.8.1-cudnn-devel-ubuntu22.04"),
        "container_disk_gb": int(_env("RUNPOD_CONTAINER_DISK_GB", "30")),
        "boot_script": _env("RUNPOD_BOOT_SCRIPT", "/workspace/t2v/autosleep/pod_boot.sh"),
        "idle_minutes": int(_env("GPU_IDLE_MINUTES", "10")),
        # Hard limit on pods in the whole RunPod account (ours or not). wake() never creates a pod
        # when this many already exist, so a bug or a double tap cannot run up a second bill.
        "max_pods": max(1, int(_env("RUNPOD_MAX_PODS", "1"))),
        "wake_eta_s": int(_env("GPU_WAKE_ETA_SECONDS", "360")),
        "public_key": _env("RUNPOD_SSH_PUBLIC_KEY"),
        "s3_endpoint": _env("RUNPOD_S3_ENDPOINT", "https://s3api-eur-is-1.runpod.io").rstrip("/"),
        "s3_access_key": _env("RUNPOD_S3_ACCESS_KEY"),
        "s3_secret_key": _env("RUNPOD_S3_SECRET_KEY"),
    }


def proxy_base(pod_id: str, port: int) -> str:
    return f"https://{pod_id}-{port}.proxy.runpod.net"


def docker_args(boot_script: str) -> str:
    # Keep RunPod's own /start.sh (SSH etc.) and run our boot script next to it.
    return (
        "bash -c 'mkdir -p /workspace/t2v/logs; "
        f"nohup bash {boot_script} >> /workspace/t2v/logs/boot.log 2>&1 & "
        "exec /start.sh'"
    )


def deploy_input(cfg: dict[str, Any], gpu_type: str) -> dict[str, Any]:
    env = [
        {"key": "GPU_IDLE_MINUTES", "value": str(cfg["idle_minutes"])},
        {"key": "T2V_PORT", "value": str(cfg["port"])},
        # The watchdog only terminates the pod when this is exactly "1".
        {"key": "GPU_IDLE_STOP", "value": "1"},
    ]
    if cfg["public_key"]:
        env.append({"key": "PUBLIC_KEY", "value": cfg["public_key"]})
    return {
        "cloudType": "SECURE",
        "gpuCount": 1,
        "gpuTypeId": gpu_type,
        "name": cfg["pod_name"],
        "imageName": cfg["image"],
        "containerDiskInGb": cfg["container_disk_gb"],
        "volumeInGb": 0,
        "volumeMountPath": "/workspace",
        "networkVolumeId": cfg["volume_id"],
        "dataCenterId": cfg["datacenter"],
        "ports": f"{cfg['port']}/http,8188/http,22/tcp",
        "dockerArgs": docker_args(cfg["boot_script"]),
        "startSsh": True,
        "env": env,
    }


class GpuError(RuntimeError):
    pass


class GpuManager:
    """Finds, wakes and reports the on-demand pod. One instance per process."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport
        self._lock = asyncio.Lock()
        self._cache: tuple[float, dict[str, Any] | None] = (0.0, None)
        self._wake_started: dict[str, float] = {}
        self._live_count = 0

    def _client(self, timeout: float = 20.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout, transport=self._transport)

    async def _gql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = config()
        if not cfg["api_key"]:
            raise GpuError("RUNPOD_API_KEY is not set")
        async with self._client() as client:
            res = await client.post(
                GRAPHQL_URL,
                json={"query": query, "variables": variables or {}},
                headers={"Authorization": "Bearer " + cfg["api_key"]},
            )
        data = res.json()
        if data.get("errors"):
            raise GpuError("; ".join(str(e.get("message")) for e in data["errors"]))
        return data.get("data") or {}

    async def find_pod(self, *, fresh: bool = False) -> dict[str, Any] | None:
        stamp, pod = self._cache
        if not fresh and time.monotonic() - stamp < 15:
            return pod
        cfg = config()
        data = await self._gql(
            "query { myself { pods { id name desiredStatus costPerHr "
            "machine { gpuDisplayName } runtime { uptimeInSeconds } } } }"
        )
        live = [
            p for p in ((data.get("myself") or {}).get("pods") or [])
            if p.get("desiredStatus") not in TERMINAL_POD_STATES
        ]
        self._live_count = len(live)
        pods = [p for p in live if p.get("name") == cfg["pod_name"]]
        pod = pods[0] if pods else None
        self._cache = (time.monotonic(), pod)
        return pod

    async def _healthy(self, base: str) -> bool:
        try:
            async with self._client(timeout=6.0) as client:
                res = await client.get(base + "/health")
            return res.status_code == 200
        except httpx.HTTPError:
            return False

    async def status(self) -> dict[str, Any]:
        cfg = config()
        if not enabled():
            return {"enabled": False, "state": "ready"}
        pod = await self.find_pod()
        if not pod:
            return {"enabled": True, "state": "off", "etaSeconds": cfg["wake_eta_s"]}
        base = proxy_base(pod["id"], cfg["port"])
        if await self._healthy(base):
            self._wake_started.pop(pod["id"], None)
            return {"enabled": True, "state": "ready", "podId": pod["id"], "base": base,
                    "gpu": (pod.get("machine") or {}).get("gpuDisplayName")}
        started = self._wake_started.setdefault(pod["id"], time.monotonic())
        uptime = int(((pod.get("runtime") or {}).get("uptimeInSeconds")) or 0)
        elapsed = max(uptime, int(time.monotonic() - started))
        return {"enabled": True, "state": "starting", "podId": pod["id"], "base": base,
                "etaSeconds": max(30, cfg["wake_eta_s"] - elapsed)}

    async def wake(self) -> dict[str, Any]:
        """Idempotent: returns the current status and deploys a pod only if none exists."""
        if not enabled():
            return {"enabled": False, "state": "ready"}
        async with self._lock:
            pod = await self.find_pod(fresh=True)
            if pod:
                return await self.status()
            cfg = config()
            if not cfg["volume_id"]:
                raise GpuError("RUNPOD_NETWORK_VOLUME_ID is not set")
            if self._live_count >= cfg["max_pods"]:
                raise GpuError(f"another pod is already running ({self._live_count}/{cfg['max_pods']} allowed)")
            errors = []
            for gpu_type in cfg["gpu_types"]:
                try:
                    data = await self._gql(
                        "mutation($input: PodFindAndDeployOnDemandInput) { "
                        "podFindAndDeployOnDemand(input: $input) { id name desiredStatus costPerHr } }",
                        {"input": deploy_input(cfg, gpu_type)},
                    )
                except GpuError as exc:
                    errors.append(f"{gpu_type}: {exc}")
                    continue
                created = data.get("podFindAndDeployOnDemand")
                if created and created.get("id"):
                    self._cache = (time.monotonic(), created)
                    self._wake_started[created["id"]] = time.monotonic()
                    return {"enabled": True, "state": "starting", "podId": created["id"],
                            "base": proxy_base(created["id"], cfg["port"]),
                            "etaSeconds": cfg["wake_eta_s"], "gpuType": gpu_type}
            raise GpuError("No GPU available: " + " | ".join(errors))

    async def ready_base(self) -> str | None:
        """Base URL of a healthy pod, or None while asleep/starting."""
        st = await self.status()
        return st.get("base") if st.get("state") == "ready" else None


# ---- media from the network volume while the pod sleeps -------------------

def media_key(job_id: str, kind: str) -> str | None:
    names = {
        "video": "final.mp4",
        "download": "final.mp4",
        "poster": "poster.jpg",
        "image": "first_frame.png",
    }
    if kind.startswith("part-") and kind.endswith(".mp4"):
        names[kind] = kind
    name = names.get(kind)
    return f"t2v/out/{job_id}/{name}" if name else None


def presign_get(key: str, *, now: dt.datetime | None = None, expires: int = 600) -> str | None:
    """SigV4 presigned GET for RunPod's S3 API (bucket = network volume id)."""
    cfg = config()
    if not (cfg["s3_access_key"] and cfg["s3_secret_key"] and cfg["volume_id"]):
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    day = now.strftime("%Y%m%d")
    region = cfg["datacenter"]
    host = cfg["s3_endpoint"].split("://", 1)[1]
    scope = f"{day}/{region}/s3/aws4_request"
    path = "/" + quote(cfg["volume_id"], safe="") + "/" + quote(key, safe="/")
    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{cfg['s3_access_key']}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(expires),
        "X-Amz-SignedHeaders": "host",
    }
    query = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(params.items()))
    canonical = "\n".join(["GET", path, query, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])

    def _h(key_bytes: bytes, msg: str) -> bytes:
        return hmac.new(key_bytes, msg.encode(), hashlib.sha256).digest()

    k = _h(("AWS4" + cfg["s3_secret_key"]).encode(), day)
    k = _h(k, region)
    k = _h(k, "s3")
    k = _h(k, "aws4_request")
    signature = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    return f"{cfg['s3_endpoint']}{path}?{query}&X-Amz-Signature={signature}"


def rebase_pod_url(url: str, base: str) -> str:
    """Stored URLs carry the pod id of the pod that rendered them; point them at the current pod."""
    marker = ".proxy.runpod.net"
    if url.startswith("https://") and marker in url:
        rest = url.split(marker, 1)[1]
        return base.rstrip("/") + rest
    return url


gpu = GpuManager()
