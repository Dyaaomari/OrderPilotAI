#!/usr/bin/env bash
# OrderPilot AI - one command to run the demo (macOS / Linux / Git Bash):
#     ./run.sh
# Resets the database (fresh synthetic data, seed 42), starts the courier sandbox
# API on port 8001 in the background, then starts the Streamlit UI.
# Stop with Ctrl+C; the courier API is stopped too.
set -euo pipefail
cd "$(dirname "$0")"

if [ -x .venv/bin/python ]; then PY=.venv/bin/python
elif [ -x .venv/Scripts/python.exe ]; then PY=.venv/Scripts/python.exe
else PY=python3; fi
[ -f .env ] || echo "WARNING: .env not found: copy .env.example to .env and set GOOGLE_API_KEY." >&2

"$PY" -m db.reset
"$PY" -m uvicorn courier_api.main:app --port 8001 &
API_PID=$!
trap 'kill $API_PID 2>/dev/null || true' EXIT
sleep 2
"$PY" -m streamlit run ui/app.py
