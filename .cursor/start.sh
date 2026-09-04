#!/usr/bin/env bash
# Per-boot runtime setup for motorID.
#
# The cloud VM has no physical sound card, so `sounddevice`/PortAudio would see
# no input device. This provides a software microphone by running PulseAudio and
# exposing a null-sink monitor as the default capture source, then routing ALSA
# (PortAudio's backend) to PulseAudio. This is best-effort and never fails the
# environment start: on real hardware (the Raspberry Pi field box) it is simply
# a no-op fallback.
set -u

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# Route ALSA (used by PortAudio) to PulseAudio.
if [ ! -f "$HOME/.asoundrc" ]; then
  cat > "$HOME/.asoundrc" <<'EOF'
pcm.!default { type pulse }
ctl.!default { type pulse }
EOF
fi

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp/pulse-runtime}"
mkdir -p "$XDG_RUNTIME_DIR" && chmod 700 "$XDG_RUNTIME_DIR"

# Start PulseAudio if it is not already running.
if ! pactl info >/dev/null 2>&1; then
  pulseaudio --exit-idle-time=-1 --daemonize=yes --log-target=stderr || true
  sleep 2
fi

if pactl info >/dev/null 2>&1; then
  # Create a virtual microphone (null sink monitor) if missing.
  if ! pactl list short sources 2>/dev/null | grep -q '^.*virtmic'; then
    pactl load-module module-null-sink sink_name=virtmic \
      sink_properties=device.description=VirtualMic >/dev/null 2>&1 || true
  fi
  pactl set-default-source virtmic.monitor 2>/dev/null || true
  echo "[start] Virtual audio ready. Default source: $(pactl get-default-source 2>/dev/null || echo unknown)"
else
  echo "[start] PulseAudio unavailable; audiorecord_cmd.py will need real audio hardware."
fi

exit 0
