"""Minimal ComfyUI HTTP client (POST /prompt, GET /history, GET /view) plus workflow parameter helpers.

Mirrors what the upstream `comfyui-connect` skill does (skills/comfyui-connect/scripts/comfy_client.py) but
with `requests`, bearer-token support and cancel hooks so it can run inside the web app's job thread.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import requests

CancelFn = Callable[[], bool]
VIDEO_EXT = (".mp4", ".webm", ".mov", ".mkv")


class ComfyError(RuntimeError):
    pass


class ComfyClient:
    def __init__(self, base_url: str, token: str = "", verify_tls: bool = True):
        self.base = base_url.rstrip("/")
        self.s = requests.Session()
        self.s.verify = verify_tls
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"
        self.client_id = uuid.uuid4().hex

    def _get(self, path: str, **kw) -> requests.Response:
        return self.s.get(self.base + path, timeout=kw.pop("timeout", 30), **kw)

    def ready(self) -> bool:
        try:
            return self._get("/system_stats", timeout=10).status_code == 200
        except requests.RequestException:
            return False

    def wait_ready(self, timeout_s: float, cancel: CancelFn | None = None, on_tick: Callable[[float], None] | None = None) -> None:
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            if cancel and cancel():
                raise ComfyError("cancelled")
            if self.ready():
                return
            if on_tick:
                on_tick(time.time() - t0)
            time.sleep(5)
        raise ComfyError(f"ComfyUI at {self.base} did not become ready within {int(timeout_s)} s.")

    def object_info(self) -> dict:
        r = self._get("/object_info", timeout=120)
        r.raise_for_status()
        return r.json()

    def upload_image(self, path: Path, name: str) -> str:
        with path.open("rb") as image:
            response = self.s.post(self.base + "/upload/image",
                                   files={"image": (name, image, "image/jpeg")},
                                   data={"type": "input"}, timeout=60)
        response.raise_for_status()
        result = response.json()
        if not result.get("name"):
            raise ComfyError("ComfyUI did not return the uploaded image name.")
        return "/".join(filter(None, (result.get("subfolder"), result["name"])))

    def submit(self, workflow: dict) -> str:
        r = self.s.post(self.base + "/prompt", json={"prompt": workflow, "client_id": self.client_id}, timeout=60)
        if r.status_code != 200:
            raise ComfyError(f"ComfyUI rejected the workflow (HTTP {r.status_code}): {r.text[:600]}")
        pid = r.json().get("prompt_id")
        if not pid:
            raise ComfyError(f"ComfyUI returned no prompt_id: {r.text[:300]}")
        return pid

    def wait(self, prompt_id: str, timeout_s: float, cancel: CancelFn | None = None,
             on_tick: Callable[[float], None] | None = None) -> dict:
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            if cancel and cancel():
                self.interrupt()
                raise ComfyError("cancelled")
            try:
                r = self._get(f"/history/{prompt_id}")
                if r.status_code == 200 and r.json().get(prompt_id):
                    entry = r.json()[prompt_id]
                    st = entry.get("status") or {}
                    if st.get("status_str") == "error":
                        msgs = [m for m in st.get("messages", []) if m and m[0] == "execution_error"]
                        detail = json.dumps(msgs[-1][1])[:600] if msgs else "see ComfyUI log"
                        raise ComfyError(f"ComfyUI execution error: {detail}")
                    if st.get("completed") or entry.get("outputs"):
                        return entry
            except requests.RequestException:
                pass  # transient; keep polling until timeout
            if on_tick:
                on_tick(time.time() - t0)
            time.sleep(3)
        raise ComfyError(f"Timed out after {int(timeout_s)} s waiting for ComfyUI job {prompt_id}.")

    def interrupt(self) -> None:
        try:
            self.s.post(self.base + "/interrupt", timeout=10)
        except requests.RequestException:
            pass

    def download_video(self, entry: dict, dest_dir: Path) -> Path:
        """Download the first video file listed in a /history entry's outputs."""
        for node_out in (entry.get("outputs") or {}).values():
            for key in ("videos", "images", "gifs"):
                for f in node_out.get(key, []) or []:
                    name = f.get("filename", "")
                    if name.lower().endswith(VIDEO_EXT):
                        r = self._get("/view", params={"filename": name, "subfolder": f.get("subfolder", ""), "type": f.get("type", "output")}, timeout=300, stream=True)
                        r.raise_for_status()
                        dest = dest_dir / Path(name).name
                        with open(dest, "wb") as fh:
                            for chunk in r.iter_content(1 << 20):
                                fh.write(chunk)
                        return dest
        raise ComfyError("The ComfyUI job finished but produced no video file in its outputs.")


# --------------------------------------------------------------------------- workflow helpers
def load_workflow(path: Path) -> dict:
    wf = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(wf, dict) or not all(isinstance(v, dict) and "class_type" in v for v in wf.values()):
        raise ComfyError(f"{path} is not a ComfyUI API-format workflow.")
    return wf


def set_inputs(wf: dict, sets: dict[str, Any]) -> dict:
    """Apply {'NODE.INPUT': value} (same addressing as upstream `--set NODE.INPUT=VALUE`)."""
    for key, val in sets.items():
        node, _, inp = key.partition(".")
        if node not in wf:
            raise ComfyError(f"Workflow has no node {node} (needed for {key}).")
        wf[node]["inputs"][inp] = val
    return wf


LOADER_FIELDS = {
    "UNETLoader": "unet_name", "UnetLoaderGGUF": "unet_name", "VAELoader": "vae_name", "CLIPLoader": "clip_name",
    "LatentUpscaleModelLoader": "model_name", "CheckpointLoaderSimple": "ckpt_name", "LoraLoaderModelOnly": "lora_name",
}


def missing_models(wf: dict, info: dict) -> list[str]:
    """Names of model files the workflow references that the server does not list (via /object_info)."""
    missing: list[str] = []
    for nid, node in wf.items():
        ct = node["class_type"]
        if ct not in info:
            missing.append(f"node type {ct} (node {nid}) is not installed")
            continue
        field = LOADER_FIELDS.get(ct)
        if not field or field not in node["inputs"] or isinstance(node["inputs"][field], list):
            continue
        spec = (info[ct].get("input", {}).get("required", {}) or {}).get(field)
        options = spec[0] if spec and isinstance(spec[0], list) else None
        if options is not None and node["inputs"][field] not in options:
            missing.append(f"{field}={node['inputs'][field]} (node {nid}, {ct})")
    return missing
