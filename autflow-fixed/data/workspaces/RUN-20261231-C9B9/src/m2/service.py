"""排班管理业务逻辑（M2）。

仅使用 Python 标准库。数据以本地 JSON 存储，写入采用
“写临时文件 + 原子 rename”，并用单进程互斥锁保护写操作。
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
        ConflictError,
        DEFAULT_DATA_DIR,
        NotFoundError,
        Schedule,
        ValidationError,
        app_now,
        business_date,
        parse_capacity,
        parse_date,
        parse_time,
        time_to_minutes,
    )
except ImportError:  # 以独立文件方式加载时回退到绝对导入
    from src.m2.models import (
        ConflictError,
        DEFAULT_DATA_DIR,
        NotFoundError,
        Schedule,
        ValidationError,
        app_now,
        business_date,
        parse_capacity,
        parse_date,
        parse_time,
        time_to_minutes,
    )

_LOCK = threading.RLock()
_SCHEDULES_FILE = "schedules.json"


def _data_dir(data_dir: str | None) -> str:
    return data_dir if data_dir else DEFAULT_DATA_DIR


def _schedules_path(data_dir: str | None) -> str:
    return os.path.join(_data_dir(data_dir), _SCHEDULES_FILE)


def _read_json(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            content = fh.read()
    except OSError:
        return default
    if not content.strip():
        return default
    try:
        return json.loads(content)
    except ValueError:
        return default


def _write_json(path: str, payload: Any) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _load_schedules(data_dir: str | None) -> list[Schedule]:
    raw = _read_json(_schedules_path(data_dir), [])
    if isinstance(raw, dict):
        raw = raw.get("schedules", [])
    if not isinstance(raw, list):
        return []
    result: list[Schedule] = []
    for item in raw:
        if isinstance(item, dict):
            result.append(Schedule.from_dict(item))
    return result


def _save_schedules(schedules: list[Schedule], data_dir: str | None) -> None:
    _write_json(
        _schedules_path(data_dir),
        [s.to_dict() for s in schedules],
    )


def _new_id() -> str:
    return "sch-" + uuid.uuid4().hex[:12]


from src.transaction import atomic

@atomic
def create_schedule(
    doctor_id: str,
    date: str,
    start_time: str,
    end_time: str,
    capacity: int,
    department_id: str = "",
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """创建排班。返回排班字典；非法参数抛 ValidationError，冲突抛 ConflictError。"""
    if not isinstance(doctor_id, str) or not doctor_id.strip():
        raise ValidationError("doctorId 不能为空")
    doctor_id = doctor_id.strip()
    if department_id is None:
        department_id = ""
    if not isinstance(department_id, str):
        raise ValidationError("departmentId 必须为字符串")
    department_id = department_id.strip()

    date = parse_date(date)
    start_time = parse_time(start_time, "startTime")
    end_time = parse_time(end_time, "endTime")
    if time_to_minutes(start_time) >= time_to_minutes(end_time):
        raise ValidationError("startTime 必须严格早于 endTime")
    capacity = parse_capacity(capacity)

    today = business_date(now)
    if date < today:
        raise ValidationError("排班日期不能早于当前业务日期")

    schedule = Schedule(
        id=_new_id(),
        doctor_id=doctor_id,
        date=date,
        start_time=start_time,
        end_time=end_time,
        capacity=capacity,
        department_id=department_id,
        booked_count=0,
        created_at=app_now(now).isoformat(),
    )

    with _LOCK:
        schedules = _load_schedules(data_dir)
        for existing in schedules:
            if existing.overlaps(schedule):
                raise ConflictError("同一医生同一天存在时间重叠的排班")
        schedules.append(schedule)
        _save_schedules(schedules, data_dir)

    return schedule.to_dict()


def list_schedules(
    doctor_id: str | None = None,
    department_id: str | None = None,
    date: str | None = None,
    data_dir: str | None = None,
) -> dict:
    """按医生、科室、日期筛选排班。返回 {"items": [...], "total": n}。"""
    if doctor_id is not None and not isinstance(doctor_id, str):
        raise ValidationError("doctorId 必须为字符串")
    if department_id is not None and not isinstance(department_id, str):
        raise ValidationError("departmentId 必须为字符串")
    if date is not None:
        date = parse_date(date)

    with _LOCK:
        schedules = _load_schedules(data_dir)

    items = []
    for schedule in schedules:
        if doctor_id and schedule.doctor_id != doctor_id:
            continue
        if department_id and schedule.department_id != department_id:
            continue
        if date and schedule.date != date:
            continue
        items.append(schedule.to_dict())

    items.sort(key=lambda s: (s["date"], s["startTime"], s["doctorId"], s["id"]))
    return {"items": items, "total": len(items)}


def get_schedule(schedule_id: str, data_dir: str | None = None) -> dict:
    """按 ID 获取排班；不存在抛 NotFoundError。"""
    if not isinstance(schedule_id, str) or not schedule_id.strip():
        raise ValidationError("scheduleId 不能为空")
    schedule_id = schedule_id.strip()

    with _LOCK:
        schedules = _load_schedules(data_dir)

    for schedule in schedules:
        if schedule.id == schedule_id:
            return schedule.to_dict()
    raise NotFoundError("排班不存在")


@atomic
def update_schedule(
    schedule_id: str,
    doctor_id: str | None = None,
    date: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    capacity: int | None = None,
    department_id: str | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """管理排班：修改排班字段，保持时间合法性与同医生同日不重叠约束。"""
    if not isinstance(schedule_id, str) or not schedule_id.strip():
        raise ValidationError("scheduleId 不能为空")
    schedule_id = schedule_id.strip()

    with _LOCK:
        schedules = _load_schedules(data_dir)
        target = None
        for schedule in schedules:
            if schedule.id == schedule_id:
                target = schedule
                break
        if target is None:
            raise NotFoundError("排班不存在")

        new_doctor = target.doctor_id if doctor_id is None else str(doctor_id).strip()
        new_date = target.date if date is None else parse_date(date)
        new_start = (
            target.start_time if start_time is None else parse_time(start_time, "startTime")
        )
        new_end = target.end_time if end_time is None else parse_time(end_time, "endTime")
        new_capacity = (
            target.capacity if capacity is None else parse_capacity(capacity)
        )
        new_department = (
            target.department_id
            if department_id is None
            else str(department_id).strip()
        )

        if not new_doctor:
            raise ValidationError("doctorId 不能为空")
        if time_to_minutes(new_start) >= time_to_minutes(new_end):
            raise ValidationError("startTime 必须严格早于 endTime")
        if new_date < business_date(now):
            raise ValidationError("排班日期不能早于当前业务日期")
        if new_capacity < target.booked_count:
            raise ConflictError("capacity 不能小于已预约数量")

        candidate = Schedule(
            id=target.id,
            doctor_id=new_doctor,
            date=new_date,
            start_time=new_start,
            end_time=new_end,
            capacity=new_capacity,
            department_id=new_department,
            booked_count=target.booked_count,
            created_at=target.created_at,
            extra=dict(target.extra),
        )
        for other in schedules:
            if other.id == candidate.id:
                continue
            if other.overlaps(candidate):
                raise ConflictError("同一医生同一天存在时间重叠的排班")

        target.doctor_id = candidate.doctor_id
        target.date = candidate.date
        target.start_time = candidate.start_time
        target.end_time = candidate.end_time
        target.capacity = candidate.capacity
        target.department_id = candidate.department_id
        _save_schedules(schedules, data_dir)
        return target.to_dict()


@atomic
def delete_schedule(schedule_id: str, data_dir: str | None = None) -> dict:
    """删除排班；存在已预约记录时返回冲突。"""
    if not isinstance(schedule_id, str) or not schedule_id.strip():
        raise ValidationError("scheduleId 不能为空")
    schedule_id = schedule_id.strip()

    with _LOCK:
        schedules = _load_schedules(data_dir)
        target = None
        for schedule in schedules:
            if schedule.id == schedule_id:
                target = schedule
                break
        if target is None:
            raise NotFoundError("排班不存在")
        if target.booked_count > 0:
            raise ConflictError("排班存在已预约记录，不能删除")
        remaining = [s for s in schedules if s.id != schedule_id]
        _save_schedules(remaining, data_dir)
        return {"id": schedule_id, "deleted": True}


__all__ = [
    "Schedule",
    "ValidationError",
    "ConflictError",
    "NotFoundError",
    "create_schedule",
    "list_schedules",
    "get_schedule",
    "update_schedule",
    "delete_schedule",
]
