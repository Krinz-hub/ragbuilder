#!/usr/bin/env bash
# Starts the local model server (if needed) and RAG Builder. Options: PORT, HOST, NO_BROWSER=1, SKIP_OLLAMA=1
set -euo pipefail
cd "$(dirname "$0")"
[ -d .venv ] || { echo "Run ./setup.sh first."; exit 1; }
set -a; [ -f .env ] && . ./.env; set +a
PORT="${PORT:-8000}"

if [ -z "${SKIP_OLLAMA:-}" ] && command -v ollama >/dev/null; then
  if ! curl -fs http://localhost:11434/api/tags >/dev/null 2>&1; then
    echo "Starting Ollama..."
    nohup ollama serve >ollama.log 2>&1 &
    for _ in $(seq 1 20); do curl -fs http://localhost:11434/api/tags >/dev/null 2>&1 && break; sleep 1; done
  fi
fi

. .venv/bin/activate
URL="http://localhost:$PORT"
if [ -z "${NO_BROWSER:-}" ]; then
  (sleep 2; xdg-open "$URL" 2>/dev/null || open "$URL" 2>/dev/null || true) &
fi
echo "RAG Builder is running at $URL  (Ctrl+C to stop)"
exec uvicorn app:app --host "${HOST:-127.0.0.1}" --port "$PORT"
