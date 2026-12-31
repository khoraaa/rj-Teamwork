"""M3 预约与取消：业务逻辑与接口路由。

- 病人可预约未来且开放的排班，受容量、重复预约、时间冲突约束
- 病人本人与管理员可取消预约并释放号源
- 并发抢号通过单进程互斥锁 + 原子 JSON 写入保证不超卖
- 取消后衔接 M4 候补自动补位
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import uuid
from datetime import datetime
from typing import Any, Callable

from src.m3.models import (
    ApiError,
    Appointment,
    AuditLog,
    Schedule,
    STATUS_BOOKED,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    app_now,
    bad_request,
    business_date,
    conflict,
    forbidden,
    internal_error,
    iso,
    not_found,
    parse_date,
    unauthorized,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 存储：本地 JSON + 单进程互斥锁 + 写临时文件后原子 rename
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()

STORE_FILES = {
    "schedules": "schedules.json",
    "appointments": "appointments.json",
    "waitlist": "waitlist.json",
    "auditLogs": "audit_logs.json",
    "users": "users.json",
    "sessions": "sessions.json",
}

_DEFAULT_DATA_DIR = os.path.join(os.getcwd(), "data")


def data_dir_path(data_dir: str | None = None) -> str:
    path = data_dir or os.environ.get("DATA_DIR") or _DEFAULT_DATA_DIR
    os.makedirs(path, exist_ok=True)
    return path


def _file_path(key: str, data_dir: str | None = None) -> str:
    return os.path.join(data_dir_path(data_dir), STORE_FILES[key])


def read_collection(key: str, data_dir: str | None = None) -> list[dict]:
    path = _file_path(key, data_dir)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (ValueError, OSError):
        return []
    if isinstance(raw, dict):
        raw = raw.get("items", [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def write_collection(key: str, items: list[dict], data_dir: str | None = None) -> None:
    """原子写入：写临时文件后 os.replace。"""
    path = _file_path(key, data_dir)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(items, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def store_lock() -> threading.RLock:
    return _LOCK


def _snapshot(key: str, data_dir: str | None = None) -> list[dict] | None:
    """读取集合的原始快照，用于多文件提交失败时的反向补偿。"""
    path = _file_path(key, data_dir)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (ValueError, OSError):
        return None
    if isinstance(raw, dict):
        raw = raw.get("items", [])
    if not isinstance(raw, list):
        return None
    return [item for item in raw if isinstance(item, dict)]


def _restore(key: str, snapshot: list[dict] | None, data_dir: str | None = None) -> None:
    """把集合回滚到快照状态（快照为 None 表示文件原本不存在）。"""
    path = _file_path(key, data_dir)
    if snapshot is None:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
        return
    try:
        write_collection(key, snapshot, data_dir)
    except BaseException:
        pass


def commit_collections(
    updates: list[tuple[str, list[dict]]],
    data_dir: str | None = None,
) -> None:
    """多集合原子提交：任一文件写入失败则把已落盘文件反向补偿回原状。

    调用方必须持有 store_lock()，保证补偿期间没有其他写入者。
    """
    snapshots: list[tuple[str, list[dict] | None]] = []
    written: list[str] = []
    try:
        for key, items in updates:
            snapshots.append((key, _snapshot(key, data_dir)))
            write_collection(key, items, data_dir)
            written.append(key)
    except BaseException:
        for key, snapshot in reversed(snapshots):
            if key in written:
                _restore(key, snapshot, data_dir)
        raise


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------------------
# 数据访问辅助
# ---------------------------------------------------------------------------


def load_schedules(data_dir: str | None = None) -> list[Schedule]:
    return [Schedule.from_dict(raw) for raw in read_collection("schedules", data_dir)]


def save_schedules(items: list[Schedule], data_dir: str | None = None) -> None:
    write_collection("schedules", [s.to_dict() for s in items], data_dir)


def load_appointments(data_dir: str | None = None) -> list[Appointment]:
    return [Appointment.from_dict(raw) for raw in read_collection("appointments", data_dir)]


def save_appointments(items: list[Appointment], data_dir: str | None = None) -> None:
    write_collection("appointments", [a.to_dict() for a in items], data_dir)


def find_schedule(schedule_id: str, data_dir: str | None = None) -> Schedule | None:
    for schedule in load_schedules(data_dir):
        if schedule.id == schedule_id:
            return schedule
    return None


def find_appointment(appointment_id: str, data_dir: str | None = None) -> Appointment | None:
    for appointment in load_appointments(data_dir):
        if appointment.id == appointment_id:
            return appointment
    return None


def build_audit(
    action: str,
    actor_id: str,
    actor_role: str,
    target_id: str,
    detail: dict | None,
    now: str | None = None,
) -> dict:
    """构造审计记录（不落盘），供事务内与业务数据一起原子提交。"""
    entry = AuditLog(
        id=new_id("log"),
        action=action,
        actorId=actor_id,
        actorRole=actor_role,
        targetId=target_id,
        detail=detail or {},
        createdAt=iso(app_now(now)),
    )
    return entry.to_dict()


def append_audit(
    action: str,
    actor_id: str,
    actor_role: str,
    target_id: str,
    detail: dict | None,
    now: str | None = None,
    data_dir: str | None = None,
) -> None:
    logs = read_collection("auditLogs", data_dir)
    logs.append(build_audit(action, actor_id, actor_role, target_id, detail, now))
    write_collection("auditLogs", logs, data_dir)


# ---------------------------------------------------------------------------
# 冲突判定
# ---------------------------------------------------------------------------


def _active_appointments(appointments: list[Appointment]) -> list[Appointment]:
    return [a for a in appointments if a.status in (STATUS_BOOKED, STATUS_COMPLETED)]


def has_time_conflict(
    patient_id: str,
    schedule: Schedule,
    appointments: list[Appointment],
    exclude_appointment_id: str | None = None,
) -> bool:
    """同一病人时间冲突双向检查：不同医生时间重叠也算冲突。"""
    for appt in _active_appointments(appointments):
        if appt.patientId != patient_id:
            continue
        if exclude_appointment_id and appt.id == exclude_appointment_id:
            continue
        if appt.scheduleId == schedule.id:
            return True
        if not appt.date or not appt.startTime or not appt.endTime:
            continue
        if appt.start_at < schedule.end_at and schedule.start_at < appt.end_at:
            return True
    return False


def has_duplicate_booking(
    patient_id: str,
    schedule_id: str,
    appointments: list[Appointment],
) -> bool:
    for appt in _active_appointments(appointments):
        if appt.patientId == patient_id and appt.scheduleId == schedule_id:
            return True
    return False


# ---------------------------------------------------------------------------
# 预约创建
# ---------------------------------------------------------------------------


from src.transaction import atomic

@atomic
def create_appointment(
    patient_id: str,
    schedule_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """病人预约未来且开放的排班。返回预约字典。"""
    if not isinstance(patient_id, str) or not patient_id.strip():
        raise unauthorized("未登录")
    if not isinstance(schedule_id, str) or not schedule_id.strip():
        raise bad_request("scheduleId 非法")

    current = app_now(now)

    with _LOCK:
        schedules = load_schedules(data_dir)
        schedule = next((s for s in schedules if s.id == schedule_id), None)
        if schedule is None:
            raise not_found("排班不存在")

        if schedule.status != "open":
            raise conflict("排班未开放预约")

        # APP_NOW >= startTime 即视为开始时间已到 -> 409
        if current >= schedule.start_at:
            raise conflict("排班已开始，无法预约")

        appointments = load_appointments(data_dir)

        if has_duplicate_booking(patient_id, schedule_id, appointments):
            raise conflict("已预约该排班，不能重复预约")

        if has_time_conflict(patient_id, schedule, appointments):
            raise conflict("与已有预约时间冲突")

        if schedule.bookedCount >= schedule.capacity:
            raise conflict("号源已满")

        appointment = Appointment(
            id=new_id("appt"),
            scheduleId=schedule.id,
            patientId=patient_id,
            doctorId=schedule.doctorId,
            departmentId=schedule.departmentId,
            date=schedule.date,
            startTime=schedule.startTime,
            endTime=schedule.endTime,
            status=STATUS_BOOKED,
            createdAt=iso(current),
        )

        schedule.bookedCount += 1
        appointments.append(appointment)

        # 原子提交：预约、排班与审计一次事务落盘，失败时反向补偿已写文件
        audit_logs = read_collection("auditLogs", data_dir)
        audit_logs.append(
            build_audit(
                "appointment.create",
                patient_id,
                "patient",
                appointment.id,
                {"scheduleId": schedule.id, "doctorId": schedule.doctorId},
                now,
            )
        )
        try:
            commit_collections(
                [
                    ("schedules", [s.to_dict() for s in schedules]),
                    ("appointments", [a.to_dict() for a in appointments]),
                    ("auditLogs", audit_logs),
                ],
                data_dir,
            )
        except Exception as exc:
            schedule.bookedCount -= 1
            appointments.pop()
            logger.exception("appointment.create commit failed: %s", exc)
            raise internal_error("预约写入失败，请稍后重试")

        return appointment.to_dict()


# ---------------------------------------------------------------------------
# 取消预约
# ---------------------------------------------------------------------------


@atomic
def cancel_appointment(
    appointment_id: str,
    actor_id: str,
    actor_role: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """取消预约并释放号源；取消后衔接 M4 候补自动补位。"""
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise unauthorized("未登录")
    if not isinstance(appointment_id, str) or not appointment_id.strip():
        raise bad_request("appointmentId 非法")

    role = (actor_role or "").strip()
    if role not in ("patient", "admin"):
        raise forbidden("仅预约所属病人本人和管理员可取消预约")

    current = app_now(now)

    with _LOCK:
        appointments = load_appointments(data_dir)
        appointment = next((a for a in appointments if a.id == appointment_id), None)
        if appointment is None:
            raise not_found("预约不存在")

        if role == "patient" and appointment.patientId != actor_id:
            raise forbidden("只能取消自己的预约")

        if appointment.status == STATUS_CANCELLED:
            raise conflict("预约已取消")
        if appointment.status == STATUS_COMPLETED:
            raise conflict("预约已完成，无法取消")

        schedules = load_schedules(data_dir)
        schedule = next((s for s in schedules if s.id == appointment.scheduleId), None)

        if schedule is None:
            raise not_found("排班不存在")
        if role == "patient" and current >= schedule.start_at:
            raise conflict("已开诊，无法自行取消")
        # 记录原状态，失败时精确回滚（不硬编码为 booked）
        prev_status = appointment.status
        prev_cancelled_at = appointment.cancelledAt
        prev_cancelled_by = appointment.cancelledBy
        prev_booked = schedule.bookedCount if schedule is not None else 0

        appointment.status = STATUS_CANCELLED
        appointment.cancelledAt = iso(current)
        appointment.cancelledBy = actor_id

        if schedule is not None and schedule.bookedCount > 0:
            schedule.bookedCount -= 1

        audit_logs = read_collection("auditLogs", data_dir)
        audit_logs.append(
            build_audit(
                "appointment.cancel",
                actor_id,
                role,
                appointment.id,
                {"scheduleId": appointment.scheduleId, "patientId": appointment.patientId},
                now,
            )
        )

        updates: list[tuple[str, list[dict]]] = [
            ("appointments", [a.to_dict() for a in appointments])
        ]
        if schedule is not None:
            updates.append(("schedules", [s.to_dict() for s in schedules]))
        updates.append(("auditLogs", audit_logs))

        try:
            commit_collections(updates, data_dir)
        except Exception as exc:
            appointment.status = prev_status
            appointment.cancelledAt = prev_cancelled_at
            appointment.cancelledBy = prev_cancelled_by
            if schedule is not None:
                schedule.bookedCount = prev_booked
            logger.exception("appointment.cancel commit failed: %s", exc)
            raise internal_error("取消写入失败，请稍后重试")

        result = appointment.to_dict()

        # 候补补位在同一互斥锁/事务边界内完成，保证号源释放与补位状态一致。
        # 补位失败时外层 atomic 恢复预约、号源、候补与审计。
        promoted, promote_error = _promote_waitlist(appointment.scheduleId, data_dir, now)
        if promoted:
            result["promoted"] = promoted
        if promote_error:
            logger.error(
                "waitlist promote failed for schedule %s: %s",
                appointment.scheduleId,
                promote_error,
            )
            try:
                append_audit(
                    "waitlist.promote_failed",
                    actor_id,
                    role,
                    appointment.scheduleId,
                    {"scheduleId": appointment.scheduleId, "error": promote_error},
                    now=now,
                    data_dir=data_dir,
                )
            except Exception:
                logger.exception("failed to append promote_failed audit log")
            raise internal_error("候补补位失败，请稍后重试")
    return result


def _promote_waitlist(
    schedule_id: str,
    data_dir: str | None,
    now: str | None,
) -> tuple[list[dict], str]:
    """调用 M4 候补自动补位，返回 (补位结果列表, 失败原因)。

    失败原因非空时由调用方写入审计日志并回传可观测标记，不再静默吞掉异常。
    """
    try:
        from src.m4 import service as m4_service
    except Exception as exc:  # M4 模块不可用
        return [], f"waitlist module unavailable: {exc}"
    promote: Callable[..., Any] | None = getattr(m4_service, "promote_waitlist", None)
    if promote is None:
        promote = getattr(m4_service, "auto_promote", None)
    if promote is None:
        return [], "promote_waitlist not available"
    try:
        outcome = promote(schedule_id, data_dir=data_dir, now=now)
    except ApiError as exc:
        return [], f"{exc.code}: {exc.message}"
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"
    if isinstance(outcome, list):
        return [item for item in outcome if isinstance(item, dict)], ""
    if isinstance(outcome, dict):
        return [outcome], ""
    return [], ""


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def list_my_appointments(
    patient_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> list[dict]:
    if not isinstance(patient_id, str) or not patient_id.strip():
        raise unauthorized("未登录")
    appointments = load_appointments(data_dir)
    return [a.to_dict() for a in appointments if a.patientId == patient_id]


def list_appointments(
    actor_id: str,
    actor_role: str,
    date: str | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> list[dict]:
    role = (actor_role or "").strip()
    if role == "patient":
        raise forbidden("病人请使用 /api/appointments/mine")
    if role not in ("doctor", "admin"):
        raise forbidden("无权限查看预约")

    date_filter = parse_date(date) if date else None

    appointments = load_appointments(data_dir)
    schedules = {s.id: s for s in load_schedules(data_dir)}

    result: list[dict] = []
    for appt in appointments:
        schedule = schedules.get(appt.scheduleId)
        doctor_id = appt.doctorId or (schedule.doctorId if schedule else "")
        if role == "doctor" and doctor_id != actor_id:
            continue
        if date_filter and appt.date != date_filter:
            continue
        payload = appt.to_dict()
        payload["doctorId"] = doctor_id
        result.append(payload)
    return result


def get_schedule(schedule_id: str, data_dir: str | None = None) -> dict:
    schedule = find_schedule(schedule_id, data_dir)
    if schedule is None:
        raise not_found("排班不存在")
    return schedule.to_dict()


def list_schedules(
    doctor_id: str | None = None,
    department_id: str | None = None,
    date: str | None = None,
    data_dir: str | None = None,
) -> list[dict]:
    date_filter = parse_date(date) if date else None
    result: list[dict] = []
    for schedule in load_schedules(data_dir):
        if doctor_id and schedule.doctorId != doctor_id:
            continue
        if department_id and schedule.departmentId != department_id:
            continue
        if date_filter and schedule.date != date_filter:
            continue
        result.append(schedule.to_dict())
    return result


def today_business_date(now: str | None = None) -> str:
    return business_date(app_now(now))


def _unused(_: datetime) -> None:  # pragma: no cover - 保留类型引用
    return None
