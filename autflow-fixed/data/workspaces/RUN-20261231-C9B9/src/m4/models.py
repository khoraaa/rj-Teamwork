"""候补队列与自动补位模块的数据模型与校验。

本模块只依赖标准库，提供：
- 统一业务时间工具（APP_NOW 口径，+08:00 时区）
- 本地 JSON 存储（单进程互斥锁 + 临时文件原子 rename）
- WaitlistRecord / Appointment / Schedule 三个数据模型
- 候补与预约相关的校验函数
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

TZ = timezone(timedelta(hours=8))
DEFAULT_APP_NOW = "2030-03-05T08:00:00+08:00"

# 数据文件名
SCHEDULES_FILE = "schedules.json"
APPOINTMENTS_FILE = "appointments.json"
WAITLIST_FILE = "waitlist.json"
AUDIT_FILE = "audit_logs.json"

WAITLIST_WAITING = "waiting"
WAITLIST_PROMOTED = "promoted"
WAITLIST_CANCELLED = "cancelled"

APPT_BOOKED = "booked"
APPT_CANCELLED = "cancelled"
APPT_COMPLETED = "completed"

_LOCK = threading.RLock()


class ApiError(Exception):
    """统一的业务错误，携带 HTTP 状态码与错误码。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


# --------------------------------------------------------------------------
# 时间工具
# --------------------------------------------------------------------------
def app_now(now: str | None = None) -> datetime:
    """返回业务当前时间（带 +08:00 时区）。"""
    raw = now if now is not None else os.environ.get("APP_NOW") or DEFAULT_APP_NOW
    return parse_iso(raw)


def parse_iso(value: str) -> datetime:
    """解析带时区 ISO 时间字符串，统一转换到 +08:00。"""
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "invalid_time", "时间格式非法")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ApiError(400, "invalid_time", "时间格式非法") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def format_iso(dt: datetime) -> str:
    return dt.astimezone(TZ).isoformat()


def now_iso(now: str | None = None) -> str:
    return format_iso(app_now(now))


def parse_date(value: str) -> str:
    """校验 YYYY-MM-DD 日期字符串。"""
    if not isinstance(value, str):
        raise ApiError(400, "invalid_date", "日期格式非法")
    text = value.strip()
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ApiError(400, "invalid_date", "日期格式非法") from exc
    return text


def parse_hhmm(value: str) -> tuple[int, int]:
    """校验 HH:mm 时间字符串。"""
    if not isinstance(value, str) or len(value.strip()) != 5:
        raise ApiError(400, "invalid_time", "时间格式必须为 HH:mm")
    text = value.strip()
    if text[2] != ":":
        raise ApiError(400, "invalid_time", "时间格式必须为 HH:mm")
    hh, mm = text[:2], text[3:]
    if not (hh.isdigit() and mm.isdigit()):
        raise ApiError(400, "invalid_time", "时间格式必须为 HH:mm")
    hour, minute = int(hh), int(mm)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ApiError(400, "invalid_time", "时间超出合法范围")
    return hour, minute


def schedule_start_dt(schedule: dict) -> datetime:
    """排班开始时间（带时区）。"""
    date = parse_date(schedule["date"])
    hour, minute = parse_hhmm(schedule["startTime"])
    y, m, d = (int(x) for x in date.split("-"))
    return datetime(y, m, d, hour, minute, tzinfo=TZ)


def schedule_end_dt(schedule: dict) -> datetime:
    date = parse_date(schedule["date"])
    hour, minute = parse_hhmm(schedule["endTime"])
    y, m, d = (int(x) for x in date.split("-"))
    return datetime(y, m, d, hour, minute, tzinfo=TZ)


def intervals_overlap(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    """半开区间重叠判定：a_start < b_end and b_start < a_end。"""
    return a_start < b_end and b_start < a_end


def schedules_conflict(s1: dict, s2: dict) -> bool:
    return intervals_overlap(
        schedule_start_dt(s1), schedule_end_dt(s1), schedule_start_dt(s2), schedule_end_dt(s2)
    )


# --------------------------------------------------------------------------
# 本地 JSON 存储
# --------------------------------------------------------------------------
def resolve_data_dir(data_dir: str | None = None) -> str:
    if data_dir:
        return data_dir
    env = os.environ.get("APP_DATA_DIR")
    if env:
        return env
    return os.path.join(os.getcwd(), "data")


def _path(data_dir: str | None, filename: str) -> str:
    return os.path.join(resolve_data_dir(data_dir), filename)


def read_collection(filename: str, data_dir: str | None = None) -> list[dict]:
    """读取 JSON 集合文件，不存在时返回空列表。"""
    path = _path(data_dir, filename)
    with _LOCK:
        if not os.path.exists(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (ValueError, OSError):
            return []
    if isinstance(data, dict):
        data = data.get("items", [])
    return data if isinstance(data, list) else []


def write_collection(filename: str, items: list[dict], data_dir: str | None = None) -> None:
    """原子写入 JSON 集合文件：写临时文件 + rename。"""
    directory = resolve_data_dir(data_dir)
    with _LOCK:
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, filename)
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp_", suffix=".json")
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


def storage_lock() -> threading.RLock:
    """暴露全局互斥锁，供 service 层做跨文件原子操作。"""
    return _LOCK


def append_audit(action: str, actor_id: str | None, actor_role: str | None,
                 detail: dict | None = None, data_dir: str | None = None,
                 now: str | None = None) -> dict:
    """追加一条审计记录（关键操作留痕）。"""
    logs = read_collection(AUDIT_FILE, data_dir)
    record = {
        "id": f"log-{len(logs) + 1}",
        "action": action,
        "actorId": actor_id,
        "actorRole": actor_role,
        "detail": detail or {},
        "createdAt": now_iso(now),
    }
    logs.append(record)
    write_collection(AUDIT_FILE, logs, data_dir)
    return record


# --------------------------------------------------------------------------
# 数据模型
# --------------------------------------------------------------------------
class Schedule:
    """排班模型。"""

    def __init__(self, data: dict) -> None:
        self.id = str(data.get("id", ""))
        self.doctor_id = str(data.get("doctorId", ""))
        self.department_id = str(data.get("departmentId", ""))
        self.date = str(data.get("date", ""))
        self.start_time = str(data.get("startTime", ""))
        self.end_time = str(data.get("endTime", ""))
        self.capacity = int(data.get("capacity", 0))
        self.booked_count = int(data.get("bookedCount", 0))
        self.status = str(data.get("status", "open"))

    @classmethod
    def from_dict(cls, data: dict) -> "Schedule":
        return cls(data)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "doctorId": self.doctor_id,
            "departmentId": self.department_id,
            "date": self.date,
            "startTime": self.start_time,
            "endTime": self.end_time,
            "capacity": self.capacity,
            "bookedCount": self.booked_count,
            "status": self.status,
        }

    @property
    def start_dt(self) -> datetime:
        return schedule_start_dt(self.to_dict())

    @property
    def end_dt(self) -> datetime:
        return schedule_end_dt(self.to_dict())

    def is_full(self) -> bool:
        return self.booked_count >= self.capacity

    def has_started(self, now: str | None = None) -> bool:
        return app_now(now) >= self.start_dt


class Appointment:
    """预约模型。"""

    def __init__(self, data: dict) -> None:
        self.id = str(data.get("id", ""))
        self.schedule_id = str(data.get("scheduleId", ""))
        self.patient_id = str(data.get("patientId", ""))
        self.doctor_id = str(data.get("doctorId", ""))
        self.status = str(data.get("status", APPT_BOOKED))
        self.note = data.get("note")
        self.created_at = str(data.get("createdAt", ""))
        self.cancelled_at = data.get("cancelledAt")
        self.completed_at = data.get("completedAt")

    @classmethod
    def from_dict(cls, data: dict) -> "Appointment":
        return cls(data)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scheduleId": self.schedule_id,
            "patientId": self.patient_id,
            "doctorId": self.doctor_id,
            "status": self.status,
            "note": self.note,
            "createdAt": self.created_at,
            "cancelledAt": self.cancelled_at,
            "completedAt": self.completed_at,
        }

    def is_active(self) -> bool:
        return self.status == APPT_BOOKED


class WaitlistRecord:
    """候补记录模型。"""

    def __init__(self, data: dict) -> None:
        self.id = str(data.get("id", ""))
        self.schedule_id = str(data.get("scheduleId", ""))
        self.patient_id = str(data.get("patientId", ""))
        self.status = str(data.get("status", WAITLIST_WAITING))
        self.position = int(data.get("position", 0))
        self.joined_at = str(data.get("joinedAt", ""))
        self.promoted_at = data.get("promotedAt")
        self.appointment_id = data.get("appointmentId")

    @classmethod
    def from_dict(cls, data: dict) -> "WaitlistRecord":
        return cls(data)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scheduleId": self.schedule_id,
            "patientId": self.patient_id,
            "status": self.status,
            "position": self.position,
            "joinedAt": self.joined_at,
            "promotedAt": self.promoted_at,
            "appointmentId": self.appointment_id,
        }

    def is_waiting(self) -> bool:
        return self.status == WAITLIST_WAITING


# --------------------------------------------------------------------------
# 校验函数
# --------------------------------------------------------------------------
def validate_schedule_id(schedule_id: Any) -> str:
    if not isinstance(schedule_id, str) or not schedule_id.strip():
        raise ApiError(400, "invalid_schedule_id", "scheduleId 非法")
    return schedule_id.strip()


def validate_patient_id(patient_id: Any) -> str:
    if not isinstance(patient_id, str) or not patient_id.strip():
        raise ApiError(400, "invalid_patient_id", "patientId 非法")
    return patient_id.strip()


def validate_role(role: Any) -> str:
    if role not in ("patient", "doctor", "admin"):
        raise ApiError(403, "forbidden", "角色无权访问")
    return role


def next_id(prefix: str, items: list[dict]) -> str:
    """生成稳定递增的 ID。"""
    max_num = 0
    for item in items:
        raw = str(item.get("id", ""))
        if raw.startswith(prefix + "-"):
            tail = raw[len(prefix) + 1:]
            if tail.isdigit():
                max_num = max(max_num, int(tail))
    return f"{prefix}-{max_num + 1}"
