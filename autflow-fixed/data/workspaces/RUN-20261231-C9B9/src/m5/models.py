"""M5 数据模型与校验：医生就诊完成与预约查询。

仅使用 Python 标准库。时间统一使用 APP_NOW 业务时间口径。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any

TZ = timezone(timedelta(hours=8))
DEFAULT_NOW = "2030-03-05T08:00:00+08:00"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

APPOINTMENT_STATUS_BOOKED = "booked"
APPOINTMENT_STATUS_CANCELLED = "cancelled"
APPOINTMENT_STATUS_COMPLETED = "completed"

ROLE_PATIENT = "patient"
ROLE_DOCTOR = "doctor"
ROLE_ADMIN = "admin"


class ApiError(Exception):
    """统一业务错误：携带 HTTP 状态码与稳定错误码。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


def bad_request(message: str) -> ApiError:
    return ApiError(400, "bad_request", message)


def unauthorized(message: str = "未登录") -> ApiError:
    return ApiError(401, "unauthorized", message)


def forbidden(message: str = "无权限") -> ApiError:
    return ApiError(403, "forbidden", message)


def not_found(message: str = "资源不存在") -> ApiError:
    return ApiError(404, "not_found", message)


def conflict(message: str) -> ApiError:
    return ApiError(409, "conflict", message)


def resolve_now(now: str | None = None) -> datetime:
    """解析业务时间：显式参数 > APP_NOW 环境变量 > 默认值。

    APP_NOW 未设置时回退到 DEFAULT_NOW（固定业务时间），保证测试与运行口径一致。
    """
    raw = now or os.environ.get("APP_NOW") or DEFAULT_NOW
    return parse_iso(raw)


def parse_iso(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise bad_request("时间格式非法")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise bad_request("时间格式非法")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def now_iso(now: str | None = None) -> str:
    return resolve_now(now).isoformat()


def business_date(now: str | None = None) -> str:
    return resolve_now(now).date().isoformat()


def validate_date(value: Any, field_name: str = "date") -> str:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise bad_request(f"{field_name} 格式非法，应为 YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise bad_request(f"{field_name} 不是合法日期")
    return value


def validate_time(value: Any, field_name: str = "time") -> str:
    if not isinstance(value, str) or not TIME_RE.match(value):
        raise bad_request(f"{field_name} 格式非法，应为 HH:mm")
    return value


def validate_note(value: Any) -> str:
    """就诊备注必填：非字符串或空白内容一律 400。"""
    if value is None:
        raise bad_request("就诊备注不能为空")
    if not isinstance(value, str):
        raise bad_request("就诊备注必须为字符串")
    text = value.strip()
    if not text:
        raise bad_request("就诊备注不能为空")
    return text


def schedule_window(schedule: dict) -> tuple[datetime, datetime]:
    date = schedule.get("date")
    start = schedule.get("startTime")
    end = schedule.get("endTime")
    try:
        start_dt = datetime.fromisoformat(f"{date}T{start}:00").replace(tzinfo=TZ)
        end_dt = datetime.fromisoformat(f"{date}T{end}:00").replace(tzinfo=TZ)
    except (TypeError, ValueError):
        raise bad_request("排班时间非法")
    return start_dt, end_dt


def overlaps(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    return a_start < b_end and b_start < a_end


@dataclass
class Appointment:
    id: str
    scheduleId: str
    patientId: str
    doctorId: str
    departmentId: str = ""
    date: str = ""
    startTime: str = ""
    endTime: str = ""
    status: str = APPOINTMENT_STATUS_BOOKED
    note: str = ""
    createdAt: str = ""
    updatedAt: str = ""
    completedAt: str = ""
    cancelledAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Appointment":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        payload = {k: v for k, v in (data or {}).items() if k in known}
        payload.setdefault("id", "")
        payload.setdefault("scheduleId", "")
        payload.setdefault("patientId", "")
        payload.setdefault("doctorId", "")
        return cls(**payload)


@dataclass
class AppointmentListResponse:
    items: list = field(default_factory=list)
    total: int = 0

    def to_dict(self) -> dict:
        return {"items": [i.to_dict() if isinstance(i, Appointment) else i for i in self.items],
                "total": self.total}

    @classmethod
    def build(cls, appointments: list) -> "AppointmentListResponse":
        items = [a.to_dict() if isinstance(a, Appointment) else dict(a) for a in appointments]
        return cls(items=items, total=len(items))


@dataclass
class CompleteAppointmentRequest:
    note: str = ""

    @classmethod
    def from_dict(cls, data: Any) -> "CompleteAppointmentRequest":
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise bad_request("请求体必须为 JSON 对象")
        return cls(note=validate_note(data.get("note")))

    def to_dict(self) -> dict:
        return {"note": self.note}
