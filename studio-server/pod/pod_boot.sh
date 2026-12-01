#!/bin/bash
# Boot script for an on-demand Video Studio GPU pod (network volume at /workspace).
# Installed at /workspace/t2v/autosleep/pod_boot.sh. The backend passes it as dockerArgs
# when it deploys a pod (studio-server/gpu_wake.py). Safe to run twice.
set -uo pipefail
echo "[boot] $(date -u +%FT%TZ) pod ${RUNPOD_POD_ID:-?}"
PORT="${T2V_PORT:-19123}"

# 0) ffmpeg/ffprobe are not in the base image (a fresh container disk has none). A static build
#    lives on the volume in /workspace/t2v/bin; t2v.py also adds that dir to PATH itself.
export PATH="/workspace/t2v/bin:$PATH"
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  echo "[boot] ffmpeg missing on the volume, installing from apt"
  (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ffmpeg) >/dev/null 2>&1 \
    || echo "[boot] WARNING: ffmpeg install failed; /health will report not-ready"
fi
echo "[boot] ffmpeg: $(command -v ffmpeg || echo MISSING)  ffprobe: $(command -v ffprobe || echo MISSING)"
WHEELS=/workspace/wheels
cd /workspace/ComfyUI || exit 1

# 1) Python deps live on the container disk, which is fresh on every new pod.
#    Install from the wheel cache on the volume (fast); fall back to PyPI.
REQS=(-r requirements.txt)
for r in custom_nodes/*/requirements.txt; do [ -f "$r" ] && REQS+=(-r "$r"); done
# Exact versions that were installed on the pod this was built from (made once with
# pip list of everything newer than the base image; see AUTOSLEEP_RU.md).
FREEZE=/workspace/t2v/autosleep/requirements-freeze.txt
[ -f "$FREEZE" ] && REQS=(-r "$FREEZE" "${REQS[@]}")
if ! python -c "import av, comfy_kitchen, transformers, accelerate" 2>/dev/null; then
  t0=$(date +%s)
  if [ -d "$WHEELS" ]; then
    pip install -q --no-index --find-links "$WHEELS" "${REQS[@]}" || pip install -q --find-links "$WHEELS" "${REQS[@]}"
  else
    pip install -q "${REQS[@]}"
  fi
  echo "[boot] pip done in $(( $(date +%s) - t0 ))s"
fi

# 2) ComfyUI on :8188
if ! curl -fsS --max-time 3 http://127.0.0.1:8188/system_stats >/dev/null 2>&1; then
  nohup python main.py --listen 0.0.0.0 --port 8188 > /workspace/comfy.log 2>&1 &
fi
for i in $(seq 1 120); do
  curl -fsS --max-time 3 http://127.0.0.1:8188/system_stats >/dev/null 2>&1 && break
  sleep 2
done
echo "[boot] comfy up after ${SECONDS}s"

# 3) t2v API. Its public URL follows the pod id, which changes on every wake.
export T2V_PUBLIC_BASE="https://${RUNPOD_POD_ID}-${PORT}.proxy.runpod.net"
bash /workspace/t2v/start_api.sh
echo "[boot] api up after ${SECONDS}s base=$T2V_PUBLIC_BASE"

# 4) Idle watchdog (terminates this pod only if GPU_IDLE_STOP=1).
nohup python3 /workspace/t2v/autosleep/idle_watchdog.py >> /workspace/t2v/logs/idle_watchdog.log 2>&1 &
