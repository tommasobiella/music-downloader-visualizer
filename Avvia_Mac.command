#!/bin/bash
set -e
cd "$(dirname "$0")"

echo "=================================================="
echo "  Music Downloader / Visualizer"
echo "=================================================="

PYTHON_CMD=""
if command -v python3 >/dev/null 2>&1; then
  PYTHON_CMD="python3"
elif command -v python >/dev/null 2>&1; then
  PYTHON_CMD="python"
else
  echo "[ERRORE] Python 3 non trovato. Installalo con Homebrew (brew install python) o da python.org."
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "[AVVISO] FFmpeg non trovato nel PATH. Installalo con: brew install ffmpeg"
fi

if [ -x ".venv/bin/python" ]; then
  APP_PY=".venv/bin/python"
else
  if "$PYTHON_CMD" -c "import fastapi, uvicorn, yt_dlp, demucs, soundfile, webview" >/dev/null 2>&1; then
    APP_PY="$PYTHON_CMD"
  else
    echo "[INFO] Primo avvio: creazione ambiente virtuale .venv..."
    "$PYTHON_CMD" -m venv .venv
    APP_PY=".venv/bin/python"
    "$APP_PY" -m pip install --upgrade pip
    "$APP_PY" -m pip install -r requirements.txt
  fi
fi

echo "[INFO] Avvio server su http://127.0.0.1:18765 ..."
"$APP_PY" server.py
