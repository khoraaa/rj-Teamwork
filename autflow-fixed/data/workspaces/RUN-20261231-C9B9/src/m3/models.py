"""M3 预约与取消：数据模型与校验。

时间口径统一使用 APP_NOW 业务时间（带 +08:00 时区的 ISO 字符串）。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any

TZ = timezone(timedelta(hours=8))

DEFAULT_APP_NOW = "2030-03-05T08:00:00+08:00"

STATUS_BOOKED = "booked"
STATUS_CANCELLED = "cancelled"
STATUS_COMPLETED = "completed"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class ApiError(Exception):
    """统一业务异常，携带 HTTP 状态码与错误码。"""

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


def internal_error(message: str = "服务内部错误") -> ApiError:
    """基础设施/存储故障：与业务冲突(409)区分，返回 500。"""
    return ApiError(500, "internal_error", message)


def app_now(now: str | None = None) -> datetime:
    """返回业务当前时间（带时区）。优先显式 now，其次 APP_NOW 环境变量。"""
    raw = now if now is not None else os.environ.get("APP_NOW") or DEFAULT_APP_NOW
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


def parse_date(value: str) -> str:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise bad_request("日期格式非法，应为 YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        raise bad_request("日期格式非法，应为 YYYY-MM-DD")
    return value


def parse_hhmm(value: str) -> str:
    if not isinstance(value, str) or not TIME_RE.match(value):
        raise bad_request("时间格式非法，应为 HH:mm")
    return value


def combine(date_str: str, hhmm: str) -> datetime:
    """把 date + HH:mm 组合成带 +08:00 时区的 datetime。"""
    parse_date(date_str)
    parse_hhmm(hhmm)
    hour, minute = int(hhmm[:2]), int(hhmm[3:])
    year, month, day = int(date_str[:4]), int(date_str[5:7]), int(date_str[8:10])
    return datetime(year, month, day, hour, minute, tzinfo=TZ)


def iso(dt: datetime) -> str:
    return dt.astimezone(TZ).isoformat()


def business_date(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%Y-%m-%d")


@dataclass
class Schedule:
    id: str
    doctorId: str
    departmentId: str = ""
    date: str = ""
    startTime: str = ""
    endTime: str = ""
    capacity: int = 1
    bookedCount: int = 0
    status: str = "open"

    @property
    def start_at(self) -> datetime:
        return combine(self.date, self.startTime)

    @property
    def end_at(self) -> datetime:
        return combine(self.date, self.endTime)

    def overlaps(self, other: "Schedule") -> bool:
        return self.start_at < other.end_at and other.start_at < self.end_at

    def is_full(self) -> bool:
        return self.bookedCount >= self.capacity

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "doctorId": self.doctorId,
            "departmentId": self.departmentId,
            "date": self.date,
            "startTime": self.startTime,
            "endTime": self.endTime,
            "capacity": self.capacity,
            "bookedCount": self.bookedCount,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Schedule":
        return cls(
            id=str(raw.get("id", "")),
            doctorId=str(raw.get("doctorId", "")),
            departmentId=str(raw.get("departmentId", "") or ""),
            date=str(raw.get("date", "")),
            startTime=str(raw.get("startTime", "")),
            endTime=str(raw.get("endTime", "")),
            capacity=int(raw.get("capacity", 1) or 0),
            bookedCount=int(raw.get("bookedCount", 0) or 0),
            status=str(raw.get("status", "open") or "open"),
        )


@dataclass
class Appointment:
    id: str
    scheduleId: str
    patientId: str
    doctorId: str = ""
    departmentId: str = ""
    date: str = ""
    startTime: str = ""
    endTime: str = ""
    status: str = STATUS_BOOKED
    createdAt: str = ""
    cancelledAt: str = ""
    cancelledBy: str = ""
    note: str = ""
    completedAt: str = ""

    @property
    def start_at(self) -> datetime:
        return combine(self.date, self.startTime)

    @property
    def end_at(self) -> datetime:
        return combine(self.date, self.endTime)

    def overlaps(self, other: "Appointment") -> bool:
        return self.start_at < other.end_at and other.start_at < self.end_at

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scheduleId": self.scheduleId,
            "patientId": self.patientId,
            "doctorId": self.doctorId,
            "departmentId": self.departmentId,
            "date": self.date,
            "startTime": self.startTime,
            "endTime": self.endTime,
            "status": self.status,
            "createdAt": self.createdAt,
            "cancelledAt": self.cancelledAt,
            "cancelledBy": self.cancelledBy,
            "note": self.note,
            "completedAt": self.completedAt,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Appointment":
        return cls(
            id=str(raw.get("id", "")),
            scheduleId=str(raw.get("scheduleId", "")),
            patientId=str(raw.get("patientId", "")),
            doctorId=str(raw.get("doctorId", "") or ""),
            departmentId=str(raw.get("departmentId", "") or ""),
            date=str(raw.get("date", "") or ""),
            startTime=str(raw.get("startTime", "") or ""),
            endTime=str(raw.get("endTime", "") or ""),
            status=str(raw.get("status", STATUS_BOOKED) or STATUS_BOOKED),
            createdAt=str(raw.get("createdAt", "") or ""),
            cancelledAt=str(raw.get("cancelledAt", "") or ""),
            cancelledBy=str(raw.get("cancelledBy", "") or ""),
            note=str(raw.get("note", "") or ""),
            completedAt=str(raw.get("completedAt", "") or ""),
        )


@dataclass
class WaitlistEntry:
    id: str
    scheduleId: str
    patientId: str
    status: str = "waiting"
    position: int = 1
    joinedAt: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scheduleId": self.scheduleId,
            "patientId": self.patientId,
            "status": self.status,
            "position": self.position,
            "joinedAt": self.joinedAt,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "WaitlistEntry":
        return cls(
            id=str(raw.get("id", "")),
            scheduleId=str(raw.get("scheduleId", "")),
            patientId=str(raw.get("patientId", "")),
            status=str(raw.get("status", "waiting") or "waiting"),
            position=int(raw.get("position", 1) or 1),
            joinedAt=str(raw.get("joinedAt", "") or ""),
        )


@dataclass
class AuditLog:
    id: str
    action: str
    actorId: str = ""
    actorRole: str = ""
    targetId: str = ""
    detail: dict = field(default_factory=dict)
    createdAt: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "action": self.action,
            "actorId": self.actorId,
            "actorRole": self.actorRole,
            "targetId": self.targetId,
            "detail": self.detail,
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "AuditLog":
        return cls(
            id=str(raw.get("id", "")),
            action=str(raw.get("action", "")),
            actorId=str(raw.get("actorId", "") or ""),
            actorRole=str(raw.get("actorRole", "") or ""),
            targetId=str(raw.get("targetId", "") or ""),
            detail=dict(raw.get("detail") or {}),
            createdAt=str(raw.get("createdAt", "") or ""),
        )


def validate_schedule_payload(payload: Any) -> dict:
    """校验排班创建请求体（供 M2 复用）。"""
    if not isinstance(payload, dict):
        raise bad_request("请求体必须为 JSON 对象")
    doctor_id = payload.get("doctorId")
    if not isinstance(doctor_id, str) or not doctor_id.strip():
        raise bad_request("doctorId 非法")
    date_str = parse_date(payload.get("date"))
    start = parse_hhmm(payload.get("startTime"))
    end = parse_hhmm(payload.get("endTime"))
    if start >= end:
        raise bad_request("startTime 必须早于 endTime")
    capacity = payload.get("capacity")
    if isinstance(capacity, bool) or not isinstance(capacity, int):
        raise bad_request("capacity 必须为整数")
    if capacity < 1 or capacity > 50:
        raise bad_request("capacity 必须在 1-50 之间")
    department_id = payload.get("departmentId") or ""
    if not isinstance(department_id, str):
        raise bad_request("departmentId 非法")
    return {
        "doctorId": doctor_id.strip(),
        "departmentId": department_id.strip(),
        "date": date_str,
        "startTime": start,
        "endTime": end,
        "capacity": capacity,
    }


def as_dict(obj: Any) -> dict:
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    return asdict(obj)
