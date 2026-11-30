#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

MODE="tunnel"
MODE_SET=false
FORCE_BUILD=false

BACKEND_PID=""
FRONTEND_PID=""

usage() {
  cat <<'EOF'
Usage: ./scripts/start.sh [tunnel|dev|lan|local] [--build] [-h|--help]

Modes:
  tunnel   Build frontend if needed, start backend, and expose via Cloudflare Tunnel (default)
  dev      Start backend with --reload (127.0.0.1:8000) and Vite dev server (127.0.0.1:5173)
  lan      Build frontend if needed and bind backend to 0.0.0.0 for LAN / mobile access
  local    Build frontend if needed and start backend locally without cloudflared

Options:
  --build  Force rebuilding frontend/dist before starting (applicable to tunnel, lan, local)
  -h, --help  Show this help message and exit
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    tunnel|dev|lan|local)
      if [[ "$MODE_SET" == true ]]; then
        echo "Error: Multiple modes specified ('$MODE' and '$1')." >&2
        usage >&2
        exit 1
      fi
      MODE="$1"
      MODE_SET=true
      ;;
    --build)
      FORCE_BUILD=true
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown argument '$1'." >&2
      usage >&2
      exit 1
      ;;
  esac
  shift
done

cleanup() {
  local pid
  for pid in "$FRONTEND_PID" "$BACKEND_PID"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
    fi
  done
}
trap cleanup EXIT INT TERM

load_env() {
  if [[ ! -f "$ROOT_DIR/.env" ]]; then
    echo "Error: $ROOT_DIR/.env not found." >&2
    echo "Copy .env.example to .env and set strong APP_ACCESS_TOKEN, ADMIN_API_KEY, and SESSION_SECRET first." >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1091
  source "$ROOT_DIR/.env"
  set +a
}

ensure_frontend_build() {
  if [[ "$FORCE_BUILD" == true || ! -f "$ROOT_DIR/frontend/dist/index.html" ]]; then
    echo "Building frontend bundle..."
    npm --prefix "$ROOT_DIR/frontend" run build
  fi
}

wait_for_backend() {
  local port="${1:-8000}"
  local url="http://127.0.0.1:${port}/api/health"
  local i
  for i in $(seq 1 30); do
    if [[ -n "$BACKEND_PID" ]] && ! kill -0 "$BACKEND_PID" 2>/dev/null; then
      echo "Error: Backend process (PID $BACKEND_PID) exited unexpectedly." >&2
      return 1
    fi
    if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  echo "Error: Timed out waiting for backend health check at $url after 30s." >&2
  return 1
}

run_tunnel() {
  if ! command -v cloudflared >/dev/null 2>&1; then
    echo "Error: cloudflared is not installed. Install it with: brew install cloudflared" >&2
    exit 1
  fi

  load_env
  local host="${HOST:-127.0.0.1}"
  local port="${PORT:-8000}"

  if [[ "$host" != "127.0.0.1" && "$host" != "localhost" ]]; then
    echo "Warning: HOST is set to $host. Keep HOST=127.0.0.1 when exposing via Cloudflare Tunnel."
  fi

  ensure_frontend_build

  echo "Starting News Planets server on http://${host}:${port} ..."
  uv run --directory "$ROOT_DIR/backend" uvicorn app.main:app --host "$host" --port "$port" &
  BACKEND_PID=$!

  wait_for_backend "$port"

  if [[ -n "${CLOUDFLARE_TUNNEL_TOKEN:-}" ]]; then
    echo "Starting named Cloudflare Tunnel (token)..."
    cloudflared tunnel run --token "$CLOUDFLARE_TUNNEL_TOKEN"
  elif [[ -n "${CLOUDFLARE_TUNNEL_NAME:-}" ]]; then
    echo "Starting Cloudflare Tunnel: $CLOUDFLARE_TUNNEL_NAME"
    cloudflared tunnel run "$CLOUDFLARE_TUNNEL_NAME"
  else
    echo "No CLOUDFLARE_TUNNEL_TOKEN or CLOUDFLARE_TUNNEL_NAME set."
    echo "Starting temporary Quick Tunnel to http://${host}:${port} ..."
    cloudflared tunnel --url "http://${host}:${port}"
  fi
}

run_dev() {
  echo "Starting News Planets backend (127.0.0.1:8000) and frontend (127.0.0.1:5173)..."
  uv run --directory "$ROOT_DIR/backend" uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload &
  BACKEND_PID=$!

  npm --prefix "$ROOT_DIR/frontend" run dev &
  FRONTEND_PID=$!

  wait
}

run_lan() {
  load_env
  local port="${PORT:-8000}"

  ensure_frontend_build

  if [[ "${COOKIE_SECURE:-false}" =~ ^[Tt][Rr][Uu][Ee]$ ]]; then
    echo "================================================================================"
    echo "WARNING: COOKIE_SECURE=true in .env!"
    echo "LAN HTTP access cannot save login session cookies when COOKIE_SECURE=true."
    echo "Set COOKIE_SECURE=false in $ROOT_DIR/.env for LAN HTTP access."
    echo "================================================================================"
  fi

  local lan_ip=""
  if command -v ipconfig >/dev/null 2>&1; then
    lan_ip="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
  fi

  echo "Starting News Planets LAN server on 0.0.0.0:${port} ..."
  uv run --directory "$ROOT_DIR/backend" uvicorn app.main:app --host 0.0.0.0 --port "$port" &
  BACKEND_PID=$!

  wait_for_backend "$port"

  if [[ -n "$lan_ip" ]]; then
    echo "Mobile / LAN access URL: http://${lan_ip}:${port}"
  else
    echo "Could not detect LAN IP automatically. Check your Wi-Fi IP and visit http://<LAN-IP>:${port}"
  fi

  wait "$BACKEND_PID"
}

run_local() {
  load_env
  local host="${HOST:-127.0.0.1}"
  local port="${PORT:-8000}"

  ensure_frontend_build

  echo "Starting News Planets local server on http://${host}:${port} ..."
  uv run --directory "$ROOT_DIR/backend" uvicorn app.main:app --host "$host" --port "$port" &
  BACKEND_PID=$!

  wait_for_backend "$port"
  echo "News Planets is ready at http://${host}:${port}"

  wait "$BACKEND_PID"
}

case "$MODE" in
  tunnel) run_tunnel ;;
  dev)    run_dev ;;
  lan)    run_lan ;;
  local)  run_local ;;
esac
