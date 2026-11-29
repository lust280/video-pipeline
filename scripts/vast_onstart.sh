#!/usr/bin/env bash
# Boot script for a rented Vast.ai GPU (image: pytorch/pytorch:*-runtime, launch mode ssh_direct).
# Installs a pinned ComfyUI + ComfyUI-GGUF, downloads the LTX-2.5 weights the web app's workflow needs
# (webapp/workflows/ltx25_t2v_gguf.api.json, ~43 GB, all from the ungated unsloth/LTX-2.5-GGUF repo) and starts
# ComfyUI on 0.0.0.0:8188. While it sets up, port 8188 serves /vp-status.txt so the web app can show progress.
#
# Safety: a watchdog destroys THIS instance after VP_MAX_MINUTES (default 90) using the per-instance
# CONTAINER_API_KEY Vast injects (it can only start/stop/destroy this one instance), so a crashed or
# restarted orchestrator can never leave a GPU billing for hours.
#
# The web app passes it as VAST_ONSTART (see README "Connect Vast.ai"); nothing here needs your account key.
set -uo pipefail

COMFY_COMMIT="${VP_COMFY_COMMIT:-b5a432157de6b8884f81104cd02926adf4d597e4}"
GGUF_COMMIT="${VP_GGUF_COMMIT:-6ea2651e7df66d7585f6ffee804b20e92fb38b8a}"
HF_REPO="${VP_HF_REPO:-unsloth/LTX-2.5-GGUF}"
GGUF_FILE="${VP_GGUF_FILE:-distilled/ltx-2.5-22b-distilled-UD-Q4_K_XL.gguf}"
ROOT=/workspace/vp
STATUS_DIR=/root/vpstatus
STATUS="$STATUS_DIR/vp-status.txt"
mkdir -p "$ROOT" "$STATUS_DIR"
# Prefer the image's own Python (conda in pytorch/pytorch); the ssh launch mode may put a bare system python first.
PY=""
for cand in "${VP_PYTHON:-}" /opt/conda/bin/python3 /venv/main/bin/python3 "$(command -v python3)" "$(command -v python)"; do
  if [ -n "$cand" ] && [ -x "$cand" ] && "$cand" -c "import torch" >/dev/null 2>&1; then PY="$cand"; break; fi
done
[ -n "$PY" ] || PY="$(command -v python3 || command -v python)"
# Recent pytorch/pytorch images use Ubuntu's system Python (PEP 668 "externally managed"); this is a throwaway
# container, so installing into it is exactly what we want.
export PIP_BREAK_SYSTEM_PACKAGES=1 PIP_ROOT_USER_ACTION=ignore PIP_DISABLE_PIP_VERSION_CHECK=1
# Better still: a venv that sees the image's torch but installs everything else on top, so pip never has to
# uninstall apt-managed packages. Falls back to the plain interpreter if the image has no venv/ensurepip.
if [ ! -x "$ROOT/venv/bin/python" ]; then "$PY" -m venv --system-site-packages "$ROOT/venv" >/dev/null 2>&1 || rm -rf "$ROOT/venv"; fi
if [ -x "$ROOT/venv/bin/python" ] && "$ROOT/venv/bin/python" -m pip --version >/dev/null 2>&1; then PY="$ROOT/venv/bin/python"; fi

say() { echo "$(date -u +%H:%M:%S) $*" | tee -a "$STATUS"; }

# ---- 0. watchdog (self-destruct) -------------------------------------------------------------
# Disabled when VP_KEEP_INSTANCE=1 or VP_MAX_MINUTES=0 (persistent GPU reused across jobs).
if [ -n "${CONTAINER_API_KEY:-}" ] && [ -n "${CONTAINER_ID:-}" ] \
   && [ "${VP_KEEP_INSTANCE:-0}" != "1" ] && [ "${VP_MAX_MINUTES:-90}" != "0" ]; then
  nohup "$PY" - "${VP_MAX_MINUTES:-90}" >/root/vp-watchdog.log 2>&1 <<'PYEOF' &
import os, sys, time, urllib.request
time.sleep(float(sys.argv[1]) * 60)
for _ in range(10):
    try:
        req = urllib.request.Request(f"https://console.vast.ai/api/v0/instances/{os.environ['CONTAINER_ID']}/",
                                     method="DELETE", headers={"Authorization": "Bearer " + os.environ["CONTAINER_API_KEY"]})
        print(urllib.request.urlopen(req, timeout=30).read()[:200]); break
    except Exception as e:
        print("destroy failed:", e); time.sleep(30)
PYEOF
  say "watchdog: this instance destroys itself after ${VP_MAX_MINUTES:-90} min"
else
  say "watchdog: disabled (persistent instance)"
fi

# ---- 1. status server on 8188 while we set up ------------------------------------------------
"$PY" -m http.server 8188 --bind 0.0.0.0 --directory "$STATUS_DIR" >/root/vp-status-server.log 2>&1 &
STATUS_PID=$!
say "setup started on $(nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null | head -1)"
say "python: $PY ($("$PY" -c 'import sys,torch;print(sys.version.split()[0], "torch", torch.__version__, "cuda", torch.cuda.is_available())' 2>&1 | tail -1)); pip: $("$PY" -m pip --version 2>&1 | cut -c1-60)"

# ---- 2. ComfyUI (pinned tarball, no git needed) + ComfyUI-GGUF ---------------------------------
fetch() { "$PY" -c "import sys,urllib.request,tarfile,io; tarfile.open(fileobj=io.BytesIO(urllib.request.urlopen(sys.argv[1], timeout=300).read())).extractall(sys.argv[2])" "$1" "$2"; }
if [ ! -f "$ROOT/ComfyUI/main.py" ]; then
  say "downloading ComfyUI @ ${COMFY_COMMIT:0:7}"
  fetch "https://github.com/comfyanonymous/ComfyUI/archive/$COMFY_COMMIT.tar.gz" "$ROOT" && mv "$ROOT/ComfyUI-$COMFY_COMMIT" "$ROOT/ComfyUI" || { say "ERROR: ComfyUI download failed"; exit 1; }
  fetch "https://github.com/city96/ComfyUI-GGUF/archive/$GGUF_COMMIT.tar.gz" "$ROOT/ComfyUI/custom_nodes" && mv "$ROOT/ComfyUI/custom_nodes/ComfyUI-GGUF-$GGUF_COMMIT" "$ROOT/ComfyUI/custom_nodes/ComfyUI-GGUF" || { say "ERROR: ComfyUI-GGUF download failed"; exit 1; }
fi
C="$ROOT/ComfyUI"

say "installing Python packages + downloading models in parallel"
( "$PY" -m pip install -q --no-cache-dir -r "$C/requirements.txt" -r "$C/custom_nodes/ComfyUI-GGUF/requirements.txt" > /root/vp-pip.log 2>&1 \
    && echo ok > /root/vp-pip.done || echo fail > /root/vp-pip.done ) &

# ---- 3. models (huggingface_hub with hf_xet; set HF_TOKEN in the instance env only if HF rate-limits) ----
# These five files are used by both the T2V and I2V GGUF graphs; I2V needs no extra weights.
"$PY" -m pip install -q --no-cache-dir -U "huggingface_hub[hf_xet]>=0.34" >> /root/vp-pip-hf.log 2>&1 \
  || { say "ERROR: pip install huggingface_hub failed: $(tail -c 600 /root/vp-pip-hf.log)"; exit 1; }
mkdir -p "$C/models/diffusion_models" "$C/models/text_encoders" "$C/models/vae" "$C/models/latent_upscale_models"
"$PY" - "$HF_REPO" "$GGUF_FILE" "$C/models" "$STATUS" > /root/vp-download.log 2>&1 <<'PYEOF'
import os, sys, time, threading
from concurrent.futures import ThreadPoolExecutor
from huggingface_hub import hf_hub_download
repo, gguf, models, status = sys.argv[1:5]
files = [(gguf, "diffusion_models"),
         ("text_encoders/gemma4-12b-with-proj-ltx-2.5-bf16.safetensors", "text_encoders"),
         ("vae/ltx-2.5-video-vae-conv-bf16.safetensors", "vae"),
         ("vae/ltx-2.5-audio-vae-bf16.safetensors", "vae"),
         ("latent_upscale_models/ltx-2.5-latent-spatial-upscaler-x2-bf16-1.0.safetensors", "latent_upscale_models")]
cache = "/workspace/hf"
done = threading.Event()
def say(msg):
    with open(status, "a") as f:
        f.write(time.strftime("%H:%M:%S", time.gmtime()) + " " + msg + "\n")
def ticker():
    t0 = time.time()
    while not done.wait(30):
        size = 0
        for dp, _, fns in os.walk(cache):
            for fn in fns:
                try: size += os.path.getsize(os.path.join(dp, fn))
                except OSError: pass
        say(f"models: {size/1e9:.1f} of ~43.3 GB downloaded ({int(time.time()-t0)} s)")
threading.Thread(target=ticker, daemon=True).start()
def get(item):
    name, sub = item
    for attempt in range(4):
        try:
            p = hf_hub_download(repo, name, local_dir=cache)
            dst = os.path.join(models, sub, os.path.basename(name))
            if not os.path.exists(dst): os.symlink(p, dst)
            say(f"model ready: {os.path.basename(name)}")
            return
        except Exception as e:
            say(f"retry {attempt+1} {os.path.basename(name)}: {str(e)[:200]}"); time.sleep(10)
    raise SystemExit(f"download failed: {name}")
with ThreadPoolExecutor(5) as ex:
    list(ex.map(get, files))
done.set()
PYEOF
rc=$?
[ $rc -eq 0 ] || { say "ERROR: model download failed (exit $rc): $(tail -c 900 /root/vp-download.log)"; exit 1; }

while [ ! -f /root/vp-pip.done ]; do sleep 5; done
if [ "$(cat /root/vp-pip.done)" != ok ]; then say "ERROR: pip install failed: $(tail -c 600 /root/vp-pip.log)"; exit 1; fi

# ---- 4. start ComfyUI on 8188 (replaces the status server) -----------------------------------
say "starting ComfyUI"
kill "$STATUS_PID" 2>/dev/null; sleep 1
cd "$C"
nohup "$PY" main.py --listen 0.0.0.0 --port 8188 --disable-auto-launch > /root/comfyui.log 2>&1 &
COMFY_PID=$!
sleep 60
if ! kill -0 "$COMFY_PID" 2>/dev/null; then
  # ComfyUI died: bring the status page back with its log so the orchestrator can show why
  { echo "ERROR: ComfyUI exited:"; tail -c 1500 /root/comfyui.log; } >> "$STATUS"
  "$PY" -m http.server 8188 --bind 0.0.0.0 --directory "$STATUS_DIR" >/dev/null 2>&1 &
fi
