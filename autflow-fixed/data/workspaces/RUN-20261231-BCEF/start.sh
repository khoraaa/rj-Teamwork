#!/usr/bin/env bash
# 校园二手商品竞价交易平台 —— 启动脚本
# 等价于：python -m src.app（监听 127.0.0.1:3000）
set -euo pipefail
cd "$(dirname "$0")"

if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
elif [ -x "venv/bin/python" ]; then
  PY="venv/bin/python"
else
  PY="python3"
  command -v "$PY" >/dev/null 2>&1 || PY="python"
fi

exec "$PY" -m src.app
