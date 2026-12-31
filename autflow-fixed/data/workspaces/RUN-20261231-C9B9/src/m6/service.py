"""M6 统计与审计：业务逻辑与接口路由。

仅依赖 Python 标准库。对外公开入口（供 HTTP 层与独立测试调用）：

- ``get_stats(actor, data_dir=None, now=None, store=None)`` -> 统计汇总 dict
- ``list_audit_logs(actor, data_dir=None, now=None, store=None, ...)`` -> 审计记录列表
- ``record_audit_log(action, actor=None, target_type=None, target_id=None, detail=None, data_dir=None, now=None, store=None)``
- ``handle_stats_request(actor, data_dir=None, now=None, query=None, store=None)`` -> (status, payload)
- ``handle_audit_logs_request(actor, data_dir=None, now=None, query=None, store=None)`` -> (status, payload)
- ``route_request(method, path, actor=None, query=None, body=None, data_dir=None, now=None, store=None)``

数据以本地 JSON 文件存放（appointments.json / schedules.json / waitlist.json /
audit-logs.json），写入采用「临时文件 + 原子 rename」，并由进程内互斥锁保护。
所有时间比较均通过 ``models.now()``（APP_NOW 口径）完成。
"""

from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, List, Optional, Tuple

from .models import (
    ACTION_APPOINTMENT_CANCEL,
    ACTION_APPOINTMENT_COMPLETE,
    ACTION_APPOINTMENT_CREATE,
    ACTION_SCHEDULE_CREATE,
    ACTION_WAITLIST_JOIN,
    ACTION_WAITLIST_PROMOTE,
    AuditLog,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    StatsSummary,
    UnauthorizedError,
    ValidationError,
    build_audit_log,
    compute_stats,
    filter_audit_logs,
    format_iso_datetime,
    new_id,
    now as business_now,
    validate_limit,
    validate_optional_str,
)

ADMIN_ROLE = "admin"
DOCTOR_ROLE = "doctor"
PATIENT_ROLE = "patient"

_LOCK = threading.RLock()

_FILE_APPOINTMENTS = "appointments.json"
_FILE_SCHEDULES = "schedules.json"
_FILE_WAITLIST = "waitlist.json"
_FILE_AUDIT = "audit_logs.json"


# --------------------------------------------------------------------------
# 本地 JSON 存储
# --------------------------------------------------------------------------
def _default_data_dir() -> str:
    return os.environ.get("APP_DATA_DIR") or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "data",
    )


def _resolve_data_dir(data_dir: Any) -> str:
    if data_dir is None:
        return _default_data_dir()
    return str(data_dir)


def _read_json_list(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    if isinstance(data, dict):
        for key in ("items", "records", "logs", "data"):
            value = data.get(key)
            if isinstance(value, list):
                data = value
                break
        else:
            return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


def _write_json_list(path: str, items: List[Dict[str, Any]]) -> None:
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(items, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def _load_collection(data_dir: Any, filename: str, store: Any = None, key: str = "") -> List[Dict[str, Any]]:
    """读取集合：优先使用注入的 store，其次读取 data_dir 下的 JSON 文件。"""
    if store is not None:
        if isinstance(store, dict):
            value = store.get(key) if key else None
            if isinstance(value, list):
                return list(value)
        else:
            value = getattr(store, key, None) if key else None
            if isinstance(value, list):
                return list(value)
    return _read_json_list(os.path.join(_resolve_data_dir(data_dir), filename))


def _append_record(data_dir: Any, filename: str, record: Dict[str, Any], store: Any = None, key: str = "") -> None:
    """追加一条记录（互斥锁 + 原子写）。"""
    with _LOCK:
        if store is not None:
            if isinstance(store, dict):
                bucket = store.setdefault(key, [])
                if isinstance(bucket, list):
                    bucket.append(record)
                    return
            else:
                bucket = getattr(store, key, None)
                if isinstance(bucket, list):
                    bucket.append(record)
                    return
        path = os.path.join(_resolve_data_dir(data_dir), filename)
        items = _read_json_list(path)
        items.append(record)
        _write_json_list(path, items)


# --------------------------------------------------------------------------
# 权限
# --------------------------------------------------------------------------
def _require_actor(actor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not actor or not isinstance(actor, dict):
        raise UnauthorizedError("未登录")
    if not (actor.get("id") or actor.get("userId") or actor.get("username")):
        raise UnauthorizedError("未登录")
    return actor


def _require_admin(actor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    current = _require_actor(actor)
    if str(current.get("role") or "").strip().lower() != ADMIN_ROLE:
        raise ForbiddenError("仅管理员可访问")
    return current


# --------------------------------------------------------------------------
# 审计
# --------------------------------------------------------------------------
def record_audit_log(
    action: str,
    actor: Optional[Dict[str, Any]] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
    data_dir: Any = None,
    now: Any = None,
    store: Any = None,
) -> Dict[str, Any]:
    """写入一条审计记录并返回其 dict 形式（不校验角色，供业务模块留痕调用）。"""
    log = build_audit_log(
        action=action,
        actor=actor,
        target_type=target_type,
        target_id=target_id,
        detail=detail,
        now=now,
    )
    # 落盘前统一为 dict，保证 JSON 可序列化且字段稳定
    payload = log.to_dict()
    _append_record(data_dir, _FILE_AUDIT, payload, store=store, key="auditLogs")
    return payload


def list_audit_logs(
    actor: Optional[Dict[str, Any]],
    data_dir: Any = None,
    now: Any = None,
    store: Any = None,
    action: Optional[str] = None,
    actorId: Optional[str] = None,
    targetId: Optional[str] = None,
    limit: Any = None,
) -> List[Dict[str, Any]]:
    """管理员查询审计记录（按时间倒序）。"""
    _require_admin(actor)
    action = validate_optional_str(action, "action")
    actor_id = validate_optional_str(actorId, "actorId")
    target_id = validate_optional_str(targetId, "targetId")
    parsed_limit = validate_limit(limit) if limit is not None else None
    logs = _load_collection(data_dir, _FILE_AUDIT, store=store, key="auditLogs")
    return filter_audit_logs(
        logs,
        action=action,
        actorId=actor_id,
        targetId=target_id,
        limit=parsed_limit,
    )


# --------------------------------------------------------------------------
# 统计
# --------------------------------------------------------------------------
def get_stats(
    actor: Optional[Dict[str, Any]],
    data_dir: Any = None,
    now: Any = None,
    store: Any = None,
) -> Dict[str, int]:
    """管理员获取统计汇总。"""
    _require_admin(actor)
    appointments = _load_collection(data_dir, _FILE_APPOINTMENTS, store=store, key="appointments")
    schedules = _load_collection(data_dir, _FILE_SCHEDULES, store=store, key="schedules")
    waitlist = _load_collection(data_dir, _FILE_WAITLIST, store=store, key="waitlist")
    summary: StatsSummary = compute_stats(appointments, waitlist, schedules)
    return summary.to_dict()


# --------------------------------------------------------------------------
# 请求处理（供 HTTP 层调用）
# --------------------------------------------------------------------------
def _query_value(query: Optional[Dict[str, Any]], key: str) -> Optional[str]:
    if not query:
        return None
    value = query.get(key)
    if isinstance(value, list):
        value = value[0] if value else None
    return value


def handle_stats_request(
    actor: Optional[Dict[str, Any]] = None,
    data_dir: Any = None,
    now: Any = None,
    query: Optional[Dict[str, Any]] = None,
    store: Any = None,
) -> Tuple[int, Dict[str, Any]]:
    """GET /api/stats"""
    try:
        data = get_stats(actor, data_dir=data_dir, now=now, store=store)
    except UnauthorizedError as exc:
        return 401, {"error": "unauthorized", "message": str(exc)}
    except ForbiddenError as exc:
        return 403, {"error": "forbidden", "message": str(exc)}
    except ValidationError as exc:
        return 400, {"error": "bad_request", "message": str(exc)}
    return 200, data


def handle_audit_logs_request(
    actor: Optional[Dict[str, Any]] = None,
    data_dir: Any = None,
    now: Any = None,
    query: Optional[Dict[str, Any]] = None,
    store: Any = None,
) -> Tuple[int, Dict[str, Any]]:
    """GET /api/audit-logs"""
    try:
        logs = list_audit_logs(
            actor,
            data_dir=data_dir,
            now=now,
            store=store,
            action=_query_value(query, "action"),
            actorId=_query_value(query, "actorId"),
            targetId=_query_value(query, "targetId"),
            limit=_query_value(query, "limit"),
        )
    except UnauthorizedError as exc:
        return 401, {"error": "unauthorized", "message": str(exc)}
    except ForbiddenError as exc:
        return 403, {"error": "forbidden", "message": str(exc)}
    except ValidationError as exc:
        return 400, {"error": "bad_request", "message": str(exc)}
    return 200, {"logs": logs, "items": logs, "total": len(logs)}


# --------------------------------------------------------------------------
# 关键操作留痕辅助（供其他模块在业务成功后调用）
# --------------------------------------------------------------------------
def _audit(store: Any, data_dir: Any, now: Any, action: str, actor: Any, target_type: str,
           target_id: str, detail: Dict[str, Any]) -> Dict[str, Any]:
    return record_audit_log(
        action=action,
        actor=actor,
        target_type=target_type,
        target_id=target_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
        store=store,
    )


def audit_schedule_create(store: Any, actor: Optional[Dict[str, Any]], schedule: Dict[str, Any],
                          data_dir: Any = None, now: Any = None) -> Dict[str, Any]:
    return _audit(store, data_dir, now, ACTION_SCHEDULE_CREATE, actor, "schedule",
                  str(schedule.get("id") or ""), {
                      "doctorId": schedule.get("doctorId"),
                      "date": schedule.get("date"),
                      "startTime": schedule.get("startTime"),
                      "endTime": schedule.get("endTime"),
                      "capacity": schedule.get("capacity"),
                  })


def audit_appointment_create(store: Any, actor: Optional[Dict[str, Any]], appointment: Dict[str, Any],
                             data_dir: Any = None, now: Any = None) -> Dict[str, Any]:
    return _audit(store, data_dir, now, ACTION_APPOINTMENT_CREATE, actor, "appointment",
                  str(appointment.get("id") or ""), {
                      "scheduleId": appointment.get("scheduleId"),
                      "patientId": appointment.get("patientId"),
                      "status": appointment.get("status"),
                  })


def audit_appointment_cancel(store: Any, actor: Optional[Dict[str, Any]], appointment: Dict[str, Any],
                             data_dir: Any = None, now: Any = None) -> Dict[str, Any]:
    return _audit(store, data_dir, now, ACTION_APPOINTMENT_CANCEL, actor, "appointment",
                  str(appointment.get("id") or ""), {
                      "scheduleId": appointment.get("scheduleId"),
                      "patientId": appointment.get("patientId"),
                      "status": appointment.get("status"),
                  })


def audit_appointment_complete(store: Any, actor: Optional[Dict[str, Any]], appointment: Dict[str, Any],
                               data_dir: Any = None, now: Any = None) -> Dict[str, Any]:
    return _audit(store, data_dir, now, ACTION_APPOINTMENT_COMPLETE, actor, "appointment",
                  str(appointment.get("id") or ""), {
                      "scheduleId": appointment.get("scheduleId"),
                      "patientId": appointment.get("patientId"),
                      "note": appointment.get("note"),
                      "status": appointment.get("status"),
                  })


def audit_waitlist_join(store: Any, actor: Optional[Dict[str, Any]], entry: Dict[str, Any],
                        data_dir: Any = None, now: Any = None) -> Dict[str, Any]:
    return _audit(store, data_dir, now, ACTION_WAITLIST_JOIN, actor, "waitlist",
                  str(entry.get("id") or ""), {
                      "scheduleId": entry.get("scheduleId"),
                      "patientId": entry.get("patientId"),
                      "position": entry.get("position"),
                      "status": entry.get("status"),
                  })


def audit_waitlist_promote(store: Any, actor: Optional[Dict[str, Any]], entry: Dict[str, Any],
                           data_dir: Any = None, now: Any = None) -> Dict[str, Any]:
    return _audit(store, data_dir, now, ACTION_WAITLIST_PROMOTE, actor, "waitlist",
                  str(entry.get("id") or ""), {
                      "scheduleId": entry.get("scheduleId"),
                      "patientId": entry.get("patientId"),
                      "position": entry.get("position"),
                      "status": entry.get("status"),
                  })


# --------------------------------------------------------------------------
# 路由
# --------------------------------------------------------------------------
def route_request(
    method: str,
    path: str,
    actor: Optional[Dict[str, Any]] = None,
    query: Optional[Dict[str, Any]] = None,
    body: Optional[Dict[str, Any]] = None,
    data_dir: Any = None,
    now: Any = None,
    store: Any = None,
) -> Tuple[int, Dict[str, Any]]:
    """M6 路由分发：/api/stats 与 /api/audit-logs。"""
    verb = str(method or "").upper()
    clean = str(path or "").split("?", 1)[0].rstrip("/") or "/"

    if clean == "/api/stats":
        if verb != "GET":
            return 405, {"error": "method_not_allowed", "message": "仅支持 GET"}
        return handle_stats_request(actor=actor, data_dir=data_dir, now=now, query=query, store=store)

    if clean == "/api/audit-logs":
        if verb != "GET":
            return 405, {"error": "method_not_allowed", "message": "仅支持 GET"}
        return handle_audit_logs_request(actor=actor, data_dir=data_dir, now=now, query=query, store=store)

    return 404, {"error": "not_found", "message": f"未知路由: {clean}"}


__all__ = [
    "ACTION_APPOINTMENT_CANCEL",
    "ACTION_APPOINTMENT_COMPLETE",
    "ACTION_APPOINTMENT_CREATE",
    "ACTION_SCHEDULE_CREATE",
    "ACTION_WAITLIST_JOIN",
    "ACTION_WAITLIST_PROMOTE",
    "AuditLog",
    "ConflictError",
    "ForbiddenError",
    "NotFoundError",
    "StatsSummary",
    "UnauthorizedError",
    "ValidationError",
    "audit_appointment_cancel",
    "audit_appointment_complete",
    "audit_appointment_create",
    "audit_schedule_create",
    "audit_waitlist_join",
    "audit_waitlist_promote",
    "build_audit_log",
    "business_now",
    "compute_stats",
    "filter_audit_logs",
    "format_iso_datetime",
    "get_stats",
    "handle_audit_logs_request",
    "handle_stats_request",
    "list_audit_logs",
    "new_id",
    "record_audit_log",
    "route_request",
]
