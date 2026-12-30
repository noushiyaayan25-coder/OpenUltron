# Linux Install (Ubuntu 22.04 / 24.04 x86_64)

## Quick setup (source checkout)

From the repository root:

```bash
chmod +x scripts/setup-ubuntu.sh
./scripts/setup-ubuntu.sh
```

To also install native Tauri desktop build headers:

```bash
./scripts/setup-ubuntu.sh --with-tauri-deps
```

## Manual dependency install

### 1. Ubuntu system packages

```bash
sudo apt-get update
sudo apt-get install -y \
  curl git xdotool wmctrl xclip xsel scrot tesseract-ocr \
  espeak-ng libportaudio2 portaudio19-dev \
  python3-tk python3-gi gir1.2-atspi-2.0 at-spi2-core
```

For building the optional Tauri desktop shell:

```bash
sudo apt-get install -y \
  libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev
```

Optional utilities used by assistant tools:

- Audio / media: `pulseaudio-utils` (`pactl`), `pipewire` / `wireplumber` (`wpctl`), `alsa-utils` (`amixer`), `playerctl`
- Laptop brightness: `brightnessctl`
- Wayland clipboard: `wl-clipboard` (`wl-paste`)

### 2. Python dependencies

Requires Python **3.11–3.13** and [`uv`](https://docs.astral.sh/uv/):

```bash
uv sync --extra server --extra desktop --extra browser --extra ultron-desktop
```

> **Note (Ubuntu 24.04 / Python 3.12+):** `openwakeword` 0.6.0 pulls `tflite-runtime`, which only publishes `cp311` wheels on Linux. `pyproject.toml` skips `openwakeword` on Linux Python 3.12+ (it is not currently imported in `src/`) so `uv sync --extra ultron-desktop` installs cleanly.

Build the native Rust extension (recommended for fast SQLite/BM25/security tools):

```bash
uv run --no-sync maturin develop --manifest-path rust/crates/ultron-python/Cargo.toml
```

### 3. Frontend dependencies & build

Requires **Node.js >= 22.22** (CI pins **npm 11.19.0**):

```bash
cd frontend
npm ci          # if npm 12 is installed, use: npm ci --engine-strict=false
npm run build   # outputs to src/ultron/server/static/
```

## AI engine configuration

Ultron runs cleanly without a cloud key or local model, returning an explicit error until one is configured.

Interactive setup (writes `~/.openjarvis/cloud-keys.env`, never commits secrets):

```bash
uv run --no-sync python -m ultron.launcher --setup
```

### Lightweight setup for a 4 GB RAM Linux laptop

- **Cloud AI (lowest RAM, optional):** set `ULTRON_PROVIDER` (e.g. `openrouter`, `gemini`, `nvidia`) and its API key in `~/.openjarvis/cloud-keys.env`.
- **Local Ollama (offline):** install Ollama (`curl -fsSL https://ollama.com/install.sh | sh`) and pull a tiny model manually:
  ```bash
  ollama pull qwen3:0.6b
  ```
  Then set in `~/.openjarvis/cloud-keys.env`:
  ```env
  OLLAMA_HOST=http://localhost:11434
  OMNIROUTE_LOCAL_FALLBACK=qwen3:0.6b
  ```

Do **not** pull `qwen3.5:2b` or larger vision models on a 4 GB RAM laptop without swap or a GPU.

## Starting Ultron

1. **API server + built dashboard (recommended):**
   ```bash
   uv run --no-sync ultron serve --port 8000
   ```
   Open `http://127.0.0.1:8000` in your browser.

2. **Development UI (with Vite hot reload):**
   ```bash
   uv run --no-sync ultron gui --no-server --api-port 8000 --frontend-port 5173
   ```

3. **Desktop tray / orb companion (X11 session):**
   ```bash
   uv run --no-sync python -m ultron.ultron_desktop
   ```

4. **Diagnostics:**
   ```bash
   uv run --no-sync ultron doctor
   ```

## Supported vs. unsupported on Linux

| Feature | X11 | Wayland | Notes |
| --- | --- | --- | --- |
| FastAPI server, APIs, WebSockets, SQLite DBs | Supported | Supported | Runs headless too |
| React dashboard (production build & Vite) | Supported | Supported | Served from `ultron serve` |
| Native Rust extension (`openjarvis_rust`) | Supported | Supported | Built via `maturin develop` |
| Local OCR (`tesseract`) | Supported | Supported | Local TSV bounding boxes |
| Clipboard (`xclip`/`xsel` or `wl-paste`) | Supported | Supported | Requires helper binary |
| App launch (`.desktop` / PATH) & XDG autostart | Supported | Supported | Uses `~/.config/autostart` |
| Media/volume/brightness/lock/power | Partial | Partial | Uses `wpctl`/`pactl`/`playerctl`/`brightnessctl`/`loginctl`/`systemctl` |
| Pilot Mode desktop control (`xdotool`, `scrot`, `python-xlib`) | Supported | Unsupported | Wayland is honestly reported as unsupported |
| AT-SPI2 accessibility tree | Optional | Unsupported | Requires `python3-pyatspi` / `gi` in the active Python venv |
| Offline TTS (`espeak-ng`) & online TTS (`edge-tts`) | Supported | Supported | Audio hardware required for playback |
| STT (`faster-whisper`) & mic listing | Supported | Supported | Uses PortAudio (`libportaudio2`); ALSA/Pulse/PipeWire |
| Floating Pilot AI cursor overlay (`pilot_cursor.py`) | Unsupported | Unsupported | Win32 layered window only |
| HUD float-to-mini-camera (`float_hud`) | Unsupported | Unsupported | Win32 `SetWindowPos` only |

## Troubleshooting

- **`npm ci` fails with `EBADENGINE`:** Node environments shipping npm 12 conflict with `"npm": ">=11.19.0 <12"` in `frontend/package.json`. Install `npm@11.19.0` or run `npm ci --engine-strict=false`.
- **Pilot Mode says Wayland is unsupported:** Log into an **Ubuntu on Xorg (X11)** session for `xdotool`/`scrot`/Double-Esc automation.
- **No microphone found:** Install `libportaudio2`, check `arecord -l` / PipeWire settings, and run `uv run --no-sync ultron doctor`.
- **No AI configured (HTTP 503 on `/v1/ultron/reply`):** Start Ollama with a pulled model, start OmniRoute (`http://127.0.0.1:20128`), or set `ULTRON_PROVIDER` and its API key in `~/.openjarvis/cloud-keys.env`.
- **Tauri desktop build fails:** Install `libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev` (or run `./scripts/setup-ubuntu.sh --with-tauri-deps`).

## See also

- [Full installer reference](install.md)
