#!/bin/bash
set -eu
cd "$(dirname "$0")"
export APP_DATA_DIR="$(mktemp -d "${TMPDIR:-/tmp}/clinic.XXXXXXXX")"
cp demo/*.json "$APP_DATA_DIR/"
export APP_NOW="2030-03-05T08:00:00+08:00"
export PORT="${PORT:-3001}"
echo "浏览器打开 http://127.0.0.1:$PORT/ ，选择管理员查看统计。"
echo "演示副本位于 $APP_DATA_DIR ，按 Ctrl+C 停止。"
exec bash start.sh
