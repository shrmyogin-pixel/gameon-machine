#!/usr/bin/env bash
# Runs ON THE POD: bash /workspace/movie-voice/start_worker.sh [--no-voice]
# Installs what the worker needs and starts it. The voice engine and its model are kept on the network volume, so only
# the first start downloads them. It never stops the Pod: do that in the RunPod console to end billing.
set -euo pipefail
ROOT=/workspace/movie-voice
VENV="$ROOT/venv"
export HF_HOME="$ROOT/hf-cache"

if ! command -v ffmpeg >/dev/null 2>&1; then
    apt-get update && apt-get install -y ffmpeg        # lives on the container disk: needed once per Pod
fi

PYTHON=python3
if [ "${1:-}" != "--no-voice" ]; then
    [ -x "$VENV/bin/python" ] || python3 -m venv --system-site-packages "$VENV"
    PYTHON="$VENV/bin/python"
    if ! "$PYTHON" -c "import chatterbox" >/dev/null 2>&1; then
        # a failed install still leaves rendering available; the PC then speaks with edge-tts
        "$PYTHON" -m pip install chatterbox-tts || echo "chatterbox-tts did not install: rendering only"
    fi
    # The image's own torchvision is built for another torch than the one chatterbox pins (2.6.0); with the mismatch
    # `import torchvision` fails ("operator torchvision::nms does not exist") and chatterbox cannot load. Match it.
    "$PYTHON" -c "import torchvision" >/dev/null 2>&1 || "$PYTHON" -m pip install "torchvision==0.21.0" || true
fi

exec "$PYTHON" "$ROOT/voice_worker.py"
