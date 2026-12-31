"""排班管理接口层：POST /api/schedules、POST /api/appointments、POST /api/waitlist。"""
from __future__ import annotations

import json
import os
from typing import Any

from src.m2 import service as m2_service
from src.m3 import service as m3_service
from src.m4 import service as m4_service


def _json_body(body: Any) -> dict:
    if body is None:
        return {}
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            loaded = json.loads(body.decode("utf-8"))
        except Exception:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    if isinstance(body, str):
        try:
            loaded = json.loads(body)
        except Exception:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def _err(status: int, code: str, message: str) -> tuple[int, dict]:
    return status, {"error": code, "message": message}


def _role(session: dict | None) -> str | None:
    if not isinstance(session, dict):
        return None
    role = session.get("role")
    return role if isinstance(role, str) else None


def _user_id(session: dict | None) -> str | None:
    if not isinstance(session, dict):
        return None
    for key in ("userId", "user_id", "id", "username"):
        value = session.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _call(fn, *args, **kwargs) -> tuple[int, dict]:
    """调用业务层函数并把异常映射为统一错误响应。"""
    try:
        result = fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return _map_exception(exc)
    return _normalize_result(result)


def _map_exception(exc: Exception) -> tuple[int, dict]:
    name = type(exc).__name__
    message = str(exc) or name
    lowered = message.lower()
    if "notfound" in name.lower() or "not found" in lowered or "不存在" in message:
        return _err(404, "not_found", message)
    if "conflict" in name.lower() or "conflict" in lowered or "冲突" in message:
        return _err(409, "conflict", message)
    if "forbidden" in name.lower() or "permission" in name.lower() or "越权" in message:
        return _err(403, "forbidden", message)
    if "unauthorized" in name.lower() or "未登录" in message:
        return _err(401, "unauthorized", message)
    if "validation" in name.lower() or "invalid" in name.lower() or "valueerror" in name.lower():
        return _err(400, "invalid_parameter", message)
    return _err(400, "invalid_parameter", message)


def _normalize_result(result: Any) -> tuple[int, dict]:
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], int):
        status, payload = result
        if isinstance(payload, dict):
            return status, payload
        return status, {"data": payload}
    if isinstance(result, dict):
        if "status" in result and isinstance(result.get("status"), int) and "body" in result:
            payload = result["body"]
            return result["status"], payload if isinstance(payload, dict) else {"data": payload}
        return 200, result
    if isinstance(result, list):
        return 200, {"items": result}
    if result is None:
        return 200, {}
    return 200, {"data": result}


def _data_dir(data_dir: str | None) -> str:
    if data_dir:
        return data_dir
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    return os.path.join(os.getcwd(), "data")


def _create_schedule(body: dict, session: dict | None, data_dir: str, now: str | None) -> tuple[int, dict]:
    role = _role(session)
    if role is None:
        return _err(401, "unauthorized", "未登录")
    if role != "admin":
        return _err(403, "forbidden", "仅管理员可创建排班")
    department_id = body.get("departmentId")
    if department_id is None:
        department_id = ""
    status, result = _call(
        m2_service.create_schedule,
        doctor_id=body.get("doctorId"),
        date=body.get("date"),
        start_time=body.get("startTime"),
        end_time=body.get("endTime"),
        capacity=body.get("capacity"),
        department_id=department_id,
        data_dir=data_dir,
        now=now,
    )
    if status >= 400:
        return status, result
    return 201, result


def _list_schedules(query: dict, session: dict | None, data_dir: str, now: str | None) -> tuple[int, dict]:
    if _role(session) is None:
        return _err(401, "unauthorized", "未登录")
    filters = {
        "doctor_id": query.get("doctorId"),
        "department_id": query.get("departmentId"),
        "date": query.get("date"),
    }
    filters = {k: v for k, v in filters.items() if v not in (None, "")}
    status, result = _call(
        m2_service.list_schedules,
        data_dir=data_dir,
        **filters,
    )
    if status >= 400:
        return status, result
    if isinstance(result, dict) and "items" in result:
        return 200, result
    if isinstance(result, dict) and "schedules" in result:
        return 200, {"items": result["schedules"]}
    if isinstance(result, list):
        return 200, {"items": result}
    return 200, result


def _get_schedule(schedule_id: str, session: dict | None, data_dir: str, now: str | None) -> tuple[int, dict]:
    if _role(session) is None:
        return _err(401, "unauthorized", "未登录")
    status, result = _call(
        m2_service.get_schedule,
        schedule_id,
        data_dir=data_dir,
    )
    if status >= 400:
        return status, result
    return 200, result


def _create_appointment(body: dict, session: dict | None, data_dir: str, now: str | None) -> tuple[int, dict]:
    role = _role(session)
    if role is None:
        return _err(401, "unauthorized", "未登录")
    if role != "patient":
        return _err(403, "forbidden", "仅病人可预约")
    patient_id = _user_id(session)
    status, result = _call(
        m3_service.create_appointment,
        patient_id=patient_id,
        schedule_id=body.get("scheduleId"),
        data_dir=data_dir,
        now=now,
    )
    if status >= 400:
        return status, result
    return 201, result


def _create_waitlist(body: dict, session: dict | None, data_dir: str, now: str | None) -> tuple[int, dict]:
    role = _role(session)
    if role is None:
        return _err(401, "unauthorized", "未登录")
    if role != "patient":
        return _err(403, "forbidden", "仅病人可加入候补")
    patient_id = _user_id(session)
    status, result = _call(
        m4_service.join_waitlist,
        schedule_id=body.get("scheduleId"),
        patient_id=patient_id,
        data_dir=data_dir,
        now=now,
    )
    if status >= 400:
        return status, result
    return 201, result


def handle_request(
    method: str,
    path: str,
    body: dict | None = None,
    query: dict | None = None,
    session: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """统一接口入口：按 method + path 分发到排班管理相关业务函数。"""
    verb = (method or "").upper()
    raw_path = path or ""
    clean_path = raw_path.split("?", 1)[0].rstrip("/") or "/"
    payload = _json_body(body)
    params = query if isinstance(query, dict) else {}
    store = _data_dir(data_dir)

    if clean_path == "/api/schedules":
        if verb == "POST":
            return _create_schedule(payload, session, store, now)
        if verb == "GET":
            return _list_schedules(params, session, store, now)
        return _err(405, "method_not_allowed", "方法不允许")

    if clean_path.startswith("/api/schedules/"):
        schedule_id = clean_path[len("/api/schedules/"):]
        if verb == "GET":
            return _get_schedule(schedule_id, session, store, now)
        return _err(405, "method_not_allowed", "方法不允许")

    if clean_path == "/api/appointments":
        if verb == "POST":
            return _create_appointment(payload, session, store, now)
        return _err(405, "method_not_allowed", "方法不允许")

    if clean_path == "/api/waitlist":
        if verb == "POST":
            return _create_waitlist(payload, session, store, now)
        return _err(405, "method_not_allowed", "方法不允许")

    return _err(404, "not_found", "接口不存在")
