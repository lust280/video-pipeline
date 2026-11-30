#!/usr/bin/env bash
# Run inside the target Vast worker before starting a compatible ComfyUI.
set -euo pipefail

comfy="$(realpath "${1:?Pass the ComfyUI directory}")"
python="${PYTHON_BIN:-python3}"
test -f "$comfy/main.py"
mkdir -p "$comfy/custom_nodes" "$comfy/models/vae" "$comfy/models/diffusion_models"

install_node() {
    local repo="$1" commit="$2" directory="$comfy/custom_nodes/${1##*/}"
    if [ ! -e "$directory" ]; then
        git clone --quiet "https://github.com/$repo.git" "$directory"
        git -C "$directory" checkout --quiet --detach "$commit"
    fi
    if [ "$(git -C "$directory" rev-parse HEAD)" != "$commit" ]; then
        printf 'Existing checkout differs from the verified revision: %s\n' "$directory" >&2
        exit 1
    fi
    "$python" -m pip install -r "$directory/requirements.txt"
}
install_node Kosinkadink/ComfyUI-VideoHelperSuite 775ae691ecbab6a6d09a2c186f95d130cf8a10d3
install_node Fannovel16/ComfyUI-Frame-Interpolation 26545cc2dd95bc3d27f056016300673bdeee78f5

download() {
    local file="$1"
    if [ ! -s "$comfy/models/$file" ]; then
        curl --fail --location --show-error --retry 3 --connect-timeout 20 --continue-at - \
            "https://huggingface.co/Comfy-Org/SeedVR2/resolve/main/$file" \
            --output "$comfy/models/$file.part"
        mv "$comfy/models/$file.part" "$comfy/models/$file"
    fi
}
download vae/seedvr2_ema_vae_fp16.safetensors
download diffusion_models/seedvr2_3b_int8_convrot.safetensors
