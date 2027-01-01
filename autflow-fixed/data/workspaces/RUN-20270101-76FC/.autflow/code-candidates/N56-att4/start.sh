#!/usr/bin/env bash
# Start the multi-tenant ticket & SLA platform.
# Usage: ./start.sh            (honours HOST/APP_HOST, PORT/APP_PORT, APP_DATA_DIR, APP_NOW)
set -euo pipefail

cd "$(dirname "$0")"

if [ -x ".venv/bin/python" ]; then
  PYTHON=".venv/bin/python"
elif [ -x "venv/bin/python" ]; then
  PYTHON="venv/bin/python"
else
  PYTHON="${PYTHON:-python3}"
fi

export HOST="${HOST:-${APP_HOST:-127.0.0.1}}"
export PORT="${PORT:-${APP_PORT:-8000}}"
export APP_DATA_DIR="${APP_DATA_DIR:-data}"

exec "$PYTHON" -m src.app
