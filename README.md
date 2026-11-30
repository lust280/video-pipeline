# video-pipeline

Generate **30-40 s before/after renovation videos** (old kitchen -> demolition -> painting -> new cabinets -> island -> reveal) from a prompt or a small manifest, in a browser.

* A **FastAPI web app** (`webapp/`): textarea for a prompt / JSON / YAML manifest, backend selector, *Generate* button, progress bar, video preview, *Download MP4*.
* **`preview` backend** - runs entirely on CPU (Pillow + ffmpeg via `imageio-ffmpeg`), needs **no API keys**: renders a 1080x1920 storyboard video with illustrated title cards, captions, cross-fades and a progress bar. This is what runs on Render.
* **`vast` backend** - the real thing: text-to-video per scene with the upstream **LTX-2.5** ComfyUI workflow on a GPU (rented from [Vast.ai](https://vast.ai) via its REST API, or any ComfyUI server you already have), then ffmpeg joins the scenes. Render only *orchestrates*; no GPU needed there.

This repository is a fork-style copy of **[mojomast/open-higgsfield-skills](https://github.com/mojomast/open-higgsfield-skills)** (MIT, full history kept, `LICENSE`/`NOTICE`/`THIRD_PARTY_LICENSES.md` unchanged). All upstream skills live in `skills/` and the original README is in [`UPSTREAM_README.md`](UPSTREAM_README.md). The web app is new code added on top (MIT as well, see `LICENSE`).

**Live demo:** https://video-pipeline-vfss.onrender.com (Render assigned a suffix because `video-pipeline.onrender.com` was taken. Free plan: first request after idle takes ~1 min to wake up; renders are not persisted).

## Layout

```
webapp/            FastAPI app (main.py), job runner (jobs.py), manifest (manifest.py),
                   preview backend (preview.py), Vast.ai + ComfyUI backend (vast.py, comfy.py),
                   ffmpeg assembly (assemble.py), static UI (static/), bundled DejaVu fonts (assets/)
skills/            upstream open-higgsfield-skills (ComfyUI workflows, video-director, ...)
tests/             pytest suite (renders real MP4s; fake ComfyUI server for the vast path)
render.yaml        Render Blueprint            .env.example   all settings, placeholders only
requirements.txt   runtime deps                UPSTREAM_README.md  the original README
```

## Run locally

Requires Python 3.10+ (no system ffmpeg needed; `imageio-ffmpeg` bundles one - set `FFMPEG_BIN` to use your own).

```bash
python -m venv .venv && source .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                      # optional, preview needs nothing
uvicorn webapp.main:app --reload --port 8000
# open http://localhost:8000  ->  Generate (backend: preview)
```

Or from the shell:

```bash
curl -s localhost:8000/api/default-manifest > m.json
curl -s -X POST localhost:8000/api/jobs -H 'content-type: application/json' \
  -d "$(python -c 'import json;print(json.dumps({"manifest":open("m.json").read(),"backend":"preview"}))')"
# -> {"id":"abc123...","state":"running",...}
curl -s localhost:8000/api/jobs/abc123              # state, progress, message, log
curl -o out.mp4 "localhost:8000/api/jobs/abc123/video?download=1"
```

Tests: `pip install -r requirements-dev.txt && pytest -q`.

### Manifest

```json
{ "id": "kitchen-before-after", "title": "...",
  "brief": {"prompt": "...", "aspect": "9:16", "fps": 24, "style": "photoreal, warm window light"},
  "transition": {"type": "fade", "duration_s": 0.5},
  "scenes": [
    {"id": "s01", "stage": "old", "title": "The old kitchen", "caption": "Dated cabinets...", "duration_s": 5,
     "prompt": "text-to-video prompt used by the vast backend"} ] }
```

`stage` (`old|demolition|painting|cabinets|island|reveal|generic`) picks the illustration for the preview; `prompt` is what the GPU backend renders. Total length must be 3-90 s (the default is 36 s). YAML works too, and a plain sentence is expanded into the default kitchen manifest.
`POST /api/director-manifest` converts the same brief into a manifest for the upstream `video-director` skill (see below).

### API

`GET /healthz` - `GET /api/config` - `GET /api/default-manifest` - `POST /api/validate` - `POST /api/jobs {manifest, backend}` - `GET /api/jobs/{id}` - `POST /api/jobs/{id}/cancel` - `GET /api/jobs/{id}/video[?download=1]` - `POST /api/director-manifest`.

## Deploy on Render

1. Push this repo to GitHub (done for you if you are reading this on GitHub).
2. Render Dashboard -> **New -> Blueprint** -> select the repo. Render reads [`render.yaml`](render.yaml): Python web service `video-pipeline`, free plan, branch `main`, auto-deploy on every commit, `buildCommand: pip install -r requirements.txt`, `startCommand: uvicorn webapp.main:app --host 0.0.0.0 --port $PORT`, health check `/healthz`.
3. Secrets (`VAST_API_KEY`, `VAST_TEMPLATE_HASH`, `COMFYUI_URL`, ...) are declared with `sync: false`: Render asks for them in the dashboard and they are never stored in git. Leave them empty to use only the preview backend.

Notes: the free plan has an **ephemeral disk** (renders live in `/tmp` and vanish on restart; the UI lets you download right away), **512 MB RAM** and a 0.15 shared CPU, so a preview takes a couple of minutes there instead of ~10 s locally, and renders run one at a time. The preview backend auto-detects a tight memory cgroup and renders the storyboard at 720x1280, then scales the finished MP4 to 1080x1920, so it does not get OOM-killed. For persistence or faster full-res encodes, use a paid plan with a `disk:` mounted at `/var/data` and `OUTPUT_DIR=/var/data`.

## Connect Vast.ai (real AI video)

The `vast` backend sends [`webapp/workflows/ltx25_t2v_gguf.api.json`](webapp/workflows/ltx25_t2v_gguf.api.json) (the upstream LTX-2.5 two-pass text-to-video graph, with the 22B distilled DiT loaded as the 14 GB `UD-Q4_K_XL` GGUF) to ComfyUI **once per scene**, downloads the clips, then joins them (cross-fades, 1080x1920) on the web server. Flow: search offers (`POST /bundles/`) -> create instance (`PUT /asks/{id}/`) -> poll `GET /instances/{id}/` until `running` and port 8188 is mapped -> follow the boot script's progress -> check the model files via `/object_info` -> `POST /prompt` -> poll `/history/{id}` -> `GET /view` -> **destroy the instance** (also on error/cancel). Endpoints follow <https://docs.vast.ai/api-reference/introduction>.

**Only `VAST_API_KEY` is required.** Everything else has working defaults:

* Image `pytorch/pytorch:2.14.1-cuda13.0-cudnn9-runtime` (`VAST_COMFY_IMAGE`), launch mode `ssh_direct`, port 8188 mapped.
* On boot it runs [`scripts/vast_onstart.sh`](scripts/vast_onstart.sh) from the commit Render deployed: pinned ComfyUI (`b5a4321`, LTX-2.5 + Gemma-4 support) and ComfyUI-GGUF, then ~43 GB of weights from the ungated [`unsloth/LTX-2.5-GGUF`](https://huggingface.co/unsloth/LTX-2.5-GGUF) repo (GGUF DiT, Gemma-4 12B text encoder, conv video VAE, audio VAE, x2 latent upscaler), then ComfyUI on `0.0.0.0:8188`. Until ComfyUI is up, port 8188 serves `/vp-status.txt`, which the web UI shows as progress (and fails fast on `ERROR:`).
* Offers: Ampere or newer with >= 32 GB VRAM (`VAST_GPU_NAMES`, `VAST_MIN_GPU_RAM_GB`), >= 64 GB RAM, >= 1 Gbps down, CUDA 13 driver, verified, not in CN (HF is slow/blocked there), cheapest first, price cap `VAST_MAX_DPH` (default $1.50/h; anything above $5/h is refused).
* Safety: the instance is destroyed when the job ends (also on error/cancel); it **destroys itself after `VAST_MAX_MINUTES`** (default 90) through its own instance-scoped `CONTAINER_API_KEY`; and on every app start any leftover `video-pipeline-*` instance is destroyed. `GET /api/vast/status` lists rented instances (with header `X-Admin-Token: $ADMIN_TOKEN` also your credit); `POST /api/vast/cleanup` (same header) destroys leftovers.

* Render free plan: the service sleeps after ~15 min without HTTP traffic, which would kill a running job (jobs live in memory). While a job runs the app requests its own public URL (`RENDER_EXTERNAL_URL`, set by Render) every 4 min (`KEEPALIVE_INTERVAL_S`), so closing the tab or locking the phone no longer stops the render. If the server restarts anyway, the GPU is destroyed on startup and the job shows as interrupted.

Setup: 1) create a Vast account, add credit, make a key at <https://cloud.vast.ai/manage-keys/>; 2) set `VAST_API_KEY` (Render: Environment tab; local: `.env`; `YOUR_*` placeholders count as "not set"); 3) pick **vast** in the UI. Overrides: `VAST_TEMPLATE_HASH` (a ComfyUI template from the Vast console instead of the image), `VAST_ONSTART` (your own boot command), `HF_TOKEN` (only if Hugging Face rate-limits the GPU host), `COMFYUI_URL` (skip Vast entirely and use a ComfyUI server you run, plus `COMFYUI_AUTH_TOKEN` / `COMFY_SCHEME=https` / `COMFY_VERIFY_TLS=0` behind a proxy).

**Honest caveats (status 2026-11-28).** Verified on real Vast.ai hardware: offer search, renting, port mapping, the boot script starting and reporting progress/errors through `/vp-status.txt`, error fail-fast, and destroying the instance (also on cancel). Two boot-script bugs were found and fixed that way (PEP 668 system Python in the current PyTorch image; now a `--system-site-packages` venv). **Not yet verified end to end:** the ~43 GB model download, ComfyUI loading LTX-2.5 on the GPU and a finished render - the last test was stopped before the instance finished booting. The first real run may surface another fix. Expect the first boot to take ~10-20 min (image pull + install + download) before the first scene renders; each run pays that again because the instance is destroyed afterwards. LTX weights use the Lightricks community license (not OSI-approved).

## Full-quality pipeline with Claude Code / agents

The web app is a thin renderer. For stills -> image-to-video -> voice-over -> music -> captions -> QC, use the upstream skills (`skills/video-director` is the orchestrator):

```bash
curl -s -X POST localhost:8000/api/director-manifest -H 'content-type: application/json' \
  -d "$(python -c 'import json;print(json.dumps({"manifest":open("m.json").read()}))')" > kitchen.director.json
python skills/video-director/scripts/direct.py validate kitchen.director.json
python skills/video-director/scripts/direct.py run kitchen.director.json --dry-run         # prints the whole plan
python skills/video-director/scripts/direct.py run kitchen.director.json --url $COMFY_URL  # executes (needs ComfyUI + weights)
```

Or point Claude Code / Codex / Cursor at this folder (the skills are plain `SKILL.md` folders; see [`UPSTREAM_README.md`](UPSTREAM_README.md)) and ask: *"use video-director to make a 36 s vertical kitchen before/after"*. On Google Colab use `skills/google-colab-runner`.

## Кратко по-русски

Проект собирает короткие (30-40 с) ролики «до/после» ремонта кухни: старая кухня -> демонтаж -> покраска -> сборка нового гарнитура с островом -> готовый результат. Веб-интерфейс на FastAPI: вводите промпт или манифест (JSON/YAML), выбираете бэкенд, жмёте «Generate», смотрите прогресс, превью и скачиваете MP4.

* **preview** - работает на CPU без ключей (ffmpeg), делает раскадровку 1080x1920; именно он запущен на Render.
* **vast** - настоящая генерация видео на GPU (ComfyUI + воркфлоу LTX-2.5 из upstream) через Vast.ai API или ваш собственный `COMFYUI_URL`. Нужен только `VAST_API_KEY` (в `.env.example` лежит заглушка `YOUR_VAST_API_KEY`): образ, скрипт загрузки моделей и фильтры GPU уже настроены. GPU платный - лимит цены `VAST_MAX_DPH` (по умолчанию $1.50/ч); инстанс уничтожается после задачи и сам себя удаляет через `VAST_MAX_MINUTES` (90 мин).
* Локально: `pip install -r requirements.txt && uvicorn webapp.main:app --port 8000`. Деплой на Render: New -> Blueprint -> выбрать репозиторий (`render.yaml` уже готов). Секреты задаются в панели Render (`sync: false`).
* Для максимального качества используйте скиллы upstream (`skills/video-director`) с Claude Code / агентами - см. раздел выше.

## Credits and licence

Upstream: [mojomast/open-higgsfield-skills](https://github.com/mojomast/open-higgsfield-skills), (c) 2026 Kyle Durepos, MIT - see `LICENSE`, `NOTICE`, `THIRD_PARTY_LICENSES.md`. Model weights are not included and carry their own licences. Bundled fonts: DejaVu (free licence, `webapp/assets/fonts/LICENSE-DejaVu.txt`).

### SeedVR2 for finished portrait videos

Use a running Vast worker with a ComfyUI build that provides the native SeedVR2 nodes. On that worker, run `bash scripts/setup-seedvr2.sh /path/to/ComfyUI` and start or restart ComfyUI when it is idle. The script provisions the native 3B INT8 model and the VideoHelperSuite and RIFE nodes. The Render worker needs FFmpeg and ffprobe.

After provisioning, set `COMFY_SEEDVR2_ENABLED=1` on the application. Open a completed 9:16 video from history, select the resolution and frame rate, and choose **Upscale this video**. The worker uses the existing ComfyUI endpoint or kept Vast instance. The original remains in history beside the new export. The 4K option checks for at least 40 GiB of VRAM. A separate GPU is never rented by the upscale job.

SeedVR2 restores overlapping frame groups (25 frames for 1080p and 13 for 4K, with eight frames of overlap and wavelet color matching). It discards the overlapping context before assembling the timeline. Verified lossless chunks are stored in the private video bucket and reused when rerunning the same source and settings, including after a worker restart. A changed source, size, frame rate or window produces a new checkpoint key. RIFE interpolates frames before conversion to the selected rate. Processing uses FFV1 intermediates and one H.264 CRF 17 export.
