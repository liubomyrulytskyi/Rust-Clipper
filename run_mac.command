#!/bin/bash
# Подвійний клік — запускає Rust Clipper на Mac.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

if ! command -v ffmpeg >/dev/null; then
  if command -v brew >/dev/null; then
    echo "Встановлюю ffmpeg (один раз)…"; brew install ffmpeg
  else
    echo "Потрібен ffmpeg. Встанови Homebrew з https://brew.sh, потім запусти знову."; read -n1; exit 1
  fi
fi

if [ ! -d .venv ]; then
  echo "Перший запуск: готую середовище…"
  python3 -m venv .venv || { echo "Потрібен Python 3: https://www.python.org/downloads/"; read -n1; exit 1; }
  .venv/bin/pip install -q -r requirements.txt
fi

.venv/bin/python clipper/server.py
