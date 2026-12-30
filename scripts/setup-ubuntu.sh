#!/usr/bin/env bash
# Ubuntu Linux setup helper for OpenUltron (no automatic large model downloads).
#
# Usage:
#   ./scripts/setup-ubuntu.sh [--with-tauri-deps] [--skip-apt] [--skip-frontend]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WITH_TAURI=0
SKIP_APT=0
SKIP_FRONTEND=0

for arg in "$@"; do
    case "$arg" in
        --with-tauri-deps) WITH_TAURI=1 ;;
        --skip-apt) SKIP_APT=1 ;;
        --skip-frontend) SKIP_FRONTEND=1 ;;
        -h|--help)
            echo "Usage: ./scripts/setup-ubuntu.sh [--with-tauri-deps] [--skip-apt] [--skip-frontend]"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 2
            ;;
    esac
done

if [[ "$(uname -s)" != "Linux" ]]; then
    echo "setup-ubuntu.sh is for Linux hosts." >&2
    exit 1
fi

echo "==> OpenUltron Ubuntu setup ($REPO_ROOT)"

if [[ "$SKIP_APT" -eq 0 ]] && command -v apt-get >/dev/null 2>&1; then
    echo "==> Installing recommended Ubuntu desktop/audio/OCR packages..."
    PKGS=(
        curl git xdotool wmctrl xclip xsel scrot tesseract-ocr
        espeak-ng libportaudio2 portaudio19-dev
        python3-tk python3-gi gir1.2-atspi-2.0 at-spi2-core
    )
    if [[ "$WITH_TAURI" -eq 1 ]]; then
        PKGS+=(libwebkit2gtk-4.1-dev libayatana-appindicator3-dev librsvg2-dev)
    fi
    sudo apt-get update -qq
    sudo apt-get install -y --no-install-recommends "${PKGS[@]}"
else
    echo "==> Skipping apt package installation."
fi

if ! command -v uv >/dev/null 2>&1; then
    echo "==> Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

echo "==> Syncing Python dependencies (server, desktop, browser, ultron-desktop)..."
(cd "$REPO_ROOT" && uv sync --extra server --extra desktop --extra browser --extra ultron-desktop)

if command -v cargo >/dev/null 2>&1; then
    echo "==> Building native Rust extension (openjarvis_rust)..."
    (cd "$REPO_ROOT" && uv run --no-sync maturin develop --manifest-path rust/crates/ultron-python/Cargo.toml)
else
    echo "==> Skipping Rust extension build (cargo not found). Optional: https://rustup.rs"
fi

if [[ "$SKIP_FRONTEND" -eq 0 ]] && command -v node >/dev/null 2>&1; then
    echo "==> Installing frontend dependencies..."
    NPM_MAJOR="$(npm --version 2>/dev/null | cut -d. -f1 || echo 0)"
    if [[ "$NPM_MAJOR" == "11" ]]; then
        (cd "$REPO_ROOT/frontend" && npm ci)
    else
        echo "    Note: frontend/package.json pins npm 11.x (detected $(npm --version)); running with --engine-strict=false."
        (cd "$REPO_ROOT/frontend" && npm ci --engine-strict=false)
    fi
    echo "==> Building production frontend bundle..."
    (cd "$REPO_ROOT/frontend" && npm run build)
fi

echo "==> Running ultron doctor..."
(cd "$REPO_ROOT" && uv run --no-sync ultron doctor)

cat <<'EOF'

Setup complete. Next steps:
  1. Configure an AI provider (optional cloud key or local Ollama):
       uv run --no-sync python -m ultron.launcher --setup
     Or for a 4 GB RAM laptop with Ollama:
       ollama pull qwen3:0.6b
     (Add OLLAMA_HOST=http://localhost:11434 and OMNIROUTE_LOCAL_FALLBACK=qwen3:0.6b
      to ~/.openjarvis/cloud-keys.env.)

  2. Start backend + built web dashboard:
       uv run --no-sync ultron serve --port 8000
     Then open http://127.0.0.1:8000

  3. Start desktop tray/orb companion (optional, X11 session):
       uv run --no-sync python -m ultron.ultron_desktop
EOF
