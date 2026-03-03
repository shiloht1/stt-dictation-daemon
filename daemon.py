#!/usr/bin/env python3
"""Local STT daemon with Unix socket control (START/STOP/CANCEL/STATUS).

Audio capture uses `arecord` to avoid PortAudio runtime dependencies.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml
from faster_whisper import WhisperModel


def expand_runtime_path(path: str) -> str:
    return path.format(uid=os.getuid())


def normalize_text(text: str) -> str:
    return " ".join(text.split())


class STTDaemon:
    def __init__(self, config: dict[str, Any]):
        self.config = config

        socket_path = config.get("socket_path", "/run/user/{uid}/stt-daemon.sock")
        log_path = config.get("log_path", "/run/user/{uid}/stt-daemon.log")
        self.socket_path = Path(expand_runtime_path(socket_path))
        self.log_path = Path(expand_runtime_path(log_path))
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        self.audio_cfg = config.get("audio", {})
        self.model_cfg = config.get("model", {})
        self.vad_cfg = config.get("vad", {})
        self.limits_cfg = config.get("limits", {})

        self.sample_rate = int(self.audio_cfg.get("sample_rate", 16000))
        self.channels = int(self.audio_cfg.get("channels", 1))
        self.audio_device = self.audio_cfg.get("device", None)

        self.max_record_seconds = int(self.limits_cfg.get("max_record_seconds", 180))

        self.state_lock = asyncio.Lock()
        self.state = "idle"  # idle | recording | transcribing
        self.started_at_monotonic: float | None = None
        self.last_text = ""

        self.record_proc: subprocess.Popen[bytes] | None = None
        self.record_path: Path | None = None

        self.model = self._load_model()
        self.cpu_fallback_model: WhisperModel | None = None

    def _load_model(self) -> WhisperModel:
        model_name = str(self.model_cfg.get("name", "distil-large-v3"))
        device = str(self.model_cfg.get("device", "cuda"))
        compute_type = str(self.model_cfg.get("compute_type", "int8_float16"))
        cpu_threads = int(self.model_cfg.get("cpu_threads", 4))
        num_workers = int(self.model_cfg.get("num_workers", 2))

        logging.info(
            "Loading model name=%s device=%s compute_type=%s cpu_threads=%s num_workers=%s",
            model_name,
            device,
            compute_type,
            cpu_threads,
            num_workers,
        )
        return WhisperModel(
            model_name,
            device=device,
            compute_type=compute_type,
            cpu_threads=cpu_threads,
            num_workers=num_workers,
        )

    def _load_cpu_fallback_model(self) -> WhisperModel:
        if self.cpu_fallback_model is not None:
            return self.cpu_fallback_model

        model_name = str(self.model_cfg.get("name", "distil-large-v3"))
        cpu_threads = int(self.model_cfg.get("cpu_threads", 4))
        num_workers = int(self.model_cfg.get("num_workers", 2))
        logging.warning("Loading CPU fallback model name=%s", model_name)
        self.cpu_fallback_model = WhisperModel(
            model_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=cpu_threads,
            num_workers=num_workers,
        )
        return self.cpu_fallback_model

    def _start_arecord(self) -> Path:
        runtime_dir = Path(f"/run/user/{os.getuid()}")
        runtime_dir.mkdir(parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(prefix="stt-rec-", suffix=".wav", dir=str(runtime_dir))
        os.close(fd)
        wav_path = Path(raw_path)

        cmd = [
            "arecord",
            "-f",
            "S16_LE",
            "-r",
            str(self.sample_rate),
            "-c",
            str(self.channels),
            "--file-type",
            "wav",
            str(wav_path),
        ]
        if self.audio_device:
            cmd[1:1] = ["-D", str(self.audio_device)]

        self.record_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        self.record_path = wav_path
        return wav_path

    def _stop_arecord(self) -> Path | None:
        proc = self.record_proc
        wav_path = self.record_path
        self.record_proc = None
        self.record_path = None

        if proc is None:
            return wav_path

        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=1.2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                proc.wait(timeout=1.0)

        return wav_path

    def _transcribe_path(self, wav_path: Path | None) -> str:
        if wav_path is None or not wav_path.exists() or wav_path.stat().st_size == 0:
            return ""

        kwargs: dict[str, Any] = {
            "beam_size": int(self.model_cfg.get("beam_size", 1)),
            "best_of": int(self.model_cfg.get("best_of", 1)),
            "condition_on_previous_text": bool(self.model_cfg.get("condition_on_previous_text", False)),
            "temperature": 0.0,
        }

        language = str(self.model_cfg.get("language", "")).strip()
        if language:
            kwargs["language"] = language

        if bool(self.vad_cfg.get("enabled", True)):
            kwargs["vad_filter"] = True
            kwargs["vad_parameters"] = {
                "min_silence_duration_ms": int(self.vad_cfg.get("min_silence_duration_ms", 3000)),
                "speech_pad_ms": int(self.vad_cfg.get("speech_pad_ms", 300)),
            }

        def run_with(model: WhisperModel) -> str:
            segments, _info = model.transcribe(str(wav_path), **kwargs)
            text_local = " ".join(seg.text.strip() for seg in segments if seg.text)
            return normalize_text(text_local)

        try:
            return run_with(self.model)
        except RuntimeError as exc:
            msg = str(exc)
            # Common desktop issue when CUDA runtime libs are missing in user env.
            if "libcublas.so.12" in msg or "cannot be loaded" in msg:
                logging.warning("CUDA transcription unavailable (%s); falling back to CPU", msg)
                cpu_model = self._load_cpu_fallback_model()
                return run_with(cpu_model)
            raise

    async def cmd_start(self) -> dict[str, Any]:
        async with self.state_lock:
            if self.state == "recording":
                return {"ok": True, "state": self.state, "message": "already recording"}
            if self.state == "transcribing":
                return {"ok": False, "state": self.state, "error": "transcription in progress"}

            wav_path = self._start_arecord()
            self.state = "recording"
            self.started_at_monotonic = time.monotonic()
            logging.info("Recording started path=%s", wav_path)
            return {"ok": True, "state": self.state}

    async def cmd_cancel(self) -> dict[str, Any]:
        async with self.state_lock:
            if self.state != "recording":
                return {"ok": True, "state": self.state, "message": "nothing to cancel"}

            wav_path = self._stop_arecord()
            if wav_path is not None:
                with contextlib.suppress(FileNotFoundError):
                    wav_path.unlink()

            self.state = "idle"
            self.started_at_monotonic = None
            logging.info("Recording canceled")
            return {"ok": True, "state": self.state}

    async def cmd_stop(self) -> dict[str, Any]:
        async with self.state_lock:
            if self.state != "recording":
                return {"ok": False, "state": self.state, "error": "not recording"}

            started = self.started_at_monotonic
            elapsed = 0.0 if started is None else max(0.0, time.monotonic() - started)
            self.state = "transcribing"
            wav_path = self._stop_arecord()
            self.started_at_monotonic = None

        if elapsed > self.max_record_seconds:
            logging.warning("Max record time exceeded (%.1fs > %ss)", elapsed, self.max_record_seconds)

        t0 = time.monotonic()
        text = ""
        transcribe_error = ""
        try:
            text = await asyncio.to_thread(self._transcribe_path, wav_path)
        except Exception as exc:  # noqa: BLE001
            transcribe_error = str(exc)
            logging.exception("Transcription failed: %s", transcribe_error)
        t1 = time.monotonic()

        if wav_path is not None:
            with contextlib.suppress(FileNotFoundError):
                wav_path.unlink()

        async with self.state_lock:
            self.last_text = text
            self.state = "idle"

        if transcribe_error:
            return {
                "ok": False,
                "state": self.state,
                "error": f"transcription failed: {transcribe_error}",
                "duration_sec": round(elapsed, 2),
            }

        logging.info("Transcription finished in %.2fs (chars=%s)", t1 - t0, len(text))
        return {"ok": True, "state": self.state, "text": text, "duration_sec": round(elapsed, 2)}

    async def cmd_status(self) -> dict[str, Any]:
        async with self.state_lock:
            elapsed = 0.0
            if self.state == "recording" and self.started_at_monotonic is not None:
                elapsed = max(0.0, time.monotonic() - self.started_at_monotonic)

            return {
                "ok": True,
                "state": self.state,
                "recording_seconds": round(elapsed, 2),
                "last_text": self.last_text,
            }

    async def handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        resp: dict[str, Any] = {"ok": False, "error": "unknown"}
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=15)
            if not line:
                resp = {"ok": False, "error": "empty request"}
                return

            try:
                req = json.loads(line.decode("utf-8"))
            except json.JSONDecodeError:
                resp = {"ok": False, "error": "invalid json"}
            else:
                cmd = str(req.get("cmd", "")).strip().upper()
                if cmd == "START":
                    resp = await self.cmd_start()
                elif cmd == "STOP":
                    resp = await self.cmd_stop()
                elif cmd == "CANCEL":
                    resp = await self.cmd_cancel()
                elif cmd == "STATUS":
                    resp = await self.cmd_status()
                elif cmd == "PING":
                    resp = {"ok": True, "pong": True}
                else:
                    resp = {"ok": False, "error": f"unknown cmd: {cmd}"}
        except Exception as exc:  # noqa: BLE001
            logging.exception("Client handling error: %s", exc)
            resp = {"ok": False, "error": f"daemon exception: {exc}"}
        finally:
            with contextlib.suppress(Exception):
                writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                await writer.drain()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def run(self) -> None:
        if self.socket_path.exists():
            self.socket_path.unlink()

        server = await asyncio.start_unix_server(self.handle_client, path=str(self.socket_path))
        os.chmod(self.socket_path, 0o600)
        logging.info("Socket listening at %s", self.socket_path)

        stop_event = asyncio.Event()

        def _request_stop() -> None:
            stop_event.set()

        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, _request_stop)

        await stop_event.wait()

        server.close()
        await server.wait_closed()

        async with self.state_lock:
            if self.state == "recording":
                wav_path = self._stop_arecord()
                if wav_path is not None:
                    with contextlib.suppress(FileNotFoundError):
                        wav_path.unlink()
            self.state = "idle"

        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()
        logging.info("Daemon shutdown complete")


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError("Config root must be a mapping")
    return data


def setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_path, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local STT daemon")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parent / "config.yaml",
        help="Path to config.yaml",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_config(args.config)

    raw_log_path = cfg.get("log_path", "/run/user/{uid}/stt-daemon.log")
    setup_logging(Path(expand_runtime_path(str(raw_log_path))))

    daemon = STTDaemon(cfg)
    asyncio.run(daemon.run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
