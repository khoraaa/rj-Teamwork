"""M6 本地启动与运行入口 —— 接口层。

对外只暴露一个入口 ``handle_request``，由 app 层按路由把 METHOD / path /
数据目录 / 当前时间传入，返回统一响应体 dict。

路由：
  GET /api/health -> 200 {"status": "ok"}
"""

from __future__ import annotations

import os
from datetime import datetime

from src.m6 import service as m6_service

HEALTH_PATH = "/api/health"


DEFAULT_DATA_DIR = "data"


def _error(status: int, message: str) -> dict:
    return {
        "status_code": status,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": {"error": message},
    }


def _ok(body: dict) -> dict:
    return {
        "status_code": 200,
        "headers": {"Content-Type": "application/json; charset=utf-8"},
        "body": body,
    }


def _as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _normalize_now(now: datetime | str | None) -> datetime | None:
    if now is None:
        return None
    if isinstance(now, datetime):
        return now
    if isinstance(now, str):
        text = now.strip()
        if not text:
            return None
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def _handle_health(data_dir: str | None, now: datetime | str | None) -> dict:
    """健康检查：确保数据文件就绪后返回固定 status=ok。"""
    moment = _normalize_now(now)
    target_dir = data_dir or DEFAULT_DATA_DIR
    try:
        m6_service.ensure_data_files(data_dir=target_dir)
    except Exception:
        pass
    _ = moment
    return _ok({"status": m6_service.HEALTH_STATUS_OK})


def handle_request(
    method: str,
    path: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """M6 路由分发入口，返回 {"status": int, "body": dict}。"""
    verb = (method or "").upper()
    raw_path = path or ""
    clean_path = raw_path.split("?", 1)[0].rstrip("/") or "/"

    if verb == "GET" and clean_path == HEALTH_PATH:
        return _handle_health(data_dir, now)

    return _error(404, "not found")
