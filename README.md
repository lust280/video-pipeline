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

The `vast` backend sends the upstream workflow [`skills/ltx25-image-to-video/workflows/ltx25_t2v.api.json`](skills/ltx25-image-to-video/workflows/ltx25_t2v.api.json) to ComfyUI **once per scene**, downloads the clips, then joins them (cross-fades, 1080x1920) on the web server. Flow with a Vast key: search offers (`POST /bundles/`) -> create instance (`PUT /asks/{id}/`) -> poll `GET /instances/{id}/` until `running` and port 8188 is mapped -> wait for ComfyUI -> check the required model files via `/object_info` -> `POST /prompt` -> poll `/history/{id}` -> `GET /view` -> **destroy the instance** (also on error/cancel). Endpoints follow <https://docs.vast.ai/api-reference/introduction>.

1. Create an account, add credit, and make an API key at <https://cloud.vast.ai/manage-keys/>.
2. Set `VAST_API_KEY` (Render: Environment tab; local: `.env`). Placeholders like `YOUR_VAST_API_KEY` are treated as "not set".
3. Tell it *what to rent*, one of:
   * `VAST_TEMPLATE_HASH` - open a ComfyUI/LTX template in the Vast console (e.g. the LTX-2.3 ComfyUI template from the Vast docs), copy its hash id. Templates pre-download model weights.
   * `VAST_COMFY_IMAGE` (+ `VAST_ONSTART`) - your own image and a command that starts ComfyUI listening on `0.0.0.0:8188`.
4. Choose the GPU with `VAST_GPU_NAMES` (default RTX 4090 / 5090 / A100 / H100), `VAST_MIN_GPU_RAM_GB` (24), `VAST_DISK_GB` (120), and a price cap `VAST_MAX_DPH` (USD per hour, default 1.50). The cheapest verified on-demand offer that matches is used.
5. Or skip Vast's API entirely: start ComfyUI yourself on any GPU box and set `COMFYUI_URL=http://host:8188` (plus `COMFYUI_AUTH_TOKEN` if a proxy requires a bearer token, `COMFY_SCHEME=https` / `COMFY_VERIFY_TLS=0` for self-signed HTTPS).
6. The server must have the LTX-2.5 weights listed in `skills/ltx25-image-to-video/references/requirements.md` (about 99 GB for the whole pack on the upstream demo). Missing files/nodes are reported before any render starts.

**Honest caveats.** GPU time and a ~20 GB+ model download cost real money and time (first boot can take 10-30 min; each 5-7 s scene a few minutes) - set a price cap and watch the Vast console. The instance is destroyed automatically, but if the web app is killed mid-job, run `python -m webapp.vast list` / `cleanup` (destroys instances labelled `video-pipeline-*`). The Vast/ComfyUI path is verified here only against a fake ComfyUI server and unit tests of the request shapes; it has **not** been run against a real Vast.ai account. Vast's Instance Portal puts ComfyUI behind an HTTPS token proxy; if your template does that, expose ComfyUI directly on a mapped port or set `COMFYUI_AUTH_TOKEN`/`COMFY_SCHEME`. Upstream also notes most workflows are only statically checked, and LTX weights use the Lightricks community license (not OSI-approved). The upstream pack ships LTX workflows for this job; its Wan 2.2 workflows are camera-control / speech-to-video graphs, not a plain text-to-video graph, so the default render uses LTX.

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
* **vast** - настоящая генерация видео на GPU (ComfyUI + воркфлоу LTX-2.5 из upstream) через Vast.ai API или ваш собственный `COMFYUI_URL`. Нужен `VAST_API_KEY` (в `.env.example` лежит заглушка `YOUR_VAST_API_KEY`), шаблон `VAST_TEMPLATE_HASH` или образ `VAST_COMFY_IMAGE`. GPU платный - задайте `VAST_MAX_DPH`; инстанс уничтожается автоматически.
* Локально: `pip install -r requirements.txt && uvicorn webapp.main:app --port 8000`. Деплой на Render: New -> Blueprint -> выбрать репозиторий (`render.yaml` уже готов). Секреты задаются в панели Render (`sync: false`).
* Для максимального качества используйте скиллы upstream (`skills/video-director`) с Claude Code / агентами - см. раздел выше.

## Credits and licence

Upstream: [mojomast/open-higgsfield-skills](https://github.com/mojomast/open-higgsfield-skills), (c) 2026 Kyle Durepos, MIT - see `LICENSE`, `NOTICE`, `THIRD_PARTY_LICENSES.md`. Model weights are not included and carry their own licences. Bundled fonts: DejaVu (free licence, `webapp/assets/fonts/LICENSE-DejaVu.txt`).
