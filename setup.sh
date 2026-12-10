#!/usr/bin/env bash
# One-time setup: Python env, dependencies, local AI models.
# Options (env vars): CHAT_MODEL, EMBED_MODEL, WITH_JS=1 (Playwright for JS-heavy sites), SKIP_OLLAMA=1
set -euo pipefail
cd "$(dirname "$0")"
CHAT_MODEL="${CHAT_MODEL:-qwen2.5:7b-instruct}"
EMBED_MODEL="${EMBED_MODEL:-bge-m3}"
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

command -v python3 >/dev/null || { echo "python3 not found. Install Python 3.9+ first."; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "Python 3.9+ is required."; exit 1; }

say "Creating virtual environment and installing packages"
python3 -m venv .venv
. .venv/bin/activate
pip install -q --upgrade pip
pip install -q -r requirements.txt

JS_LINE=""
if [ "${WITH_JS:-}" = "1" ]; then
  say "Installing Playwright browser (for JavaScript-heavy sites)"
  pip install -q playwright && playwright install chromium
  JS_LINE="USE_PLAYWRIGHT=1"
fi

if [ -z "${SKIP_OLLAMA:-}" ]; then
  if ! command -v ollama >/dev/null; then
    case "$(uname -s)" in
      Linux)  read -rp "Ollama is not installed. Install it now? [y/N] " a
              [[ "$a" =~ ^[Yy] ]] && curl -fsSL https://ollama.com/install.sh | sh ;;
      Darwin) echo "Install Ollama from https://ollama.com/download (or: brew install ollama), then re-run ./setup.sh" ;;
      *)      echo "Install Ollama from https://ollama.com/download, then re-run ./setup.sh" ;;
    esac
  fi
  if command -v ollama >/dev/null; then
    if ! curl -fs http://localhost:11434/api/tags >/dev/null 2>&1; then
      say "Starting Ollama"; nohup ollama serve >ollama.log 2>&1 &
      for _ in $(seq 1 20); do curl -fs http://localhost:11434/api/tags >/dev/null 2>&1 && break; sleep 1; done
    fi
    say "Downloading models (first time only, several GB)"
    ollama pull "$CHAT_MODEL"
    ollama pull "$EMBED_MODEL"
  else
    echo "Skipping model download: Ollama not available."
  fi
fi

if [ ! -f .env ]; then
  cat > .env <<ENV
LLM_BASE=http://localhost:11434/v1
LLM_MODEL=$CHAT_MODEL
EMBED_BASE=http://localhost:11434/v1
EMBED_MODEL=$EMBED_MODEL
$JS_LINE
ENV
  say "Wrote .env"
fi
say "Setup complete. Start the app with: ./start.sh"
