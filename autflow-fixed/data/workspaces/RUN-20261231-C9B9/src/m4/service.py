"""候补队列与自动补位模块的业务逻辑。

对外导出（设计 public_api）：
- join_waitlist(schedule_id, patient_id, data_dir=None, now=None) -> dict
- list_waitlist(schedule_id=None, role='patient', user_id=None, data_dir=None) -> list[dict]
- cancel_appointment(appointment_id, actor_id, actor_role, data_dir=None, now=None) -> dict
- get_schedule(schedule_id, data_dir=None) -> dict

所有时间比较统一走 models.app_now / 统一时间工具函数（APP_NOW 口径）。
所有写操作在全局互斥锁内完成，并以“写临时文件 + 原子 rename”落盘，
保证并发预约与候补补位不产生半条记录。
"""

from __future__ import annotations

from typing import Any

from .models import (
    APPT_BOOKED,
    APPT_CANCELLED,
    APPOINTMENTS_FILE,
    SCHEDULES_FILE,
    WAITLIST_FILE,
    WAITLIST_PROMOTED,
    WAITLIST_WAITING,
    ApiError,
    Appointment,
    Schedule,
    WaitlistRecord,
    append_audit,
    app_now,
    format_iso,
    next_id,
    now_iso,
    read_collection,
    schedule_end_dt,
    schedule_start_dt,
    schedules_conflict,
    storage_lock,
    validate_patient_id,
    validate_role,
    validate_schedule_id,
    write_collection,
)

__all__ = [
    "join_waitlist",
    "list_waitlist",
    "cancel_appointment",
    "get_schedule",
    "promote_waitlist",
    "ApiError",
]


# --------------------------------------------------------------------------
# 内部读取辅助
# --------------------------------------------------------------------------
def _load_schedules(data_dir: str | None) -> list[dict]:
    return read_collection(SCHEDULES_FILE, data_dir)


def _load_appointments(data_dir: str | None) -> list[dict]:
    return read_collection(APPOINTMENTS_FILE, data_dir)


def _load_waitlist(data_dir: str | None) -> list[dict]:
    return read_collection(WAITLIST_FILE, data_dir)


def _find_schedule(schedules: list[dict], schedule_id: str) -> dict:
    for item in schedules:
        if str(item.get("id")) == schedule_id:
            return item
    raise ApiError(404, "schedule_not_found", "排班不存在")


def _find_appointment(appointments: list[dict], appointment_id: str) -> dict | None:
    for appt in appointments:
        if str(appt.get("id")) == appointment_id:
            return appt
    return None


def _require_appointment(appointments: list[dict], appointment_id: str) -> dict:
    """按 ID 查找预约，缺失时抛 404（不伪造记录）。"""
    found = _find_appointment(appointments, appointment_id)
    if found is None:
        raise ApiError(404, "appointment_not_found", "预约不存在")
    return found


def _is_full(schedule: dict, booked: int) -> bool:
    """排班是否已满员：有效预约数达到容量即满员（容量 <= 0 视为满员）。"""
    capacity = int(schedule.get("capacity", 0))
    if capacity <= 0:
        return True
    return booked >= capacity


def _schedule_has_time(schedule: dict) -> bool:
    """排班是否具备可比较的日期与起止时间。"""
    return bool(str(schedule.get("date") or "").strip()
                and str(schedule.get("startTime") or "").strip()
                and str(schedule.get("endTime") or "").strip())


def _active_appointments_for(appointments: list[dict], schedule_id: str) -> list[dict]:
    return [
        a for a in appointments
        if str(a.get("scheduleId")) == schedule_id and a.get("status") == APPT_BOOKED
    ]


def _recount_booked(schedule: dict, appointments: list[dict]) -> int:
    count = len(_active_appointments_for(appointments, str(schedule.get("id"))))
    schedule["bookedCount"] = count
    return count


def _patient_has_conflict(patient_id: str, target_schedule: dict,
                          schedules: list[dict], appointments: list[dict]) -> bool:
    """检查病人在目标排班时间段内是否已有其他有效预约（双向重叠检查）。"""
    if not _schedule_has_time(target_schedule):
        return False
    schedule_map = {str(s.get("id")): s for s in schedules}
    for appt in appointments:
        if appt.get("status") != APPT_BOOKED:
            continue
        if str(appt.get("patientId")) != patient_id:
            continue
        other = schedule_map.get(str(appt.get("scheduleId")))
        if other is None:
            continue
        if str(other.get("id")) == str(target_schedule.get("id")):
            continue
        if not _schedule_has_time(other):
            continue
        if schedules_conflict(other, target_schedule):
            return True
    return False


def _patient_has_active_appointment(patient_id: str, schedule_id: str,
                                    appointments: list[dict]) -> bool:
    for appt in appointments:
        if (str(appt.get("patientId")) == patient_id
                and str(appt.get("scheduleId")) == schedule_id
                and appt.get("status") == APPT_BOOKED):
            return True
    return False


# --------------------------------------------------------------------------
# 公开接口：排班查询
# --------------------------------------------------------------------------
def get_schedule(schedule_id: str, data_dir: str | None = None) -> dict:
    """按 ID 查询排班，返回含 bookedCount 的排班字典。"""
    sid = validate_schedule_id(schedule_id)
    schedules = _load_schedules(data_dir)
    schedule = _find_schedule(schedules, sid)
    appointments = _load_appointments(data_dir)
    _recount_booked(schedule, appointments)
    return Schedule.from_dict(schedule).to_dict()


# --------------------------------------------------------------------------
# 公开接口：加入候补
# --------------------------------------------------------------------------
from src.transaction import atomic

@atomic
def join_waitlist(schedule_id: str, patient_id: str, data_dir: str | None = None,
                  now: str | None = None) -> dict:
    """排班满员时病人加入候补，返回含 joinedAt 与 position 的候补记录。"""
    sid = validate_schedule_id(schedule_id)
    pid = validate_patient_id(patient_id)
    joined_at = now_iso(now)

    with storage_lock():
        schedules = _load_schedules(data_dir)
        appointments = _load_appointments(data_dir)
        waitlist = _load_waitlist(data_dir)

        schedule = _find_schedule(schedules, sid)
        if app_now(now) >= schedule_start_dt(schedule):
            raise ApiError(409, "schedule_started", "已开诊，不能候补")
        booked = _recount_booked(schedule, appointments)
        if not _is_full(schedule, booked):
            raise ApiError(409, "schedule_not_full", "排班未满员，无需加入候补")

        if _patient_has_active_appointment(pid, sid, appointments):
            raise ApiError(409, "already_booked", "该病人已预约此排班")

        for record in waitlist:
            if (str(record.get("scheduleId")) == sid
                    and str(record.get("patientId")) == pid
                    and record.get("status") == WAITLIST_WAITING):
                raise ApiError(409, "already_waitlisted", "该病人已在此排班候补队列中")

        existing = [
            r for r in waitlist
            if str(r.get("scheduleId")) == sid and r.get("status") == WAITLIST_WAITING
        ]
        position = max((int(r["position"]) for r in existing), default=0) + 1

        record = WaitlistRecord({
            "id": next_id("w", waitlist),
            "scheduleId": sid,
            "patientId": pid,
            "status": WAITLIST_WAITING,
            "position": position,
            "joinedAt": joined_at,
            "promotedAt": None,
            "appointmentId": None,
        }).to_dict()

        waitlist.append(record)
        write_collection(WAITLIST_FILE, waitlist, data_dir)
        append_audit(
            "waitlist.join", pid, "patient",
            {"waitlistId": record["id"], "scheduleId": sid, "position": position},
            data_dir, now,
        )
        return record


# --------------------------------------------------------------------------
# 公开接口：候补列表
# --------------------------------------------------------------------------
def list_waitlist(schedule_id: str | None = None, role: str = "patient",
                  user_id: str | None = None, data_dir: str | None = None) -> list[dict]:
    """查询候补记录。病人仅返回本人记录，管理员返回全部记录。"""
    role = validate_role(role)
    sid: str | None = None
    if schedule_id is not None:
        if not isinstance(schedule_id, str) or not schedule_id.strip():
            raise ApiError(400, "invalid_schedule_id", "scheduleId 非法")
        sid = schedule_id.strip()

    waitlist = _load_waitlist(data_dir)
    result: list[dict] = []
    for record in waitlist:
        if sid is not None and str(record.get("scheduleId")) != sid:
            continue
        if role == "patient":
            if user_id is None or str(record.get("patientId")) != str(user_id):
                continue
        elif role == "doctor":
            if user_id is None or str(record.get("patientId")) != str(user_id):
                continue
        result.append(WaitlistRecord.from_dict(record).to_dict())

    result.sort(key=lambda r: (str(r.get("scheduleId")), int(r.get("position", 0)),
                               str(r.get("joinedAt", ""))))
    return result


# --------------------------------------------------------------------------
# 候补自动补位
# --------------------------------------------------------------------------
@atomic
def promote_waitlist(schedule_id: str, data_dir: str | None = None,
                     now: str | None = None) -> dict | None:
    """在排班出现空位时按 position 顺序尝试补位，返回被转正的候补记录或 None。

    被跳过的候补记录不删除、不重排 position；补位失败时整体不落盘。
    """
    sid = validate_schedule_id(schedule_id)
    created_at = now_iso(now)

    with storage_lock():
        schedules = _load_schedules(data_dir)
        appointments = _load_appointments(data_dir)
        waitlist = _load_waitlist(data_dir)

        schedule = _find_schedule(schedules, sid)
        booked = _recount_booked(schedule, appointments)
        capacity = int(schedule.get("capacity", 0))
        if capacity <= 0 or booked >= capacity or app_now(now) >= schedule_start_dt(schedule):
            return None

        candidates = [
            r for r in waitlist
            if str(r.get("scheduleId")) == sid and r.get("status") == WAITLIST_WAITING
        ]
        candidates.sort(key=lambda r: (int(r.get("position", 0)), str(r.get("joinedAt", ""))))

        for record in candidates:
            patient_id = str(record.get("patientId"))
            if _patient_has_active_appointment(patient_id, sid, appointments):
                continue
            if _patient_has_conflict(patient_id, schedule, schedules, appointments):
                continue

            appointment = Appointment({
                "id": next_id("a", appointments),
                "scheduleId": sid,
                "patientId": patient_id,
                "doctorId": str(schedule.get("doctorId", "")),
                "status": APPT_BOOKED,
                "note": None,
                "createdAt": created_at,
                "cancelledAt": None,
                "completedAt": None,
            }).to_dict()

            # Preserve the interval for later cross-doctor conflict checks.
            for key in ("date", "startTime", "endTime", "departmentId"):
                appointment[key] = schedule.get(key)
            new_appointments = list(appointments) + [appointment]
            new_booked = len(_active_appointments_for(new_appointments, sid))
            if new_booked > capacity:
                continue

            new_waitlist = []
            promoted_record = None
            for item in waitlist:
                if str(item.get("id")) == str(record.get("id")):
                    updated = dict(item)
                    updated["status"] = WAITLIST_PROMOTED
                    updated["promotedAt"] = created_at
                    updated["appointmentId"] = appointment["id"]
                    new_waitlist.append(updated)
                    promoted_record = updated
                else:
                    new_waitlist.append(item)

            new_schedule = dict(schedule)
            new_schedule["bookedCount"] = new_booked
            new_schedules = [
                new_schedule if str(s.get("id")) == sid else s for s in schedules
            ]

            # 三份文件全部写成功才算补位成功；任一步失败则回滚已写文件。
            written: list[tuple[str, list[dict]]] = []
            try:
                write_collection(APPOINTMENTS_FILE, new_appointments, data_dir)
                written.append((APPOINTMENTS_FILE, appointments))
                write_collection(WAITLIST_FILE, new_waitlist, data_dir)
                written.append((WAITLIST_FILE, waitlist))
                write_collection(SCHEDULES_FILE, new_schedules, data_dir)
                written.append((SCHEDULES_FILE, schedules))
            except BaseException:
                for filename, original in reversed(written):
                    try:
                        write_collection(filename, original, data_dir)
                    except BaseException:
                        pass
                raise

            append_audit(
                "waitlist.promote", patient_id, "patient",
                {"waitlistId": record.get("id"), "scheduleId": sid,
                 "appointmentId": appointment["id"]},
                data_dir, now,
            )
            return WaitlistRecord.from_dict(promoted_record).to_dict()

        return None


# --------------------------------------------------------------------------
# 公开接口：取消预约（同步触发候补补位）
# --------------------------------------------------------------------------
@atomic
def cancel_appointment(appointment_id: str, actor_id: str, actor_role: str,
                       data_dir: str | None = None, now: str | None = None) -> dict:
    """取消预约并释放号源，同步按候补顺序自动补位。"""
    if not isinstance(appointment_id, str) or not appointment_id.strip():
        raise ApiError(400, "invalid_appointment_id", "appointmentId 非法")
    aid = appointment_id.strip()
    if actor_role not in ("patient", "admin"):
        raise ApiError(403, "forbidden", "无权取消预约")
    cancelled_at = now_iso(now)

    with storage_lock():
        appointments = _load_appointments(data_dir)
        target = _require_appointment(appointments, aid)

        if actor_role == "patient" and str(target.get("patientId")) != str(actor_id):
            raise ApiError(403, "forbidden", "只能取消自己的预约")

        if target.get("status") != APPT_BOOKED:
            raise ApiError(409, "invalid_status", "预约当前状态不可取消")

        target["status"] = APPT_CANCELLED
        target["cancelledAt"] = cancelled_at
        write_collection(APPOINTMENTS_FILE, appointments, data_dir)

        schedule_id = str(target.get("scheduleId"))
        schedules = _load_schedules(data_dir)
        schedule = _find_schedule(schedules, schedule_id)
        _recount_booked(schedule, appointments)
        write_collection(SCHEDULES_FILE, schedules, data_dir)

        append_audit(
            "appointment.cancel", actor_id, actor_role,
            {"appointmentId": aid, "scheduleId": schedule_id},
            data_dir, now,
        )

        promoted = promote_waitlist(schedule_id, data_dir, now)

        result = Appointment.from_dict(target).to_dict()
        result["promotedWaitlistId"] = promoted["id"] if promoted else None
        result["promotedPatientId"] = promoted["patientId"] if promoted else None
        return result
