"""M1 身份认证与角色权限：数据模型与校验（本地 JSON 存储）。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any

TZ = timezone(timedelta(hours=8))

ROLES = ("patient", "doctor", "admin")

ROLE_HOME = {
    "patient": "/patient",
    "doctor": "/doctor",
    "admin": "/admin",
}

ROLE_MENU = {
    "patient": ["find_doctor", "my_appointments", "waitlist"],
    "doctor": ["my_schedules", "my_patients"],
    "admin": ["schedule_manage", "appointment_overview", "stats_audit"],
}

SESSION_TTL_HOURS = 24

_LOCK = threading.RLock()


class AppError(Exception):
    """统一业务错误，携带 HTTP 状态码与错误码。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


def now_iso(now: str | None = None) -> str:
    """统一业务时间口径：优先使用传入的 APP_NOW，其次环境变量，最后系统时间。"""
    raw = now if now is not None else os.environ.get("APP_NOW")
    if raw:
        return normalize_iso(raw)
    return datetime.now(TZ).replace(microsecond=0).isoformat()


def normalize_iso(value: str) -> str:
    dt = parse_iso(value)
    return dt.replace(microsecond=0).isoformat()


def parse_iso(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise AppError(400, "invalid_time", "时间格式非法")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise AppError(400, "invalid_time", "时间格式非法") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def business_date(now: str | None = None) -> str:
    return parse_iso(now_iso(now)).date().isoformat()


def is_expired(expires_at: str, now: str | None = None) -> bool:
    return parse_iso(now_iso(now)) >= parse_iso(expires_at)


def add_hours(now: str | None, hours: int) -> str:
    return (parse_iso(now_iso(now)) + timedelta(hours=hours)).replace(microsecond=0).isoformat()


@dataclass
class User:
    id: str
    username: str
    password: str
    role: str
    name: str = ""
    departmentId: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "User":
        return cls(
            id=str(data.get("id", "")),
            username=str(data.get("username", "")),
            password=str(data.get("password", "")),
            role=str(data.get("role", "")),
            name=str(data.get("name", "")),
            departmentId=str(data.get("departmentId", "")),
        )

    def public_dict(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "role": self.role,
            "name": self.name,
            "departmentId": self.departmentId,
        }


@dataclass
class Session:
    token: str
    userId: str
    role: str
    createdAt: str
    expiresAt: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Session":
        return cls(
            token=str(data.get("token", "")),
            userId=str(data.get("userId", "")),
            role=str(data.get("role", "")),
            createdAt=str(data.get("createdAt", "")),
            expiresAt=str(data.get("expiresAt", "")),
        )


@dataclass
class MeResponse:
    role: str
    defaultHome: str
    menu: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"role": self.role, "defaultHome": self.defaultHome, "menu": list(self.menu)}


@dataclass
class Schedule:
    id: str
    doctorId: str
    departmentId: str
    date: str
    startTime: str
    endTime: str
    capacity: int
    bookedCount: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Schedule":
        return cls(
            id=str(data.get("id", "")),
            doctorId=str(data.get("doctorId", "")),
            departmentId=str(data.get("departmentId", "")),
            date=str(data.get("date", "")),
            startTime=str(data.get("startTime", "")),
            endTime=str(data.get("endTime", "")),
            capacity=int(data.get("capacity", 0)),
            bookedCount=int(data.get("bookedCount", 0)),
        )


@dataclass
class Appointment:
    id: str
    scheduleId: str
    patientId: str
    doctorId: str
    status: str
    createdAt: str
    note: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Appointment":
        return cls(
            id=str(data.get("id", "")),
            scheduleId=str(data.get("scheduleId", "")),
            patientId=str(data.get("patientId", "")),
            doctorId=str(data.get("doctorId", "")),
            status=str(data.get("status", "")),
            createdAt=str(data.get("createdAt", "")),
            note=str(data.get("note", "")),
        )


@dataclass
class WaitlistEntry:
    id: str
    scheduleId: str
    patientId: str
    status: str
    position: int
    joinedAt: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "WaitlistEntry":
        return cls(
            id=str(data.get("id", "")),
            scheduleId=str(data.get("scheduleId", "")),
            patientId=str(data.get("patientId", "")),
            status=str(data.get("status", "")),
            position=int(data.get("position", 0)),
            joinedAt=str(data.get("joinedAt", "")),
        )


@dataclass
class Stats:
    bookedCount: int = 0
    cancelledCount: int = 0
    completedCount: int = 0
    waitingCount: int = 0
    scheduleCount: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Stats":
        return cls(
            bookedCount=int(data.get("bookedCount", 0)),
            cancelledCount=int(data.get("cancelledCount", 0)),
            completedCount=int(data.get("completedCount", 0)),
            waitingCount=int(data.get("waitingCount", 0)),
            scheduleCount=int(data.get("scheduleCount", 0)),
        )


@dataclass
class AuditLog:
    id: str
    action: str
    actorId: str
    actorRole: str
    targetId: str
    createdAt: str
    detail: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "AuditLog":
        return cls(
            id=str(data.get("id", "")),
            action=str(data.get("action", "")),
            actorId=str(data.get("actorId", "")),
            actorRole=str(data.get("actorRole", "")),
            targetId=str(data.get("targetId", "")),
            createdAt=str(data.get("createdAt", "")),
            detail=str(data.get("detail", "")),
        )


DEFAULT_USERS: list[dict] = [
    {"id": "admin1", "username": "admin1", "password": "admin1", "role": "admin",
     "name": "演示管理员", "departmentId": ""},
    *[{"id": f"u-patient-{i}", "username": f"patient{i}", "password": f"patient{i}",
       "role": "patient", "name": f"演示病人{i}", "departmentId": ""} for i in range(3, 11)],
    {"id": "u-patient-1", "username": "patient1", "password": "patient1", "role": "patient",
     "name": "病人甲", "departmentId": ""},
    {"id": "u-patient-2", "username": "patient2", "password": "pass123", "role": "patient",
     "name": "病人乙", "departmentId": ""},
    {"id": "d1", "username": "doctor1", "password": "doctor1", "role": "doctor",
     "name": "医生一", "departmentId": "dept1"},
    {"id": "d2", "username": "doctor2", "password": "pass123", "role": "doctor",
     "name": "医生二", "departmentId": "dept2"},
    {"id": "admin", "username": "admin", "password": "admin123", "role": "admin",
     "name": "管理员", "departmentId": ""},
]


def data_dir_path(data_dir: str | None = None) -> str:
    if data_dir:
        return data_dir
    return os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data")


def store_path(name: str, data_dir: str | None = None) -> str:
    return os.path.join(data_dir_path(data_dir), f"{name}.json")


def read_json(name: str, data_dir: str | None = None, default: Any = None) -> Any:
    path = store_path(name, data_dir)
    with _LOCK:
        if not os.path.exists(path):
            return default
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (ValueError, OSError):
            return default


def write_json(name: str, payload: Any, data_dir: str | None = None) -> None:
    """写临时文件 + 原子 rename，保证不产生半条记录。"""
    directory = data_dir_path(data_dir)
    path = store_path(name, data_dir)
    with _LOCK:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise


def load_users(data_dir: str | None = None) -> list[User]:
    raw = read_json("users", data_dir, None)
    if not raw:
        users = [User.from_dict(item) for item in DEFAULT_USERS]
        write_json("users", [u.to_dict() for u in users], data_dir)
        return users
    return [User.from_dict(item) for item in raw]


def save_users(users: list[User], data_dir: str | None = None) -> None:
    write_json("users", [u.to_dict() for u in users], data_dir)


def load_sessions(data_dir: str | None = None) -> list[Session]:
    raw = read_json("sessions", data_dir, []) or []
    return [Session.from_dict(item) for item in raw]


def save_sessions(sessions: list[Session], data_dir: str | None = None) -> None:
    write_json("sessions", [s.to_dict() for s in sessions], data_dir)


def validate_role(role: str) -> str:
    if role not in ROLES:
        raise AppError(400, "invalid_role", "角色非法")
    return role
