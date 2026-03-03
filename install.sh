#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${PROJECT_DIR}/.venv"
ENABLE_NOW=0

if [[ "${1:-}" == "--enable-now" ]]; then
  ENABLE_NOW=1
fi

echo "[1/5] Installing system packages"
sudo apt-get update
sudo apt-get install -y \
  python3-venv python3-dev build-essential \
  libportaudio2 portaudio19-dev \
  wl-clipboard xclip dotool ydotool

echo "[2/5] Building Python venv"
python3 -m venv "${VENV_DIR}"
"${VENV_DIR}/bin/pip" install --upgrade pip setuptools wheel
"${VENV_DIR}/bin/pip" install -r "${PROJECT_DIR}/requirements.txt"

echo "[3/5] Installing user systemd units"
mkdir -p "${HOME}/.config/systemd/user"
install -m 0644 "${PROJECT_DIR}/systemd/stt-daemon.service" "${HOME}/.config/systemd/user/stt-daemon.service"
install -m 0644 "${PROJECT_DIR}/systemd/stt-hotkey.service" "${HOME}/.config/systemd/user/stt-hotkey.service"
systemctl --user daemon-reload

echo "[4/5] Enabling services"
systemctl --user enable stt-daemon.service stt-hotkey.service

if [[ "${ENABLE_NOW}" == "1" ]]; then
  echo "[5/5] Starting services now"
  systemctl --user restart stt-daemon.service
  systemctl --user restart stt-hotkey.service
else
  echo "[5/5] Skipping start (use --enable-now to start immediately)"
fi

echo
echo "Done."
echo "Start now:  systemctl --user start stt-daemon.service stt-hotkey.service"
echo "Stop now:   systemctl --user stop stt-hotkey.service stt-daemon.service"
echo "Status:     systemctl --user status stt-daemon.service stt-hotkey.service"
