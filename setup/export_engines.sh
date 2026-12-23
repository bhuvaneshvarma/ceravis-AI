#!/usr/bin/env bash
set -euo pipefail

SETUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=setup/lib.sh
. "$SETUP_DIR/lib.sh"
export_layout
ONNX_ONLY=0
[ "${1:-}" = "--onnx-only" ] && ONNX_ONLY=1
VENV="${VENV:-/tmp/ceravis-export-venv}"
HOST_PYTHON="$(host_python)"
vpy() { if [ -x "$VENV/bin/python" ]; then "$VENV/bin/python" "$@"; else "$VENV/Scripts/python.exe" "$@"; fi; }

cd "$EDGE_DIR"

if [ ! -x "$VENV/bin/python" ] && [ ! -x "$VENV/Scripts/python.exe" ]; then
    echo "== creating export venv at $VENV =="
    "$HOST_PYTHON" -m venv --system-site-packages "$VENV"
    vpy -m pip install --upgrade pip
fi
echo "== export tools (CPU-only torch; inference never uses torch) =="
vpy -c "import torch" 2>/dev/null \
    || vpy -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
vpy -m pip install "ultralytics>=8.4,<9" onnx onnxslim pydantic-settings \
    "scipy>=1.10" opencv-python-headless

set -a
# shellcheck disable=SC1091
. "$EDGE_DIR/infra/env/jetson.env"
set +a

echo "== pass 1: ONNX (venv, CPU torch) =="
vpy "$SETUP_DIR/export_models.py" --onnx-only
if [ "$ONNX_ONLY" = 1 ]; then
    echo; echo "ONNX models in $(models_dir)/ (engines are built on the device)"
    exit 0
fi

echo "== pass 2: TensorRT engines (fresh torch-free process) =="
"$CERAVIS_PYTHON" "$SETUP_DIR/export_models.py"

echo
echo "Engines in $(models_dir)/. Optional cleanup: rm -rf $VENV"
