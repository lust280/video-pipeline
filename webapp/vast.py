"""Vast.ai backend: rent a GPU, run the upstream LTX text-to-video ComfyUI workflow per scene, assemble.

Vast.ai REST API (https://docs.vast.ai/api-reference/introduction), base https://console.vast.ai/api/v0,
auth `Authorization: Bearer $VAST_API_KEY`:
    POST   /bundles/            search offers            -> {"offers": [...]}
    PUT    /asks/{offer_id}/    create instance          -> {"success": true, "new_contract": <instance id>}
    GET    /instances/{id}/     instance status          -> {"instances": {"actual_status": "running", "public_ipaddr", "ports", ...}}
    DELETE /instances/{id}/     destroy instance (stops all billing)

Two ways to get a ComfyUI server:
  * COMFYUI_URL set  -> use that server directly (no Vast API calls, no key needed).
  * VAST_API_KEY set -> rent an instance from VAST_TEMPLATE_HASH (a ComfyUI template from the Vast console)
                        or VAST_COMFY_IMAGE (+ VAST_ONSTART that starts ComfyUI on 0.0.0.0:8188), and destroy it afterwards.

Nothing here is run automatically by the test-suite against the real service; see README "Vast.ai" for caveats.
"""
from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Callable

import requests

from .assemble import RenderError, cleanup, extract_last_frame, join_clips, join_cut_clips, normalise_clip
from .chain import I2V_NODES, NEGATIVE_PROMPT, scene_prompt
from .comfy import ComfyClient, ComfyError, load_workflow, missing_models, set_inputs
from .config import REPO_ROOT, Settings, is_placeholder
from .fixed_camera import fixed_camera_clip
from .manifest import ASPECT_SIZE
from .preview import find_ffmpeg
from .renovation import condition_workflow
from .storyboard import render_storyboard
from .soundtrack import add_soundtrack

ProgressFn = Callable[[float, str], None]
CancelFn = Callable[[], bool]
LogFn = Callable[[str], None]

COMFY_INTERNAL_PORT = 8188
# Base latent size per aspect (multiples of 32). The upstream LTX-2.5 graph upsamples x2 spatially.
BASE_SIZE = {"9:16": (544, 960), "16:9": (960, 544), "1:1": (768, 768), "4:5": (640, 800)}


class VastError(RuntimeError):
    """Configuration or API failure with a message that is safe to show in the UI."""


class VastClient:
    def __init__(self, api_key: str, base: str = "https://console.vast.ai/api/v0"):
        if is_placeholder(api_key):
            raise VastError(
                "VAST_API_KEY is not set (or still the YOUR_VAST_API_KEY placeholder). Create a key at "
                "https://cloud.vast.ai/manage-keys/ and put it in the environment, or set COMFYUI_URL to an "
                "already-running ComfyUI server. Use the 'preview' backend to render without any keys."
            )
        self.base = base.rstrip("/")
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})

    @property
    def base_v1(self) -> str:
        return self.base.replace("/api/v0", "/api/v1")

    def _call(self, method: str, path: str, base: str | None = None, **kw) -> dict:
        try:
            r = self.s.request(method, (base or self.base) + path, timeout=60, **kw)
        except requests.RequestException as e:
            raise VastError(f"Could not reach the Vast.ai API: {e}") from e
        if r.status_code in (401, 403):
            raise VastError("Vast.ai rejected the API key (HTTP %d). Check VAST_API_KEY and its permissions." % r.status_code)
        if r.status_code == 429:
            raise VastError("Vast.ai rate limit hit (HTTP 429); try again in a minute.")
        if r.status_code >= 400:
            raise VastError(f"Vast.ai API error HTTP {r.status_code} on {method} {path}: {r.text[:300]}")
        try:
            return r.json()
        except ValueError:
            return {}

    def search_offers(self, s: Settings) -> list[dict]:
        names = [n.strip() for n in s.vast_gpu_names.split(",") if n.strip()]
        query = {
            "verified": {"eq": True},
            "rentable": {"eq": True},
            "num_gpus": {"eq": 1},
            "reliability": {"gte": 0.97},
            "direct_port_count": {"gte": 1},
            "disk_space": {"gte": s.vast_disk_gb},
            "dph_total": {"lte": s.vast_max_dph},
            "gpu_ram": {"gte": s.vast_min_gpu_ram_gb * 1000},
            "cpu_ram": {"gte": s.vast_min_cpu_ram_gb * 1000},
            "inet_down": {"gte": s.vast_min_inet_down_mbps},
            "cuda_max_good": {"gte": s.vast_min_cuda},
            "type": "on-demand",
            "order": [["dph_total", "asc"]],
            "limit": 60,
        }
        if names:
            query["gpu_name"] = {"in": names}
        offers = self._call("POST", "/bundles/", json=query).get("offers", []) or []
        excluded = {c.strip().upper() for c in s.vast_exclude_countries.split(",") if c.strip()}
        out = []
        for o in offers:
            ram = float(o.get("gpu_ram") or 0)
            ram_gb = ram / 1000.0 if ram > 1000 else ram  # API reports MB; tolerate GB
            country = str(o.get("geolocation") or "").rsplit(",", 1)[-1].strip().upper()
            if country in excluded:  # e.g. CN: Hugging Face downloads are blocked or very slow there
                continue
            if str(o.get("cpu_arch") or "amd64").lower() not in ("amd64", "x86_64"):
                continue
            if ram_gb >= s.vast_min_gpu_ram_gb and float(o.get("dph_total") or 0) <= s.vast_max_dph:
                out.append(o)
        return sorted(out, key=lambda o: float(o.get("dph_total") or 1e9))

    def create_instance(self, offer_id: int, s: Settings, label: str) -> int:
        body: dict = {"client_id": "me", "label": label, "disk": s.vast_disk_gb}
        env = {f"-p {COMFY_INTERNAL_PORT}:{COMFY_INTERNAL_PORT}": "1"}
        if s.vast_keep_instance:
            # Persistent mode: skip the onstart self-destruct watchdog (VP_MAX_MINUTES=0).
            env["VP_KEEP_INSTANCE"] = "1"
            env["VP_MAX_MINUTES"] = "0"
        else:
            env["VP_MAX_MINUTES"] = str(s.vast_max_minutes)
        if s.hf_token:
            env["HF_TOKEN"] = s.hf_token
        if s.vast_template_hash:
            body["template_hash_id"] = s.vast_template_hash
            body["env"] = env
        else:
            body.update({"image": s.vast_image, "runtype": "ssh_direct", "env": env,
                         "onstart": s.vast_onstart or onstart_command(s.vast_onstart_url)})
        res = self._call("PUT", f"/asks/{offer_id}/", json=body)
        cid = res.get("new_contract")
        if not res.get("success", True) or not cid:
            raise VastError(f"Vast.ai did not create the instance: {str(res)[:300]}")
        return int(cid)

    def credit(self) -> float | None:
        try:
            return float(self._call("GET", "/users/current/").get("credit"))
        except (VastError, TypeError, ValueError):
            return None

    def instance(self, iid: int) -> dict:
        try:
            res = self._call("GET", f"/instances/{iid}/", params={"owner": "me"})
        except VastError as e:
            if "HTTP 410" not in str(e):
                raise
            # v0 endpoint retired: use the v1 list filtered by id
            res = self._call("GET", "/instances/", base=self.base_v1,
                             params={"select_filters": json.dumps({"id": {"eq": int(iid)}})})
        inst = res.get("instances", res)
        if isinstance(inst, list):
            inst = inst[0] if inst else {}
        return inst or {}

    def destroy(self, iid: int) -> None:
        self._call("DELETE", f"/instances/{iid}/")

    def list_instances(self) -> list[dict]:
        """All of the account's instances (GET /api/v1/instances/, keyset-paginated, 25 per page)."""
        out: list[dict] = []
        params: dict = {"limit": 25}
        for _ in range(20):
            res = self._call("GET", "/instances/", base=self.base_v1, params=params)
            inst = res.get("instances", [])
            out.extend(inst if isinstance(inst, list) else [inst])
            if not res.get("next_token"):
                break
            params["after_token"] = res["next_token"]
        return out


def onstart_command(url: str) -> str:
    """Fetch scripts/vast_onstart.sh (plain python, the stock image has no curl/git) and run it in the background."""
    return ("python3 -c \"import urllib.request as u;open('/root/vp_onstart.sh','wb').write(u.urlopen('%s',timeout=120).read())\" "
            "&& nohup bash /root/vp_onstart.sh > /root/vp_onstart.log 2>&1 &" % url)


def setup_status(url: str, token: str = "", verify: bool = True) -> str:
    """Last lines of /vp-status.txt that scripts/vast_onstart.sh serves on port 8188 until ComfyUI is up."""
    try:
        r = requests.get(url.rstrip("/") + "/vp-status.txt", timeout=8, verify=verify,
                         headers={"Authorization": f"Bearer {token}"} if token else {})
        if r.status_code == 200 and "text" in r.headers.get("content-type", "text"):
            return r.text[-3000:]
    except requests.RequestException:
        pass
    return ""


def comfy_url_from_instance(inst: dict, scheme: str = "http") -> str | None:
    """Build the public ComfyUI URL from a Vast instance record, or None if the port is not mapped yet."""
    ports = inst.get("ports") or {}
    mapped = ports.get(f"{COMFY_INTERNAL_PORT}/tcp")
    ip = inst.get("public_ipaddr")
    if mapped and ip:
        return f"{scheme}://{str(ip).strip()}:{mapped[0]['HostPort']}"
    return None


def check_config(s: Settings) -> str | None:
    """Return a user-facing configuration error for the vast backend, or None if it can start."""
    if s.comfy_url_ok():
        return None
    if not s.vast_key_ok():
        return ("The 'vast' backend needs VAST_API_KEY (get one at https://cloud.vast.ai/manage-keys/) "
                "or COMFYUI_URL pointing to a running ComfyUI GPU server. Neither is set. "
                "Use the 'preview' backend to render without keys.")
    if not (s.vast_template_hash or s.vast_image):
        return ("VAST_API_KEY is set, but there is nothing to rent: set VAST_TEMPLATE_HASH (a ComfyUI template from "
                "the Vast console) or VAST_COMFY_IMAGE (+ VAST_ONSTART). See README, 'Connect Vast.ai'.")
    if s.vast_max_dph > 5:
        return "VAST_MAX_DPH is above $5/h; refusing to rent (set a lower cap)."
    return None


def frames_for(seconds: float, fps: int = 24, max_frames: int = 241) -> int:
    """LTX needs 8n+1 frames."""
    n = max(1, round(seconds * fps / 8))
    return min(8 * n + 1, max_frames)


KEEP_LABEL = "video-pipeline-keep"
PIPELINE_LABEL_PREFIX = "video-pipeline-"
TERMINAL_STATES = frozenset({"exited", "offline", "unknown", "destroyed", "stopped"})


def is_pipeline_instance(inst: dict) -> bool:
    return str(inst.get("label") or "").startswith(PIPELINE_LABEL_PREFIX)


def find_reusable_instance(instances: list[dict]) -> dict | None:
    """Pick a non-terminal video-pipeline instance, preferring one that already exposes port 8188."""
    candidates = []
    for inst in instances:
        if not is_pipeline_instance(inst):
            continue
        if str(inst.get("actual_status") or "").lower() in TERMINAL_STATES:
            continue
        candidates.append(inst)
    if not candidates:
        return None
    with_url = [i for i in candidates if comfy_url_from_instance(i)]
    return (with_url or candidates)[0]


def wait_for_instance_url(vast: VastClient, instance_id: int, s: Settings,
                          cancelled: CancelFn, progress: ProgressFn, log: LogFn) -> str:
    """Wait until the instance is running and port 8188 is mapped; return the public ComfyUI URL."""
    t0, url, last_st = time.time(), None, None
    while time.time() - t0 < s.vast_boot_timeout_s:
        if cancelled():
            raise RenderError("cancelled")
        inst = vast.instance(instance_id)
        st = inst.get("actual_status")
        if st != last_st:
            log(f"instance status: {st or 'provisioning'} {str(inst.get('status_msg') or '')[:160]}")
            last_st = st
        progress(0.05, f"Instance status: {st or 'provisioning'} ({int(time.time() - t0)} s)")
        if st in ("exited", "offline", "unknown"):
            raise VastError(f"Vast instance {instance_id} went to state '{st}': {str(inst.get('status_msg') or '')[:200]}")
        if st == "running":
            url = comfy_url_from_instance(inst, s.comfy_scheme)
            if url:
                return url
        time.sleep(10)
    raise VastError("The Vast instance did not expose ComfyUI (port 8188) in time.")


def run_vast(manifest: dict, out_path: Path, s: Settings, job_id: str, progress: ProgressFn,
             cancelled: CancelFn, log: LogFn) -> Path:
    err = check_config(s)
    if err:
        raise VastError(err)
    def _wf(path: str) -> Path:
        return Path(path) if Path(path).is_absolute() else REPO_ROOT / path

    wf_path = _wf(s.comfy_workflow)
    if not wf_path.exists():
        raise VastError(f"Workflow file not found: {wf_path}")
    base_wf = load_workflow(wf_path)
    reference_count = manifest.get("reference_count", 0)
    automatic = manifest.get("automatic_references", False)
    guides = None
    i2v_wf = None
    if reference_count or automatic:
        base_wf = load_workflow(REPO_ROOT / "webapp/workflows/ltx25_t2v_gguf.api.json")
        guides = load_workflow(REPO_ROOT / "skills/ltx25-image-to-video/workflows/ltx25_start_frame_i2v.api.json")
    if automatic or (not reference_count and s.vast_scene_chain):
        i2v_path = _wf(s.comfy_i2v_workflow)
        if not i2v_path.exists():
            raise VastError(f"I2V workflow file not found: {i2v_path}")
        i2v_wf = load_workflow(i2v_path)
    ffmpeg = find_ffmpeg(s)
    work = out_path.parent / (out_path.stem + "_work")
    work.mkdir(parents=True, exist_ok=True)
    vast: VastClient | None = None
    instance_id: int | None = None
    rented_at, rented_dph = 0.0, 0.0

    def cost_note() -> str:
        mins = (time.time() - rented_at) / 60
        return f"GPU rented {mins:.1f} min at ~${rented_dph:.3f}/h = ~${mins / 60 * rented_dph:.3f} (plus tiny disk/bandwidth fees)"

    try:
        # ---- 1. a ComfyUI server
        if s.comfy_url_ok():
            url = s.comfyui_url
            log(f"Using existing ComfyUI server {url}")
        else:
            vast = VastClient(s.vast_api_key, s.vast_api_base)
            if manifest.get("existing_gpu_only"):
                existing = find_reusable_instance([
                    instance for instance in vast.list_instances()
                    if instance.get("actual_status") == "running"
                    and not str(instance.get("label") or "").startswith("video-pipeline-seedvr-")
                ])
                url = comfy_url_from_instance(existing, s.comfy_scheme) if existing else None
                if not url:
                    raise VastError("The fixed-camera profile requires an existing running GPU.")
                # This job borrows the worker and does not own its lifecycle.
                vast = None
            elif s.vast_keep_instance:
                existing = find_reusable_instance(vast.list_instances())
                if existing:
                    instance_id = int(existing["id"])
                    rented_at, rented_dph = time.time(), float(existing.get("dph_total") or 0)
                    log(f"reusing warm GPU instance {instance_id}")
                    progress(0.04, f"Reusing warm GPU instance {instance_id}")
                    url = comfy_url_from_instance(existing, s.comfy_scheme)
                    if not url:
                        url = wait_for_instance_url(vast, instance_id, s, cancelled, progress, log)
                    log(f"ComfyUI expected at {url}")
            if vast is not None and not instance_id:
                progress(0.02, "Searching Vast.ai offers")
                offers = vast.search_offers(s)
                if not offers:
                    raise VastError(
                        f"No Vast.ai offers match (GPU in [{s.vast_gpu_names}], >= {s.vast_min_gpu_ram_gb:g} GB VRAM, "
                        f"<= ${s.vast_max_dph:.2f}/h, {s.vast_disk_gb} GB disk). Raise VAST_MAX_DPH or widen VAST_GPU_NAMES.")
                if s.vast_keep_instance:
                    log("renting new instance")
                for offer in offers[:4]:  # cheap offers get taken fast: fall through to the next one
                    dph = float(offer.get("dph_total", 0))
                    log(f"Renting offer {offer['id']}: {offer.get('gpu_name')} {float(offer.get('gpu_ram', 0)) / 1000:.0f} GB, "
                        f"~${dph:.3f}/h, {offer.get('geolocation') or '?'}")
                    progress(0.04, f"Renting {offer.get('gpu_name')} (~${dph:.2f}/h)")
                    try:
                        label = KEEP_LABEL if s.vast_keep_instance else f"video-pipeline-{job_id}"
                        instance_id = vast.create_instance(int(offer["id"]), s, label)
                        rented_at, rented_dph = time.time(), dph
                        break
                    except VastError as e:
                        log(f"offer {offer['id']} failed: {e}")
                if not instance_id:
                    raise VastError("Could not rent any of the cheapest matching Vast.ai offers; try again in a minute.")
                if s.vast_keep_instance:
                    log(f"Created Vast instance {instance_id} (kept after this job; no self-destruct watchdog)")
                else:
                    log(f"Created Vast instance {instance_id} (destroyed when this job ends; self-destructs after "
                        f"{s.vast_max_minutes} min in any case)")
                url = wait_for_instance_url(vast, instance_id, s, cancelled, progress, log)
                log(f"ComfyUI expected at {url}")

        comfy = ComfyClient(url, s.comfyui_token, s.comfy_verify_tls)
        progress(0.08, "Waiting for ComfyUI to start (installing + downloading ~43 GB of models)")
        last_line = [""]

        def tick(el: float) -> None:
            text = setup_status(url, s.comfyui_token, s.comfy_verify_tls)
            lines = [ln for ln in text.splitlines() if ln.strip()]
            if lines and lines[-1] != last_line[0]:
                last_line[0] = lines[-1]
                log("gpu setup: " + lines[-1][:200])
            if "ERROR:" in text:
                log("gpu setup log (last lines):\n" + "\n".join(lines[-12:])[-1800:])
                raise VastError("GPU setup failed: " + text[text.index("ERROR:"):][:1200])
            progress(0.08, f"GPU setup {int(el)} s: {(lines[-1][9:] if lines else 'booting')[:90]}")

        comfy.wait_ready(s.comfy_ready_timeout_s, cancelled, tick)
        log("ComfyUI is up")
        info = comfy.object_info()
        needed = [base_wf] + ([i2v_wf] if i2v_wf else [])
        missing = []
        for wf in needed:
            missing.extend(missing_models(wf, info))
        if i2v_wf:
            missing.extend(f"node type {n} is not installed" for n in I2V_NODES if n not in info)
        # I2V GGUF uses the same five weight files as T2V; there is nothing extra to download
        # on a warm kept instance, and no restart is required when those files are already there.
        if missing:
            raise VastError(
                "The ComfyUI server is missing what the workflow needs: " + "; ".join(missing[:6])
                + ". The I2V graph uses the same GGUF models as T2V (no extra weights). "
                "If this instance was started from an older image, destroy it with POST /api/vast/cleanup "
                "and start a new job so boot downloads a current setup. "
                "See skills/ltx25-image-to-video/references/requirements.md."
            )
        if i2v_wf:
            log("Scene chaining is on: scene 1 is text-to-video; later scenes are image-to-video "
                "from the previous last frame (same GGUF models, no extra download).")

        references = []
        if guides:
            required = ("LoadImage", "ResizeImageMaskNode", "LTXVPreprocess",
                        "LTXVImgToVideoInplace", "LTXVAddGuide", "LTXVCropGuides")
            unavailable = [node for node in required if node not in info]
            if unavailable:
                raise VastError("ComfyUI is missing reference-frame nodes: " + ", ".join(unavailable))
            progress(0.09, "Uploading reference frames")
            for i in range(reference_count):
                if cancelled():
                    raise RenderError("cancelled")
                references.append(comfy.upload_image(out_path.parent / f"reference-{i}.jpg",
                                                     f"vp-{job_id}-reference-{i}.jpg"))

        # ---- 2. render each shot (chained I2V, or start/end reference frames when provided)
        brief = manifest["brief"]
        fps = 24  # the upstream LTX graph is built for 24 fps
        bw, bh = BASE_SIZE[brief["aspect"]]
        W, H = ASPECT_SIZE[brief["aspect"]]
        scenes = manifest["scenes"]
        n = len(scenes)
        anchors = []
        if automatic:
            anchors = render_storyboard(comfy, base_wf, i2v_wf, scenes, brief, ffmpeg, work,
                                        job_id, bw, bh, s.shot_timeout_s, cancelled, progress)
        fixed_camera = manifest.get("fixed_camera", False)
        shot_files: list[Path] = []
        for i, sc in enumerate(scenes):
            if cancelled():
                raise RenderError("cancelled")
            frames = frames_for(sc["duration_s"], fps, s.max_shot_frames)
            chained = not guides and bool(i2v_wf) and i > 0 and sc["continue_previous"]
            prompt = scene_prompt(brief, sc, chained=chained, index=i)
            if automatic:
                action = sc.get("action") or sc["prompt"]
                prompt = (f"{action} Show the action visibly from start to finish in one continuous shot. "
                          "Maintain the framing and subject identity of the reference images. "
                          "Move objects by physical contact. Avoid objects appearing, disappearing or morphing.")
                if sc.get("after"):
                    prompt += f" The final visible state is: {sc['after']}"
                prompt += f" {brief['style']} {brief['prompt']}"
            graph = i2v_wf if chained else base_wf
            sets = {
                "900.string_a": prompt, "356.width": bw, "356.height": bh, "356.length": frames,
                "366.frames_number": frames, "338.noise_seed": 1000 + (0 if fixed_camera else i), "339.noise_seed": 2000 + (0 if fixed_camera else i),
            }
            if not guides:
                sets["373.text"] = NEGATIVE_PROMPT
            wf = set_inputs(copy.deepcopy(graph), sets)
            if guides:
                start, end = anchors[i] if automatic else (references[i], references[i + 1])
                condition_workflow(wf, guides, start, end)
            elif chained:
                progress(0.10 + 0.75 * i / n, f"Extracting last frame for scene {i + 1}/{n}")
                frame_path = work / f"last_{i:02d}.jpg"
                extract_last_frame(ffmpeg, shot_files[-1], frame_path, W, H, cancelled)
                uploaded = comfy.upload_image(frame_path, f"vp-{job_id}-s{i:02d}.jpg")
                set_inputs(wf, {"401.image": uploaded})
                log(f"scene {sc['id']}: chaining from last frame of scene {i} ({uploaded})")
            start_progress = 0.25 if automatic else 0.10
            span = 0.85 - start_progress
            lo, hi = start_progress + span * i / n, start_progress + span * (i + 1) / n
            kind = "guided I2V" if guides else "I2V" if chained else "T2V"
            progress(lo, f"Rendering scene {i + 1}/{n} on GPU ({kind}): {sc['title']}")
            pid = comfy.submit(wf)
            log(f"scene {sc['id']}: submitted {kind} prompt_id={pid} ({frames} frames @ {bw}x{bh} base)")
            entry = comfy.wait(pid, s.shot_timeout_s, cancelled,
                               lambda el, lo=lo, hi=hi, i=i: progress(min(hi - 0.01, lo + (hi - lo) * min(el / 300, 0.95)),
                                                                        f"Scene {i + 1}/{n} rendering... {int(el)} s"))
            shot_files.append(comfy.download_video(entry, work))
            log(f"scene {sc['id']}: downloaded {shot_files[-1].name}")

        # ---- 3. we have the clips: stop paying before the (CPU) assembly
        if vast and instance_id and not s.vast_keep_instance:
            progress(0.86, "Destroying GPU instance")
            vast.destroy(instance_id)
            log(f"Destroyed Vast instance {instance_id}. {cost_note()}")
            instance_id = None
        elif vast and instance_id and s.vast_keep_instance:
            rate = f" (~${rented_dph:.3f}/h)" if rented_dph else ""
            log(f"Keeping Vast instance {instance_id} running{rate} for the next job. "
                "POST /api/vast/cleanup to destroy it.")

        tdur = 0.0 if i2v_wf or fixed_camera else (manifest["transition"]["duration_s"] if n > 1 else 0.0)
        norm: list[Path] = []
        for i, f in enumerate(shot_files):
            progress(0.88 + 0.07 * i / n, f"Encoding scene {i + 1}/{n}")
            length = scenes[i]["duration_s"] + (tdur if i < n - 1 else 0.0)
            normalized = work / f"norm_{i:02d}.mp4"
            if fixed_camera:
                fixed_camera_clip(ffmpeg, f, normalized, out_path.parent / f"reference-{i}.jpg",
                                  out_path.parent / f"reference-{i+1}.jpg",
                                  out_path.parent / f"reference-{n}.jpg", W, H, fps, length, cancelled)
            else:
                normalise_clip(ffmpeg, f, normalized, W, H, fps, length, s.preview_preset, cancelled)
            norm.append(normalized)
        progress(0.96, "Joining scenes")
        if tdur == 0:
            joined = work / "joined.mp4" if automatic else out_path
            join_cut_clips(ffmpeg, norm, joined, work, cancelled)
            if automatic:
                progress(0.98, "Adding continuous soundtrack")
                add_soundtrack(ffmpeg, joined, out_path, sum(sc["duration_s"] for sc in scenes), cancelled)
        else:
            join_clips(ffmpeg, norm, [sc["duration_s"] for sc in scenes], manifest["transition"]["type"], tdur,
                       W, H, fps, out_path, work, s.preview_preset, cancelled)
        progress(1.0, "Done")
        return out_path
    except (ComfyError, requests.RequestException) as e:
        if str(e) == "cancelled":
            raise RenderError("cancelled") from e
        raise VastError(str(e)) from e
    finally:
        if vast and instance_id and not s.vast_keep_instance:
            try:  # never leave a billed GPU behind (failure, cancel or exception)
                vast.destroy(instance_id)
                log(f"Destroyed Vast instance {instance_id}. {cost_note()}")
            except Exception as e:  # pragma: no cover - best effort, tell the user
                log(f"WARNING: could not destroy Vast instance {instance_id}: {e}. Destroy it in the Vast console!")
        cleanup(work)


def main(argv: list[str] | None = None) -> int:
    """`python -m webapp.vast check|list|cleanup` - small ops helper."""
    import argparse

    from .config import get_settings

    ap = argparse.ArgumentParser(prog="python -m webapp.vast")
    ap.add_argument("cmd", choices=["check", "list", "cleanup"])
    a = ap.parse_args(argv)
    s = get_settings()
    if a.cmd == "check":
        err = check_config(s)
        print("OK" if not err else f"NOT READY: {err}")
        return 0 if not err else 1
    try:
        c = VastClient(s.vast_api_key, s.vast_api_base)
        insts = [i for i in c.list_instances() if str(i.get("label", "")).startswith("video-pipeline-")]
        for i in insts:
            print(i.get("id"), i.get("label"), i.get("actual_status"), i.get("dph_total"))
            if a.cmd == "cleanup":
                c.destroy(int(i["id"]))
                print("  destroyed")
        if not insts:
            print("no video-pipeline-* instances")
        return 0
    except VastError as e:
        print(f"ERROR: {e}")
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
