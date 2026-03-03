# STT Dictation Daemon

A local, always-on speech-to-text dictation system for Linux desktops. Press a hotkey, speak, press it again — your words appear wherever your cursor is. No cloud APIs, no latency penalties, no subscription. Just Whisper running locally on your machine.

## Why this exists

AI-assisted coding tools are changing how we develop software. Products like Codex recently added voice input to their iOS app, letting developers dictate prompts and iterate faster with natural language. But if you're on a Linux desktop — or any non-iOS setup — you're out of luck.

This project fills that gap. It gives you a global dictation hotkey that works across your entire desktop: VS Code, terminal-based AI coding agents, browser-based IDEs, chat windows, or any text field. Speak your thoughts at the speed you think them, and they land exactly where your cursor is.

Whether you're dictating a complex prompt to an AI coding assistant, writing commit messages, drafting documentation, or just avoiding RSI from excessive typing during long development sessions — this tool lets you talk instead of type.

## How it works

The system runs as two lightweight background services:

1. **STT Daemon** (`daemon.py`) — Keeps a [faster-whisper](https://github.com/SYSTRAN/faster-whisper) model warm in memory so transcription is near-instant with no cold-start delay. Listens on a Unix socket for commands.
2. **Hotkey Client** (`hotkey_client.py`) — Listens for the global `Ctrl+Space` hotkey. On the first press it tells the daemon to start recording. On the second press it stops recording, gets the transcript back, and injects it at your cursor position.

Text injection works via clipboard paste (`wl-copy`/`xclip` + simulated `Ctrl+V`) by default, with a character-by-character typing fallback. The client auto-detects your display server (Wayland or X11) and picks the right tools.

Desktop notifications keep you informed at each step.

## System requirements

- **OS:** Linux (tested on Ubuntu/Debian-based distros)
- **Display server:** Wayland or X11
- **Python:** 3.10+
- **GPU (recommended):** NVIDIA GPU with CUDA for fast transcription. Falls back to CPU automatically if CUDA isn't available — it just takes longer.
- **Audio:** Working microphone accessible via ALSA (`arecord`)

## Installation

```bash
git clone https://github.com/shiloht1/stt-dictation-daemon.git
cd stt-dictation-daemon
./install.sh --enable-now
```

The install script will:
1. Install system packages (`python3-venv`, `portaudio`, `wl-clipboard`, `xclip`, `dotool`, `ydotool`)
2. Create a Python virtual environment and install dependencies
3. Register and start two systemd user services

If you prefer to start the services manually later:

```bash
./install.sh
systemctl --user start stt-daemon.service stt-hotkey.service
```

On first run, the daemon will download the Whisper model (~1.5 GB for `distil-large-v3`). Subsequent starts are instant since the model is cached locally.

## Usage

1. Click into any text field (IDE, terminal, browser, chat — anywhere)
2. Press **`Ctrl+Space`** to start recording
3. Speak naturally
4. Press **`Ctrl+Space`** again to stop — your words are transcribed and pasted at the cursor

That's it. The toggle works globally regardless of which application is focused.

### CLI control

For manual control or scripting:

```bash
./bin/sttctl STATUS   # Check daemon state
./bin/sttctl START    # Begin recording
./bin/sttctl STOP     # Stop and transcribe
./bin/sttctl CANCEL   # Discard current recording
./bin/sttctl PING     # Health check
```

### Stop / disable

```bash
./scripts/disable.sh
```

Or manually:

```bash
systemctl --user stop stt-hotkey.service stt-daemon.service
systemctl --user disable stt-hotkey.service stt-daemon.service
```

## Configuration

Edit `config.yaml` and restart the services:

```bash
systemctl --user restart stt-daemon.service stt-hotkey.service
```

### Key settings

| Setting | Default | Description |
|---|---|---|
| `model.name` | `distil-large-v3` | Whisper model variant. `distil-large-v3` is a great balance of speed and accuracy for English. |
| `model.device` | `cuda` | `cuda` for GPU, `cpu` for CPU-only. Auto-falls back to CPU if CUDA fails at runtime. |
| `model.compute_type` | `int8_float16` | Quantization level. `int8_float16` for GPU, `int8` for CPU. |
| `model.language` | `en` | Language code. Remove or leave empty for auto-detection. |
| `hotkey.combo` | `ctrl+space` | Global hotkey to toggle recording. |
| `injection.mode` | `clipboard_paste` | `clipboard_paste` (recommended) or `type` (character-by-character). |
| `vad.min_silence_duration_ms` | `3000` | How long a silence before VAD considers speech ended. Increase if your pauses are being cut off. |
| `limits.max_record_seconds` | `180` | Maximum recording duration per dictation. |

## Project structure

```
stt-dictation-daemon/
  daemon.py              # STT engine — model loading, recording, transcription
  hotkey_client.py       # Global hotkey listener + text injection
  config.yaml            # All runtime settings
  requirements.txt       # Python dependencies
  install.sh             # One-command setup
  bin/
    sttctl               # CLI control utility
  scripts/
    disable.sh           # Stop and disable services
    quick_test.sh        # Smoke test (PING + STATUS)
  systemd/
    stt-daemon.service   # Daemon service unit
    stt-hotkey.service   # Hotkey client service unit
```

## How it works under the hood

- **Recording** uses `arecord` (ALSA) writing to a temp WAV file in `/run/user/$UID/`. This avoids PortAudio runtime dependency issues.
- **Transcription** runs via [faster-whisper](https://github.com/SYSTRAN/faster-whisper), a CTranslate2-based reimplementation of OpenAI Whisper that's significantly faster than the original.
- **Voice Activity Detection (VAD)** uses Silero VAD (built into faster-whisper) to filter silence and reduce hallucinations.
- **IPC** between the hotkey client and daemon is done over a Unix domain socket with JSON messages.
- **Text injection** tries `dotool` > `ydotool` > `xdotool` (with `pynput` as a last resort), and auto-detects Wayland vs X11 for clipboard operations.
- **CUDA fallback:** If the GPU model fails at runtime (missing CUDA libs), the daemon automatically loads a CPU fallback model so dictation keeps working.

## Troubleshooting

**Hotkey not working?**
- Make sure `stt-hotkey.service` is running: `systemctl --user status stt-hotkey.service`
- On Wayland compositors that block input grabbing, you may need to grant permissions to `dotool` or `ydotool`

**No audio captured?**
- Verify your mic works: `arecord -d 3 test.wav && aplay test.wav`
- Check if a specific ALSA device is needed — set `audio.device` in `config.yaml`

**Transcription is slow?**
- Make sure CUDA is available: `python3 -c "import torch; print(torch.cuda.is_available())"`
- If on CPU, consider using a smaller model like `base` or `small` in `config.yaml`

**Text not appearing?**
- Check which injection tools are installed: `which dotool ydotool xdotool wl-copy xclip`
- Try switching `injection.mode` to `type` in `config.yaml`

## License

MIT

---

Built to make AI-assisted development faster for everyone. If you find this useful, enjoy it — and if you improve it, contributions are welcome.
