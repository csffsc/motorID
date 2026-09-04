#!/usr/bin/env bash
# Repository bootstrap for motorID. Idempotent: safe to run repeatedly.
#   - libportaudio2 is required by `sounddevice` (audiorecord_cmd.py).
#   - pulseaudio + libasound2-plugins provide a software audio backend so the
#     recorder can run in a headless VM that has no sound card (see start.sh).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

echo "[install] Installing system dependencies"
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -qq
sudo apt-get install -y --no-install-recommends \
  python3-venv \
  python3-pip \
  libportaudio2 \
  pulseaudio \
  pulseaudio-utils \
  libasound2-plugins

echo "[install] Creating virtual environment"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
fi

echo "[install] Installing Python requirements"
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo "[install] Verifying imports"
.venv/bin/python -c "import numpy, sounddevice; print('numpy', numpy.__version__, '| sounddevice', sounddevice.__version__)"

echo "[install] Done"
