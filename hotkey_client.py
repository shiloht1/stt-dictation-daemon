#!/usr/bin/env python3
"""Global hotkey client for local STT daemon.

Hotkey: Ctrl+Space (toggle start/stop).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import yaml
from pynput import keyboard


def expand_runtime_path(path: str) -> str:
    return path.format(uid=os.getuid())


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError("Config root must be a mapping")
    return data


class IPCClient:
    def __init__(self, socket_path: Path, timeout_sec: float = 240.0):
        self.socket_path = socket_path
        self.timeout_sec = timeout_sec

    def request(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = (json.dumps(payload) + "\n").encode("utf-8")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(self.timeout_sec)
            sock.connect(str(self.socket_path))
            sock.sendall(data)

            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break

        raw = b"".join(chunks).splitlines()
        if not raw:
            return {"ok": False, "error": "empty daemon response"}
        try:
            return json.loads(raw[0].decode("utf-8"))
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"invalid daemon response: {exc}"}


class TextInjector:
    def __init__(self, cfg: dict[str, Any]):
        injection_cfg = cfg.get("injection", {})
        self.mode = str(injection_cfg.get("mode", "clipboard_paste"))
        self.append_space = bool(injection_cfg.get("append_space", True))
        self.dotool_delay_ms = int(injection_cfg.get("dotool_delay_ms", 4))

    @staticmethod
    def _run(cmd: list[str], input_text: str | None = None) -> bool:
        try:
            subprocess.run(
                cmd,
                check=True,
                input=(input_text.encode("utf-8") if input_text is not None else None),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:  # noqa: BLE001
            return False

    def _set_clipboard(self, text: str) -> bool:
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
            return self._run(["wl-copy", "--type", "text/plain;charset=utf-8"], input_text=text)
        if shutil.which("xclip"):
            return self._run(["xclip", "-selection", "clipboard"], input_text=text)
        return False

    def _paste_clipboard(self) -> bool:
        if shutil.which("dotool"):
            return self._run(["dotool", "key", "ctrl+v"])
        if shutil.which("ydotool"):
            # LEFTCTRL down, V down/up, LEFTCTRL up
            return self._run(["ydotool", "key", "29:1", "47:1", "47:0", "29:0"])
        if shutil.which("xdotool"):
            return self._run(["xdotool", "key", "--clearmodifiers", "ctrl+v"])
        return False

    def _direct_type(self, text: str) -> bool:
        if shutil.which("dotool"):
            return self._run(["dotool", "type", "--delay", str(self.dotool_delay_ms), text])
        if shutil.which("ydotool"):
            return self._run(["ydotool", "type", "--key-delay", str(self.dotool_delay_ms), text])
        if shutil.which("xdotool"):
            return self._run(["xdotool", "type", "--clearmodifiers", "--delay", str(self.dotool_delay_ms), text])
        # Last-resort X11 typing fallback without external tools.
        try:
            keyboard.Controller().type(text)
            return True
        except Exception:  # noqa: BLE001
            return False

    def inject(self, text: str) -> bool:
        content = text.strip()
        if not content:
            return True
        if self.append_space:
            content = f"{content} "

        if self.mode == "clipboard_paste":
            if self._set_clipboard(content) and self._paste_clipboard():
                return True

        return self._direct_type(content)


class HotkeyClient:
    def __init__(self, cfg: dict[str, Any]):
        socket_path = cfg.get("socket_path", "/run/user/{uid}/stt-daemon.sock")
        self.ipc = IPCClient(Path(expand_runtime_path(socket_path)))
        self.injector = TextInjector(cfg)

        hotkey_cfg = cfg.get("hotkey", {})
        self.debounce_seconds = float(hotkey_cfg.get("debounce_seconds", 0.35))

        self.recording = False
        self.ctrl_down = False
        self.combo_latched = False
        self.last_trigger_time = 0.0

        self.toggle_lock = threading.Lock()

    @staticmethod
    def notify(msg: str) -> None:
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", "Dictation", msg], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def _toggle(self) -> None:
        with self.toggle_lock:
            if not self.recording:
                resp = self.ipc.request({"cmd": "START"})
                if resp.get("ok"):
                    self.recording = True
                    logging.info("Recording started")
                    self.notify("Recording started")
                else:
                    err = str(resp.get("error", "start failed"))
                    logging.error("START failed: %s", err)
                    self.notify(f"Start failed: {err}")
                return

            resp = self.ipc.request({"cmd": "STOP"})
            self.recording = False
            if not resp.get("ok"):
                err = str(resp.get("error", "stop failed"))
                logging.error("STOP failed: %s", err)
                self.notify(f"Stop failed: {err}")
                return

            text = str(resp.get("text", "")).strip()
            if not text:
                logging.info("No speech recognized")
                self.notify("No speech recognized")
                return

            ok = self.injector.inject(text)
            if ok:
                logging.info("Injected transcript chars=%s", len(text))
                preview = text[:80]
                self.notify(f"Inserted: {preview}")
            else:
                logging.error("Failed to inject transcript")
                self.notify("Transcript ready, but injection failed")

    def on_press(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        if key in {keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r}:
            self.ctrl_down = True
            return

        if key != keyboard.Key.space:
            return

        if not self.ctrl_down:
            return

        if self.combo_latched:
            return

        t = time.monotonic()
        if t - self.last_trigger_time < self.debounce_seconds:
            return

        self.combo_latched = True
        self.last_trigger_time = t
        threading.Thread(target=self._toggle, daemon=True).start()

    def on_release(self, key: keyboard.Key | keyboard.KeyCode) -> None:
        if key in {keyboard.Key.ctrl, keyboard.Key.ctrl_l, keyboard.Key.ctrl_r}:
            self.ctrl_down = False
            return

        if key == keyboard.Key.space:
            self.combo_latched = False

    def run(self) -> None:
        logging.info("Hotkey client started (Ctrl+Space toggle)")
        with keyboard.Listener(on_press=self.on_press, on_release=self.on_release) as listener:
            listener.join()


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="STT hotkey client")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parent / "config.yaml",
        help="Path to config.yaml",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    setup_logging()
    cfg = load_config(args.config)

    client = HotkeyClient(cfg)
    client.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
