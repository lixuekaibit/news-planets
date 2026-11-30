#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if [[ ! -f "$ROOT_DIR/.env" ]]; then
  echo "Error: $ROOT_DIR/.env not found."
  echo "Copy .env.example to .env and set strong APP_ACCESS_TOKEN, ADMIN_API_KEY, and SESSION_SECRET first."
  exit 1
fi

set -a
source "$ROOT_DIR/.env"
set +a

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"

if [[ "$HOST" != "127.0.0.1" && "$HOST" != "localhost" ]]; then
  echo "Warning: HOST is set to $HOST. Keep HOST=127.0.0.1 when exposing via Cloudflare Tunnel."
fi

if [[ ! -f "$ROOT_DIR/frontend/dist/index.html" ]]; then
  echo "Building frontend bundle..."
  npm --prefix "$ROOT_DIR/frontend" run build
fi

echo "Starting News Planets server on http://${HOST}:${PORT} ..."
uv run --directory "$ROOT_DIR/backend" uvicorn app.main:app --host "$HOST" --port "$PORT" &
SERVER_PID=$!

cleanup() {
  echo "Shutting down server and tunnel..."
  kill "$SERVER_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

sleep 2

if [[ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]]; then
  echo "Starting named Cloudflare Tunnel..."
  cloudflared tunnel run --token "$CLOUDFLARE_TUNNEL_TOKEN"
elif [[ -n "${CLOUDFLARE_TUNNEL_NAME:-}" ]]; then
  echo "Starting Cloudflare Tunnel: $CLOUDFLARE_TUNNEL_NAME"
  cloudflared tunnel run "$CLOUDFLARE_TUNNEL_NAME"
else
  echo "No CLOUDFLARE_TUNNEL_TOKEN or CLOUDFLARE_TUNNEL_NAME set."
  echo "Starting temporary Quick Tunnel to http://${HOST}:${PORT} ..."
  cloudflared tunnel --url "http://${HOST}:${PORT}"
fi
