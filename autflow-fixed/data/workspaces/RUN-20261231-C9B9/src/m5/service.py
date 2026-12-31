"""M5 业务逻辑：医生就诊完成与预约查询。

数据存储：本地 JSON（data_dir 下 appointments.json / schedules.json / audit_logs.json），
写入采用单进程互斥锁 + 临时文件 + 原子 rename。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from typing import Any

try:
    from .models import (
        APPOINTMENT_STATUS_BOOKED,
        APPOINTMENT_STATUS_CANCELLED,
        APPOINTMENT_STATUS_COMPLETED,
        ROLE_ADMIN,
        ROLE_DOCTOR,
        ROLE_PATIENT,
        ApiError,
        Appointment,
        AppointmentListResponse,
        CompleteAppointmentRequest,
        bad_request,
        conflict,
        forbidden,
        not_found,
        now_iso,
        unauthorized,
        validate_date,
    )
except ImportError:  # 以独立文件方式加载时回退到绝对导入
    from src.m5.models import (  # type: ignore[no-redef]
        APPOINTMENT_STATUS_BOOKED,
        APPOINTMENT_STATUS_CANCELLED,
        APPOINTMENT_STATUS_COMPLETED,
        ROLE_ADMIN,
        ROLE_DOCTOR,
        ROLE_PATIENT,
        ApiError,
        Appointment,
        AppointmentListResponse,
        CompleteAppointmentRequest,
        bad_request,
        conflict,
        forbidden,
        not_found,
        now_iso,
        unauthorized,
        validate_date,
    )

_LOCK = threading.RLock()

APPOINTMENTS_FILE = "appointments.json"
SCHEDULES_FILE = "schedules.json"
AUDIT_FILE = "audit_logs.json"


def _data_dir(data_dir: str | None = None) -> str:
    return data_dir or os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data")


def _path(data_dir: str | None, name: str) -> str:
    directory = _data_dir(data_dir)
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, name)


def _read_json(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            content = fh.read().strip()
        if not content:
            return default
        return json.loads(content)
    except (OSError, ValueError):
        return default


def _write_json(path: str, payload: Any) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _restore_json(path: str, snapshot: Any) -> None:
    """回滚到调用前快照：snapshot 为 None 表示文件原本不存在。"""
    try:
        if snapshot is None:
            if os.path.exists(path):
                os.remove(path)
        else:
            _write_json(path, snapshot)
    except OSError:
        pass


def _load_appointments(data_dir: str | None) -> list[dict]:
    data = _read_json(_path(data_dir, APPOINTMENTS_FILE), [])
    if isinstance(data, dict):
        data = data.get("items", [])
    return [d for d in data if isinstance(d, dict)]


def _save_appointments(data_dir: str | None, items: list[dict]) -> None:
    _write_json(_path(data_dir, APPOINTMENTS_FILE), items)


def _load_schedules(data_dir: str | None) -> list[dict]:
    data = _read_json(_path(data_dir, SCHEDULES_FILE), [])
    if isinstance(data, dict):
        data = data.get("items", [])
    return [d for d in data if isinstance(d, dict)]


def _append_audit(data_dir: str | None, actor: dict, action: str, target: str, detail: dict,
                  now: str | None = None) -> None:
    """追加审计记录：读-改-写全程在 _LOCK 内完成，ID 使用 uuid 避免并发重复。"""
    with _LOCK:
        path = _path(data_dir, AUDIT_FILE)
        logs = _read_json(path, [])
        if isinstance(logs, dict):
            logs = logs.get("items", [])
        if not isinstance(logs, list):
            logs = []
        logs.append({
            "id": f"log-{uuid.uuid4().hex}",
            "action": action,
            "actorId": actor.get("id") or actor.get("userId") or "",
            "actorRole": actor.get("role") or "",
            "targetId": target,
            "detail": detail,
            "createdAt": now_iso(now),
        })
        _write_json(path, logs)


def _require_actor(actor: dict | None) -> dict:
    if not isinstance(actor, dict) or not actor.get("role"):
        raise unauthorized()
    return actor


def _actor_id(actor: dict) -> str:
    return str(actor.get("id") or actor.get("userId") or actor.get("username") or "")


def _schedule_index(data_dir: str | None) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for item in _load_schedules(data_dir):
        sid = item.get("id")
        if sid:
            index[str(sid)] = item
    return index


def _enrich(appointment: dict, schedules: dict[str, dict]) -> dict:
    """补齐 doctorId / date / startTime / endTime 等排班派生字段。"""
    record = dict(appointment)
    schedule = schedules.get(str(record.get("scheduleId", "")))
    if schedule:
        record.setdefault("doctorId", schedule.get("doctorId", ""))
        if not record.get("doctorId"):
            record["doctorId"] = schedule.get("doctorId", "")
        if not record.get("departmentId"):
            record["departmentId"] = schedule.get("departmentId", "")
        if not record.get("date"):
            record["date"] = schedule.get("date", "")
        if not record.get("startTime"):
            record["startTime"] = schedule.get("startTime", "")
        if not record.get("endTime"):
            record["endTime"] = schedule.get("endTime", "")
    record.setdefault("doctorId", "")
    record.setdefault("departmentId", "")
    record.setdefault("date", "")
    record.setdefault("startTime", "")
    record.setdefault("endTime", "")
    record.setdefault("note", "")
    return record


def _find_appointment(items: list[dict], appointment_id: str) -> dict:
    for item in items:
        if str(item.get("id")) == str(appointment_id):
            return item
    raise not_found("预约不存在")


def _validate_appointment_id(appointment_id: Any) -> str:
    if not isinstance(appointment_id, str) or not appointment_id.strip():
        raise bad_request("预约 ID 非法")
    return appointment_id.strip()


def _validate_date_filter(date: Any) -> str | None:
    """date 为可选查询参数：None/空串表示不过滤，其余必须是 YYYY-MM-DD。"""
    if date is None:
        return None
    if isinstance(date, str) and date == "":
        return None
    return validate_date(date)


def complete_appointment(appointment_id: str, note: str, actor: dict,
                         data_dir: str | None = None, now: str | None = None) -> dict:
    """医生完成自己排班上的预约，必须填写备注。

    原子性由本模块 _LOCK 保证：预约写入与审计写入在同一临界区内完成，
    任一步失败时回滚 appointments.json 与 audit_logs.json 到调用前快照。
    """
    actor = _require_actor(actor)
    if actor.get("role") != ROLE_DOCTOR:
        raise forbidden("仅医生可完成就诊")
    appointment_id = _validate_appointment_id(appointment_id)
    request = CompleteAppointmentRequest.from_dict({"note": note})

    with _LOCK:
        appt_path = _path(data_dir, APPOINTMENTS_FILE)
        audit_path = _path(data_dir, AUDIT_FILE)
        appt_snapshot = _read_json(appt_path, None)
        audit_snapshot = _read_json(audit_path, None)
        try:
            items = _load_appointments(data_dir)
            record = _find_appointment(items, appointment_id)
            schedules = _schedule_index(data_dir)
            enriched = _enrich(record, schedules)

            doctor_id = str(enriched.get("doctorId") or "")
            if doctor_id != _actor_id(actor):
                raise forbidden("不能完成非本人排班的预约")

            status = record.get("status")
            if status == APPOINTMENT_STATUS_CANCELLED:
                raise conflict("预约已取消，不能完成就诊")
            if status == APPOINTMENT_STATUS_COMPLETED:
                raise conflict("预约已完成，不能重复完成")
            if status != APPOINTMENT_STATUS_BOOKED:
                raise conflict("预约状态不允许完成就诊")

            timestamp = now_iso(now)
            record["status"] = APPOINTMENT_STATUS_COMPLETED
            record["note"] = request.note
            record["completedAt"] = timestamp
            record["updatedAt"] = timestamp
            record.setdefault("doctorId", doctor_id)
            _save_appointments(data_dir, items)
            _append_audit(data_dir, actor, "appointment.complete", str(appointment_id),
                          {"note": request.note}, now=now)
            return _enrich(record, schedules)
        except Exception:
            _restore_json(appt_path, appt_snapshot)
            _restore_json(audit_path, audit_snapshot)
            raise


def list_appointments(actor: dict, date: str | None = None,
                      data_dir: str | None = None, now: str | None = None) -> dict:
    """医生查看本人排班预约，管理员查看全部预约；病人越权返回 403。"""
    actor = _require_actor(actor)
    role = actor.get("role")
    if role == ROLE_PATIENT:
        raise forbidden("病人请使用 /api/appointments/mine 查看自己的预约")
    if role not in (ROLE_DOCTOR, ROLE_ADMIN):
        raise forbidden("无权限查看预约列表")

    date_filter = _validate_date_filter(date)

    with _LOCK:
        items = _load_appointments(data_dir)
        schedules = _schedule_index(data_dir)
        records = [_enrich(item, schedules) for item in items]

    if role == ROLE_DOCTOR:
        doctor_id = _actor_id(actor)
        records = [r for r in records if str(r.get("doctorId") or "") == doctor_id]
    if date_filter:
        records = [r for r in records if str(r.get("date") or "") == date_filter]

    records.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("startTime") or ""),
                                str(r.get("id") or "")))
    return AppointmentListResponse.build(records).to_dict()


def list_my_appointments(actor: dict, date: str | None = None,
                         data_dir: str | None = None, now: str | None = None) -> dict:
    """病人查看自己的预约。"""
    actor = _require_actor(actor)
    if actor.get("role") != ROLE_PATIENT:
        raise forbidden("仅病人可查看我的预约")

    date_filter = _validate_date_filter(date)

    patient_id = _actor_id(actor)
    with _LOCK:
        items = _load_appointments(data_dir)
        schedules = _schedule_index(data_dir)
        records = [_enrich(item, schedules) for item in items]

    records = [r for r in records if str(r.get("patientId") or "") == patient_id]
    if date_filter:
        records = [r for r in records if str(r.get("date") or "") == date_filter]

    records.sort(key=lambda r: (str(r.get("date") or ""), str(r.get("startTime") or ""),
                                str(r.get("id") or "")))
    return AppointmentListResponse.build(records).to_dict()


def handle_complete_request(appointment_id: str, body: Any, actor: dict | None,
                            data_dir: str | None = None, now: str | None = None) -> tuple[int, dict]:
    """HTTP 适配：POST /api/appointments/{id}/complete。"""
    try:
        if not isinstance(body, dict):
            raise bad_request("请求体必须为 JSON 对象")
        result = complete_appointment(appointment_id, body.get("note"), actor or {},
                                      data_dir=data_dir, now=now)
        return 200, result
    except ApiError as exc:
        return exc.status, exc.to_dict()


def handle_list_appointments_request(actor: dict | None, date: str | None = None,
                                     data_dir: str | None = None,
                                     now: str | None = None) -> tuple[int, dict]:
    """HTTP 适配：GET /api/appointments。"""
    try:
        return 200, list_appointments(actor or {}, date=date, data_dir=data_dir, now=now)
    except ApiError as exc:
        return exc.status, exc.to_dict()


def handle_list_my_appointments_request(actor: dict | None, date: str | None = None,
                                        data_dir: str | None = None,
                                        now: str | None = None) -> tuple[int, dict]:
    """HTTP 适配：GET /api/appointments/mine。"""
    try:
        return 200, list_my_appointments(actor or {}, date=date, data_dir=data_dir, now=now)
    except ApiError as exc:
        return exc.status, exc.to_dict()
