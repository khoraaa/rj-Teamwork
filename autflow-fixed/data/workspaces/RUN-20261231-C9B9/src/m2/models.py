"""排班管理数据模型与校验（M2）。

仅使用 Python 标准库。时间口径统一使用 APP_NOW 业务时间（+08:00）。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))

MIN_CAPACITY = 1
MAX_CAPACITY = 50

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

DEFAULT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
)


class ValidationError(ValueError):
    """参数非法（对应 HTTP 400）。"""


class ConflictError(RuntimeError):
    """状态冲突（对应 HTTP 409）。"""


class NotFoundError(LookupError):
    """对象不存在（对应 HTTP 404）。"""


def app_now(now: str | None = None) -> datetime:
    """返回业务当前时间（带 +08:00 时区）。"""
    raw = now if now is not None else os.environ.get("APP_NOW")
    if raw is None or str(raw).strip() == "":
        return datetime.now(TZ)
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError("APP_NOW 时间格式非法") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def business_date(now: str | None = None) -> str:
    """业务日期（以 APP_NOW 的 +08:00 时区日期为准）。"""
    return app_now(now).date().isoformat()


def parse_date(value: object, field_name: str = "date") -> str:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValidationError(f"{field_name} 必须为 YYYY-MM-DD 格式")
    try:
        _date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError(f"{field_name} 不是合法日期") from exc
    return value


def parse_time(value: object, field_name: str = "time") -> str:
    if not isinstance(value, str) or not _TIME_RE.match(value):
        raise ValidationError(f"{field_name} 必须为 HH:mm 格式（00:00-23:59）")
    return value


def time_to_minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def parse_capacity(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError("capacity 必须为整数")
    if value < MIN_CAPACITY or value > MAX_CAPACITY:
        raise ValidationError(
            f"capacity 必须在 {MIN_CAPACITY}-{MAX_CAPACITY} 之间"
        )
    return value


def schedule_start_datetime(schedule: "Schedule") -> datetime:
    """排班开始时间（带 +08:00 时区）。"""
    hour, minute = schedule.start_time.split(":")
    day = _date.fromisoformat(schedule.date)
    return datetime(
        day.year, day.month, day.day, int(hour), int(minute), tzinfo=TZ
    )


def schedule_end_datetime(schedule: "Schedule") -> datetime:
    hour, minute = schedule.end_time.split(":")
    day = _date.fromisoformat(schedule.date)
    return datetime(
        day.year, day.month, day.day, int(hour), int(minute), tzinfo=TZ
    )


@dataclass
class Schedule:
    """排班记录。"""

    id: str
    doctor_id: str
    date: str
    start_time: str
    end_time: str
    capacity: int
    department_id: str = ""
    booked_count: int = 0
    created_at: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = {
            "id": self.id,
            "doctorId": self.doctor_id,
            "departmentId": self.department_id,
            "date": self.date,
            "startTime": self.start_time,
            "endTime": self.end_time,
            "capacity": self.capacity,
            "bookedCount": self.booked_count,
            "createdAt": self.created_at,
        }
        for key, value in self.extra.items():
            data.setdefault(key, value)
        return data

    @classmethod
    def from_dict(cls, raw: dict) -> "Schedule":
        known = {
            "id",
            "doctorId",
            "departmentId",
            "date",
            "startTime",
            "endTime",
            "capacity",
            "bookedCount",
            "createdAt",
        }
        extra = {k: v for k, v in raw.items() if k not in known}
        return cls(
            id=str(raw.get("id", "")),
            doctor_id=str(raw.get("doctorId", "")),
            date=str(raw.get("date", "")),
            start_time=str(raw.get("startTime", "")),
            end_time=str(raw.get("endTime", "")),
            capacity=int(raw.get("capacity", 0) or 0),
            department_id=str(raw.get("departmentId", "") or ""),
            booked_count=int(raw.get("bookedCount", 0) or 0),
            created_at=str(raw.get("createdAt", "") or ""),
            extra=extra,
        )

    def overlaps(self, other: "Schedule") -> bool:
        """同医生同日时间是否重叠（半开区间 [start, end)）。"""
        if self.doctor_id != other.doctor_id or self.date != other.date:
            return False
        a_start = time_to_minutes(self.start_time)
        a_end = time_to_minutes(self.end_time)
        b_start = time_to_minutes(other.start_time)
        b_end = time_to_minutes(other.end_time)
        return a_start < b_end and b_start < a_end

    def validate(self) -> None:
        if not self.doctor_id:
            raise ValidationError("doctorId 不能为空")
        parse_date(self.date)
        parse_time(self.start_time, "startTime")
        parse_time(self.end_time, "endTime")
        if time_to_minutes(self.start_time) >= time_to_minutes(self.end_time):
            raise ValidationError("startTime 必须严格早于 endTime")
        parse_capacity(self.capacity)
