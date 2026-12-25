"""M4 我的预约与取消：数据模型、异常与校验工具。

仅使用 Python 标准库。本模块不依赖任何第三方包，也不依赖应用层。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

# ---------------------------------------------------------------- 常量

RESERVATIONS_FILE = "reservations.json"

STATUS_RESERVED = "reserved"
STATUS_CHECKED_IN = "checked_in"
STATUS_CANCELED = "canceled"
STATUS_RELEASED = "released"
STATUS_EXPIRED = "expired"

ALLOWED_STATUSES = (
    STATUS_RESERVED,
    STATUS_CHECKED_IN,
    STATUS_CANCELED,
    STATUS_RELEASED,
    STATUS_EXPIRED,
)

#: 签到窗口长度（分钟）：start 之后 15 分钟内可签到，超时自动释放。
CHECKIN_WINDOW_MINUTES = 15

#: 统一时间基准（全局约束）：T = 2030-05-20 09:50:00。
DEFAULT_NOW = "2030-05-20T09:50:00"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^\d{2}:\d{2}$")

#: Reservation 的完整字段集合（顺序即响应字段顺序）。
RESERVATION_FIELDS = (
    "id",
    "studentId",
    "classroomId",
    "date",
    "start",
    "end",
    "status",
    "code",
    "createdAt",
    "checkedInAt",
    "canceledAt",
    "releasedAt",
)


# ---------------------------------------------------------------- 异常


class M4Error(Exception):
    """M4 业务异常基类，携带 HTTP 状态码与错误说明。"""

    status_code = 400

    def __init__(self, message: str = "请求无法处理") -> None:
        super().__init__(message)
        self.message = message or "请求无法处理"

    def to_dict(self) -> dict:
        return {"error": self.message}


class AuthRequiredError(M4Error):
    """未登录或会话无效 -> 401。"""

    status_code = 401

    def __init__(self, message: str = "未登录或会话无效") -> None:
        super().__init__(message)


class ForbiddenError(M4Error):
    """非本人操作 -> 403。"""

    status_code = 403

    def __init__(self, message: str = "无权访问该预约") -> None:
        super().__init__(message)


class NotFoundError(M4Error):
    """预约不存在 -> 404。"""

    status_code = 404

    def __init__(self, message: str = "预约不存在") -> None:
        super().__init__(message)


class ConflictError(M4Error):
    """状态冲突（已开始/已签到/已释放/重复取消）-> 409。"""

    status_code = 409

    def __init__(self, message: str = "预约状态不允许该操作") -> None:
        super().__init__(message)


class ValidationError(M4Error):
    """参数非法 -> 400。"""

    status_code = 400

    def __init__(self, message: str = "参数非法") -> None:
        super().__init__(message)


# ---------------------------------------------------------------- 时间工具


def parse_now(now: str | None = None) -> datetime:
    """解析当前时间；缺省读取 APP_NOW 环境变量，再缺省使用统一基准 T。"""
    raw = now
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = os.environ.get("APP_NOW") or DEFAULT_NOW
    text = str(raw).strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:  # pragma: no cover - 防御性分支
        raise ValidationError(f"时间格式非法: {raw!r}") from exc
    return parsed.replace(tzinfo=None, microsecond=0)


def format_now(moment: datetime) -> str:
    """把 datetime 序列化为 ISO 字符串（秒精度）。"""
    return moment.replace(microsecond=0).isoformat()


def parse_date(value: str) -> datetime:
    """解析 YYYY-MM-DD 日期。"""
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise ValidationError(f"日期格式非法: {value!r}")
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise ValidationError(f"日期非法: {value!r}") from exc


def parse_time(value: str) -> tuple[int, int]:
    """解析 HH:MM 时间，返回 (hour, minute)。"""
    if not isinstance(value, str) or not TIME_RE.match(value):
        raise ValidationError(f"时间格式非法: {value!r}")
    hour, minute = int(value[:2]), int(value[3:])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValidationError(f"时间非法: {value!r}")
    return hour, minute


def slot_start(date: str, start: str) -> datetime:
    """把 date + start 组合成 datetime。"""
    day = parse_date(date)
    hour, minute = parse_time(start)
    return day.replace(hour=hour, minute=minute)


def slot_end(date: str, end: str) -> datetime:
    """把 date + end 组合成 datetime。"""
    day = parse_date(date)
    hour, minute = parse_time(end)
    return day.replace(hour=hour, minute=minute)


def checkin_deadline(date: str, start: str) -> datetime:
    """签到截止时间 = start + 15 分钟。"""
    return slot_start(date, start) + timedelta(minutes=CHECKIN_WINDOW_MINUTES)


# ---------------------------------------------------------------- 数据模型


@dataclass
class Reservation:
    """一条预约记录，字段集合与 data/reservations.json 中单条对象一致。"""

    id: str
    studentId: str
    classroomId: str
    date: str
    start: str
    end: str
    status: str = STATUS_RESERVED
    code: str = ""
    createdAt: str = ""
    checkedInAt: str | None = None
    canceledAt: str | None = None
    releasedAt: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    # -- 构造与序列化 -------------------------------------------------

    @classmethod
    def from_dict(cls, raw: dict) -> "Reservation":
        """从 JSON 字典构造 Reservation，保留未知字段以免丢数据。"""
        if not isinstance(raw, dict):
            raise ValidationError("预约记录格式非法")
        known = set(RESERVATION_FIELDS)
        extra = {k: v for k, v in raw.items() if k not in known}
        return cls(
            id=str(raw.get("id", "")),
            studentId=str(raw.get("studentId", "")),
            classroomId=str(raw.get("classroomId", "")),
            date=str(raw.get("date", "")),
            start=str(raw.get("start", "")),
            end=str(raw.get("end", "")),
            status=str(raw.get("status", STATUS_RESERVED)),
            code=str(raw.get("code", "")),
            createdAt=str(raw.get("createdAt", "") or ""),
            checkedInAt=raw.get("checkedInAt"),
            canceledAt=raw.get("canceledAt"),
            releasedAt=raw.get("releasedAt"),
            extra=extra,
        )

    def to_dict(self) -> dict:
        """序列化为响应/持久化字典，字段顺序固定。"""
        data: dict[str, Any] = {
            "id": self.id,
            "studentId": self.studentId,
            "classroomId": self.classroomId,
            "date": self.date,
            "start": self.start,
            "end": self.end,
            "status": self.status,
            "code": self.code,
            "createdAt": self.createdAt,
            "checkedInAt": self.checkedInAt,
            "canceledAt": self.canceledAt,
            "releasedAt": self.releasedAt,
        }
        for key, value in self.extra.items():
            data.setdefault(key, value)
        return data

    # -- 领域判断 -----------------------------------------------------

    @property
    def start_at(self) -> datetime:
        return slot_start(self.date, self.start)

    @property
    def end_at(self) -> datetime:
        return slot_end(self.date, self.end)

    @property
    def deadline_at(self) -> datetime:
        return checkin_deadline(self.date, self.start)

    def is_owner(self, student_id: str) -> bool:
        return bool(student_id) and self.studentId == student_id

    def is_reserved(self) -> bool:
        return self.status == STATUS_RESERVED

    def has_started(self, moment: datetime) -> bool:
        """当前时间是否已到达/超过预约开始时间。"""
        return moment >= self.start_at

    def is_overdue(self, moment: datetime) -> bool:
        """reserved 且已超过签到窗口 -> 应被惰性释放。"""
        return self.status == STATUS_RESERVED and moment >= self.deadline_at

    def apply_lazy_release(self, moment: datetime) -> bool:
        """惰性释放：reserved 且超时未签到则置为 released，返回是否发生变更。"""
        if not self.is_overdue(moment):
            return False
        self.status = STATUS_RELEASED
        self.releasedAt = format_now(moment)
        return True

    def cancel(self, moment: datetime) -> None:
        """把预约置为 canceled（调用方需先完成状态校验）。"""
        self.status = STATUS_CANCELED
        self.canceledAt = format_now(moment)

    def validate(self) -> None:
        """校验记录自身字段合法性。"""
        if not self.id:
            raise ValidationError("预约 id 不能为空")
        if not self.studentId:
            raise ValidationError("预约 studentId 不能为空")
        if not self.classroomId:
            raise ValidationError("预约 classroomId 不能为空")
        parse_date(self.date)
        start_at = slot_start(self.date, self.start)
        end_at = slot_end(self.date, self.end)
        if end_at <= start_at:
            raise ValidationError("预约结束时间必须晚于开始时间")
        if self.status not in ALLOWED_STATUSES:
            raise ValidationError(f"预约状态非法: {self.status!r}")


# ---------------------------------------------------------------- 持久化


def reservations_path(data_dir: str = "data") -> str:
    """返回 data/reservations.json 的绝对/相对路径。"""
    return os.path.join(data_dir or "data", RESERVATIONS_FILE)


def load_reservations(data_dir: str = "data") -> list[Reservation]:
    """读取 data/reservations.json；文件不存在时返回空列表。"""
    path = reservations_path(data_dir)
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as handle:
        content = handle.read().strip()
    if not content:
        return []
    try:
        raw = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"预约数据文件解析失败: {exc}") from exc
    if isinstance(raw, dict):
        raw = raw.get("reservations", [])
    if not isinstance(raw, list):
        raise ValidationError("预约数据文件格式非法")
    return [Reservation.from_dict(item) for item in raw]


def save_reservations(reservations: list[Reservation], data_dir: str = "data") -> None:
    """原子写回 data/reservations.json。"""
    path = reservations_path(data_dir)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    payload = [item.to_dict() for item in reservations]
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    os.replace(tmp_path, path)


def find_reservation(reservations: list[Reservation], reservation_id: str) -> Reservation | None:
    """按 id 查找预约记录。"""
    if not reservation_id:
        return None
    for item in reservations:
        if item.id == reservation_id:
            return item
    return None
