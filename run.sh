#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"
PORT="${1:-8777}"
if ! [[ "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then
  echo "Invalid port: $PORT" >&2
  exit 2
fi
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port $PORT is already in use; run ./manage.sh status or choose another port." >&2
  exit 1
fi

# Advertise the bind host to the app so it can refuse to start off-loopback.
export ACD_BIND_HOST="127.0.0.1"

if [[ "${ACD_RELOAD:-0}" == "1" ]]; then
  echo "Starting dashboard in development reload mode on http://127.0.0.1:$PORT"
  exec ./.venv/bin/uvicorn server:app --host 127.0.0.1 --port "$PORT" --reload
fi

echo "Starting dashboard on http://127.0.0.1:$PORT"
exec ./.venv/bin/uvicorn server:app --host 127.0.0.1 --port "$PORT"
