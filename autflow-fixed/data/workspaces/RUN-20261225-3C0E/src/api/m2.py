"""M2 空教室查询接口层：GET /api/classrooms。"""

from __future__ import annotations

import json
import logging
from typing import Any

from src.m2.models import ClassroomsQueryError
from src.m2.service import query_classrooms

ROUTE_METHOD = "GET"
ROUTE_PATH = "/api/classrooms"

_UNAUTHORIZED_ERROR = "未登录或会话无效"
_INVALID_QUERY_ERROR = "查询参数非法"
_DATA_ERROR = "教室数据不可用"

_LOGGER = logging.getLogger(__name__)


def _normalize_query(query: dict[str, Any] | None) -> dict[str, str]:
    """把查询参数统一成 str -> str 的映射，忽略值为 None 的项。"""
    if not query:
        return {}
    normalized: dict[str, str] = {}
    for key, value in query.items():
        if value is None:
            continue
        if isinstance(value, bool):
            normalized[str(key)] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            if not value:
                continue
            normalized[str(key)] = str(value[0])
        else:
            normalized[str(key)] = str(value)
    return normalized


def _has_session(session: dict[str, object] | None) -> bool:
    """会话必须存在且带有非空 studentId 才视为已登录。"""
    if not isinstance(session, dict):
        return False
    student_id = session.get("studentId")
    if student_id is None:
        return False
    return str(student_id).strip() != ""


def _error_message(exc: BaseException, fallback: str) -> str:
    """从异常中提取非空错误信息，保证响应体 error 字段始终非空。"""
    message = str(exc).strip()
    return message or fallback


def _parse_query_string(path: str) -> dict[str, str]:
    """从 path 中解析查询串（若调用方把查询串拼在 path 上）。"""
    if not path or "?" not in path:
        return {}
    raw = path.split("?", 1)[1]
    if not raw:
        return {}
    parsed: dict[str, str] = {}
    for pair in raw.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        key = key.strip()
        if not key:
            continue
        parsed[key] = value
    return parsed


def handle_request(
    method: str,
    path: str,
    query: dict[str, str] | None = None,
    session: dict[str, object] | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, list[dict[str, object]] | dict[str, object]]:
    """处理 GET /api/classrooms 请求，返回 (status, body)。"""
    verb = (method or "").strip().upper()
    raw_target = (path or "").strip()
    target = raw_target.split("?", 1)[0] if "?" in raw_target else raw_target
    if len(target) > 1 and target.endswith("/"):
        target = target.rstrip("/")

    if verb != ROUTE_METHOD or target != ROUTE_PATH:
        return 404, {"error": "接口不存在"}

    if not _has_session(session):
        return 401, {"error": _UNAUTHORIZED_ERROR}

    # 查询串（path 上携带）与显式 query 参数合并，显式 query 优先。
    params = _parse_query_string(raw_target)
    params.update(_normalize_query(query))

    try:
        classrooms = query_classrooms(params, data_dir=data_dir, now=now)
    except ClassroomsQueryError as exc:
        return 400, {"error": _error_message(exc, _INVALID_QUERY_ERROR)}
    except (OSError, json.JSONDecodeError) as exc:
        _LOGGER.warning("classrooms data unavailable: %s", exc)
        return 500, {"error": _error_message(exc, _DATA_ERROR)}
    except Exception as exc:  # noqa: BLE001 - 兜底为 500，避免泄漏堆栈
        _LOGGER.exception("unexpected error while querying classrooms")
        return 500, {"error": _error_message(exc, _DATA_ERROR)}

    return 200, classrooms
