"""按批次盘点、录入与审批的 HTTP 接口层。

本模块只负责 HTTP 路由分发、请求体解析与错误响应封装，
所有业务逻辑均委托给 src.m6.service 中声明的公开函数。
"""
from __future__ import annotations




from typing import Any, Optional

from src.m6.service import (
    ServiceError,
    approve_count_task,
    create_count_task,
    get_count_task,
    list_count_tasks,
    record_count,
    reject_count_task,
    resolve_actor,
    submit_count_task,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

COUNT_TASKS_PREFIX = "/api/count-tasks"


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _error_response(code: str, message: str) -> dict[str, Any]:
    return {"code": code, "message": message}


def _not_found(message: str = "资源不存在") -> tuple[int, dict[str, Any]]:
    return 404, _error_response("NOT_FOUND", message)


def _parse_path(path: str) -> tuple[list[str], dict[str, str]]:
    """将路径拆分为段列表与查询参数。"""
    raw = str(path or "")
    query: dict[str, str] = {}
    if "?" in raw:
        raw, query_string = raw.split("?", 1)
        for pair in query_string.split("&"):
            if not pair:
                continue
            if "=" in pair:
                key, value = pair.split("=", 1)
            else:
                key, value = pair, ""
            query[key] = value
    segments = [seg for seg in raw.split("/") if seg]
    return segments, query


def _as_int(value: Any, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _require_body_object(body: Any) -> dict[str, Any]:
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise ServiceError("请求体必须为 JSON 对象", code="VALIDATION_ERROR", status=400)
    return body


def _resolve_actor_safe(headers: dict | None, data_dir: str | None) -> dict:
    try:
        return resolve_actor(headers or {}, data_dir=data_dir)
    except ServiceError:
        raise
    except Exception as exc:  # pragma: no cover - 防御性
        raise ServiceError(str(exc), code="UNAUTHORIZED", status=401)


# ---------------------------------------------------------------------------
# 路由处理
# ---------------------------------------------------------------------------


def _handle_create(
    actor: dict,
    body: Any,
    data_dir: str | None,
    now: str | None,
) -> tuple[int, dict[str, Any]]:
    payload = _require_body_object(body)
    result = create_count_task(actor, payload, data_dir=data_dir, now=now)
    return 201, result


def _handle_list(
    actor: dict,
    query: dict[str, str],
    data_dir: str | None,
    now: str | None,
) -> tuple[int, dict[str, Any]]:
    page = _as_int(query.get("page"), 1)
    page_size = _as_int(query.get("pageSize", query.get("page_size")), 20)
    status = _as_optional_str(query.get("status"))
    warehouse_id = _as_optional_str(query.get("warehouseId", query.get("warehouse_id")))
    result = list_count_tasks(
        actor,
        page=page,
        page_size=page_size,
        status=status,
        warehouse_id=warehouse_id,
        data_dir=data_dir,
        now=now,
    )
    return 200, result


def _handle_get(
    actor: dict,
    task_id: str,
    data_dir: str | None,
    now: str | None,
) -> tuple[int, dict[str, Any]]:
    result = get_count_task(actor, task_id, data_dir=data_dir, now=now)
    return 200, result


def _handle_count(
    actor: dict,
    task_id: str,
    body: Any,
    data_dir: str | None,
    now: str | None,
) -> tuple[int, dict[str, Any]]:
    payload = _require_body_object(body)
    result = record_count(actor, task_id, payload, data_dir=data_dir, now=now)
    return 200, result


def _handle_submit(
    actor: dict,
    task_id: str,
    data_dir: str | None,
    now: str | None,
) -> tuple[int, dict[str, Any]]:
    result = submit_count_task(actor, task_id, data_dir=data_dir, now=now)
    return 200, result


def _handle_approve(
    actor: dict,
    task_id: str,
    data_dir: str | None,
    now: str | None,
) -> tuple[int, dict[str, Any]]:
    result = approve_count_task(actor, task_id, data_dir=data_dir, now=now)
    return 200, result


def _handle_reject(
    actor: dict,
    task_id: str,
    body: Any,
    data_dir: str | None,
    now: str | None,
) -> tuple[int, dict[str, Any]]:
    payload = _require_body_object(body)
    reason = payload.get("reason")
    if reason is None:
        reason = ""
    if not isinstance(reason, str):
        reason = str(reason)
    result = reject_count_task(actor, task_id, reason, data_dir=data_dir, now=now)
    return 200, result


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def handle_request(
    method: str,
    path: str,
    headers: dict | None = None,
    body: dict | None = None,
    actor: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """盘点模块唯一 HTTP 分发入口。"""
    verb = str(method or "").strip().upper()
    segments, query = _parse_path(path)

    # 路径必须属于 /api/count-tasks
    if len(segments) < 2 or segments[0] != "api" or segments[1] != "count-tasks":
        return _not_found("接口不存在")

    try:
        if actor is None:
            actor = _resolve_actor_safe(headers, data_dir)

        # /api/count-tasks
        if len(segments) == 2:
            if verb == "POST":
                return _handle_create(actor, body, data_dir, now)
            if verb == "GET":
                return _handle_list(actor, query, data_dir, now)
            return _not_found("接口不存在")

        # /api/count-tasks/{id}
        if len(segments) == 3:
            task_id = segments[2]
            if verb == "GET":
                return _handle_get(actor, task_id, data_dir, now)
            return _not_found("接口不存在")

        # /api/count-tasks/{id}/{action}
        if len(segments) == 4:
            task_id = segments[2]
            action = segments[3]
            if verb != "POST":
                return _not_found("接口不存在")
            if action == "count":
                return _handle_count(actor, task_id, body, data_dir, now)
            if action == "submit":
                return _handle_submit(actor, task_id, data_dir, now)
            if action == "approve":
                return _handle_approve(actor, task_id, data_dir, now)
            if action == "reject":
                return _handle_reject(actor, task_id, body, data_dir, now)
            return _not_found("接口不存在")

        return _not_found("接口不存在")

    except ServiceError as exc:
        return exc.status, _error_response(exc.code, exc.message)
    except Exception as exc:  # pragma: no cover - 防御性
        return 500, _error_response("INTERNAL_ERROR", str(exc))
