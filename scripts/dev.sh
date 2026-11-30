#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "Starting News Planets backend (127.0.0.1:8000) and frontend (127.0.0.1:5173)..."

uv run --directory "$ROOT_DIR/backend" uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload &
BACKEND_PID=$!

npm --prefix "$ROOT_DIR/frontend" run dev &
FRONTEND_PID=$!

cleanup() {
  echo "Stopping dev servers..."
  kill "$BACKEND_PID" "$FRONTEND_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

wait
