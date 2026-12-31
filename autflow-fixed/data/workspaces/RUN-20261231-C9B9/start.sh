#!/usr/bin/env bash
set -eu
cd "$(dirname "$0")"
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python -m src.app
fi
exec python3 -m src.app
