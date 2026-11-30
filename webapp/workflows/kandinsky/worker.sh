#!/usr/bin/env bash
set -euo pipefail
export PYTHONUNBUFFERED=1
export KANDINSKY_HOME=/workspace/kandinsky-cache
export UV_CACHE_DIR=/workspace/uv-cache
export HF_XET_HIGH_PERFORMANCE=1
export PIP_BREAK_SYSTEM_PACKAGES=1
repo=/workspace/kandinsky-6
revision=73b892b730885e02ab58fbf7fc5cb10b78e1e3da
job="$1"
device="$2"
if [ ! -f "$repo/.venv/bin/kandy" ]; then
  echo 'KANDINSKY Installing runtime'
  python3 -m pip install -q uv
  export PATH="$HOME/.local/bin:$PATH"
  mkdir -p "$repo"
  git -C "$repo" init -q
  git -C "$repo" fetch -q --depth 1 https://github.com/kandinskylab/kandinsky-6.git "$revision"
  git -C "$repo" checkout -q --detach FETCH_HEAD
  cd "$repo"
  if [ "$device" = h100 ]; then extra=hopper; else extra=consumer; fi
  uv sync --locked --extra "$extra" --no-dev
fi
cd "$repo"
echo 'KANDINSKY Downloading model weights'
.venv/bin/kandy download pro-distill
echo 'KANDINSKY Loading model'
.venv/bin/python "$job/generate.py" "$job" "$device"
