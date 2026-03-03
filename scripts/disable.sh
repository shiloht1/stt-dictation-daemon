#!/usr/bin/env bash
set -euo pipefail
systemctl --user disable --now stt-hotkey.service stt-daemon.service || true
systemctl --user reset-failed stt-hotkey.service stt-daemon.service || true
echo "STT services disabled and stopped."
