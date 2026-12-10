#!/usr/bin/env bash
# One-time setup: Python env, dependencies (including pypdf), local AI models, and rags/ folder.
# Options (env vars): CHAT_MODEL, EMBED_MODEL, WITH_JS=1 (Playwright for JS-heavy sites), SKIP_OLLAMA=1, ADMIN_KEY
set -euo pipefail
cd "$(dirname "$0")"
EXPLICIT_CHAT="${CHAT_MODEL:-}"
CHAT_MODEL="${CHAT_MODEL:-qwen2.5:7b-instruct}"
EMBED_MODEL="${EMBED_MODEL:-bge-m3}"
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

command -v python3 >/dev/null || { echo "python3 not found. Install Python 3.10+ first."; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "Python 3.10+ is required."; exit 1; }

say "Creating virtual environment and installing packages"
python3 -m venv .venv
. .venv/bin/activate
pip install -q --upgrade pip
pip install -q -r requirements.txt
mkdir -p rags

JS_LINE=""
if [ "${WITH_JS:-}" = "1" ]; then
  say "Installing Playwright browser (for JavaScript-heavy sites)"
  pip install -q playwright && playwright install chromium
  JS_LINE="USE_PLAYWRIGHT=1"
fi

INSTALLED_CHAT=""
PULLED_EMBED=""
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
    EXISTING="$(ollama list 2>/dev/null | awk 'NR>1 {print $1}' | grep -viE 'embed|bge-|minilm' | head -n1 || true)"
    if [ -n "$EXPLICIT_CHAT" ]; then
      say "Pulling chat model: $CHAT_MODEL"
      ollama pull "$CHAT_MODEL"
      INSTALLED_CHAT="$CHAT_MODEL"
    elif [ -n "$EXISTING" ]; then
      say "Using existing local chat model: $EXISTING"
      INSTALLED_CHAT="$EXISTING"
    else
      say "Downloading default chat model (first time only, several GB)"
      ollama pull "$CHAT_MODEL"
      INSTALLED_CHAT="$CHAT_MODEL"
    fi
    if [ -n "${EMBED_MODEL:-}" ]; then
      say "Downloading embedding model: $EMBED_MODEL"
      ollama pull "$EMBED_MODEL" && PULLED_EMBED="$EMBED_MODEL" || echo "Skipping embedding model (BM25 + char-ngram fallback active)."
    fi
  else
    echo "Skipping model download: Ollama not available."
  fi
fi

if [ ! -f .env ]; then
  {
    echo "LLM_BASE=http://localhost:11434/v1"
    [ -n "$INSTALLED_CHAT" ] && echo "LLM_MODEL=$INSTALLED_CHAT" || echo "# LLM_MODEL=auto-detected from Ollama"
    echo "EMBED_BASE=http://localhost:11434/v1"
    [ -n "$PULLED_EMBED" ] && echo "EMBED_MODEL=$PULLED_EMBED" || echo "# EMBED_MODEL= (unset = BM25 + char-ngram search)"
    echo "RAGS_DIR=rags"
    [ -n "${ADMIN_KEY:-}" ] && echo "ADMIN_KEY=$ADMIN_KEY" || echo "# ADMIN_KEY= (unset = open local mode)"
    [ -n "$JS_LINE" ] && echo "$JS_LINE"
  } > .env
  say "Wrote .env"
fi
say "Setup complete. Start the app with: ./start.sh"
