"""M3 预约与冲突检测：数据模型、常量与校验。

仅使用 Python 标准库。本模块不依赖任何第三方包，也不依赖应用层（src.app）。
"""

from __future__ import annotations

import re
from datetime import date as _date
from datetime import datetime, time as _time
from typing import Any

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 预约状态枚举（全局冻结，禁止别名）
RESERVATION_STATUSES: tuple[str, ...] = (
    "reserved",
    "checked_in",
    "canceled",
    "released",
    "expired",
)

#: 本轮 M3 创建预约时固定写入的状态
INITIAL_STATUS = "reserved"

#: 占用教室时段的预约状态（其余状态视为已释放时段）
BLOCKING_STATUSES: tuple[str, ...] = ("reserved", "checked_in")

#: 人数合法范围
MIN_HEADCOUNT = 1
MAX_HEADCOUNT = 50

#: 预约码长度
CODE_LENGTH = 6

#: 预约记录固定字段（顺序即响应字段顺序）
RESERVATION_FIELDS: tuple[str, ...] = (
    "id",
    "studentId",
    "classroomId",
    "date",
    "start",
    "end",
    "purpose",
    "headcount",
    "contact",
    "code",
    "status",
)

#: 固定教室编号集合（全局冻结）
CLASSROOM_IDS: tuple[str, ...] = (
    "A-101",
    "A-102",
    "A-103",
    "A-104",
    "A-105",
    "A-106",
    "A-107",
    "A-108",
    "A-109",
    "A-110",
)

#: 数据持久化文件（全局冻结）
STUDENTS_FILE = "students.json"
CLASSROOMS_FILE = "classrooms.json"
TIMETABLE_FILE = "timetable.json"
RESERVATIONS_FILE = "reservations.json"

#: 统一时间基准（全局约束）
TIME_BASELINE = "2030-05-20 09:50:00"
DEFAULT_NOW = datetime(2030, 5, 20, 9, 50, 0)

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_PATTERN = re.compile(r"^\d{2}:\d{2}$")
CONTACT_PATTERN = re.compile(r"^[0-9]{11}$")
CODE_PATTERN = re.compile(r"^[0-9]{6}$")


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class ReservationError(Exception):
    """M3 预约相关异常基类。"""

    status_code = 400

    def __init__(self, message: str = "预约请求非法") -> None:
        super().__init__(message)
        self.message = message or "预约请求非法"

    def __str__(self) -> str:  # pragma: no cover - 简单委托
        return self.message


class ReservationValidationError(ReservationError):
    """参数非法（HTTP 400）。"""

    status_code = 400

    def __init__(self, message: str = "预约参数非法") -> None:
        super().__init__(message)


class ReservationConflictError(ReservationError):
    """时段冲突（HTTP 409）。"""

    status_code = 409

    def __init__(self, message: str = "该时段已被占用") -> None:
        super().__init__(message)


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


class Reservation:
    """预约记录（普通类，避免 dataclass 在非常规导入方式下的解析问题）。"""

    def __init__(
        self,
        id: str,
        studentId: str,
        classroomId: str,
        date: str,
        start: str,
        end: str,
        purpose: str,
        headcount: int,
        contact: str,
        code: str,
        status: str = INITIAL_STATUS,
        extra: dict[str, Any] | None = None,
    ) -> None:
        self.id = id
        self.studentId = studentId
        self.classroomId = classroomId
        self.date = date
        self.start = start
        self.end = end
        self.purpose = purpose
        self.headcount = headcount
        self.contact = contact
        self.code = code
        self.status = status
        self.extra: dict[str, Any] = dict(extra or {})

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"Reservation(id={self.id!r}, studentId={self.studentId!r}, "
            f"classroomId={self.classroomId!r}, date={self.date!r}, "
            f"start={self.start!r}, end={self.end!r}, status={self.status!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Reservation):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "studentId": self.studentId,
            "classroomId": self.classroomId,
            "date": self.date,
            "start": self.start,
            "end": self.end,
            "purpose": self.purpose,
            "headcount": self.headcount,
            "contact": self.contact,
            "code": self.code,
            "status": self.status,
        }
        for key, value in self.extra.items():
            if key not in data:
                data[key] = value
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Reservation":
        known = set(RESERVATION_FIELDS)
        extra = {k: v for k, v in raw.items() if k not in known}
        return cls(
            id=str(raw.get("id", "")),
            studentId=str(raw.get("studentId", "")),
            classroomId=str(raw.get("classroomId", "")),
            date=str(raw.get("date", "")),
            start=str(raw.get("start", "")),
            end=str(raw.get("end", "")),
            purpose=str(raw.get("purpose", "")),
            headcount=_coerce_int(raw.get("headcount", 0)),
            contact=str(raw.get("contact", "")),
            code=str(raw.get("code", "")),
            status=str(raw.get("status", INITIAL_STATUS)),
            extra=extra,
        )


# ---------------------------------------------------------------------------
# 基础解析/校验工具
# ---------------------------------------------------------------------------


def _coerce_int(value: Any) -> int:
    if isinstance(value, bool):
        return -1
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        try:
            return int(value.strip())
        except ValueError:
            return -1
    return -1


def parse_date(value: Any, field_name: str = "date") -> _date:
    """解析 YYYY-MM-DD 日期，非法抛 ReservationValidationError。"""
    if not isinstance(value, str) or not DATE_PATTERN.match(value.strip()):
        raise ReservationValidationError(f"{field_name} 必须为 YYYY-MM-DD 格式")
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ReservationValidationError(f"{field_name} 不是合法日期") from exc


def parse_time(value: Any, field_name: str = "start") -> _time:
    """解析 HH:MM 时间，非法抛 ReservationValidationError。"""
    if not isinstance(value, str) or not TIME_PATTERN.match(value.strip()):
        raise ReservationValidationError(f"{field_name} 必须为 HH:MM 格式")
    try:
        return datetime.strptime(value.strip(), "%H:%M").time()
    except ValueError as exc:
        raise ReservationValidationError(f"{field_name} 不是合法时间") from exc


def parse_hour(value: Any, field_name: str = "start") -> int:
    """解析整点小时（0-23），非整点抛 ReservationValidationError。"""
    parsed = parse_time(value, field_name)
    if parsed.minute != 0 or parsed.second != 0:
        raise ReservationValidationError(f"{field_name} 必须为整点")
    return parsed.hour


def time_to_minutes(value: str) -> int:
    """把 HH:MM 转成分钟数，用于区间比较。"""
    parsed = parse_time(value)
    return parsed.hour * 60 + parsed.minute


def intervals_overlap(start_a: str, end_a: str, start_b: str, end_b: str) -> bool:
    """半开区间 [start, end) 是否重叠。"""
    a_start, a_end = time_to_minutes(start_a), time_to_minutes(end_a)
    b_start, b_end = time_to_minutes(start_b), time_to_minutes(end_b)
    return a_start < b_end and b_start < a_end


def normalize_now(now: datetime | None) -> datetime:
    """归一化时间基准；None 时使用统一时间基准 T。"""
    if now is None:
        return DEFAULT_NOW
    if isinstance(now, datetime):
        return now
    if isinstance(now, str):
        text = now.strip().replace("T", " ")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
    raise ReservationValidationError("now 必须为 datetime")


def validate_classroom_id(classroom_id: Any) -> str:
    """校验教室编号格式（存在性由 service 层结合 classrooms.json 校验）。"""
    if not isinstance(classroom_id, str) or not classroom_id.strip():
        raise ReservationValidationError("classroomId 不能为空")
    return classroom_id.strip()


def validate_purpose(purpose: Any) -> str:
    if not isinstance(purpose, str) or not purpose.strip():
        raise ReservationValidationError("purpose 不能为空")
    return purpose.strip()


def validate_headcount(headcount: Any) -> int:
    value = _coerce_int(headcount)
    if value < MIN_HEADCOUNT or value > MAX_HEADCOUNT:
        raise ReservationValidationError(
            f"headcount 必须为 {MIN_HEADCOUNT}-{MAX_HEADCOUNT} 的整数"
        )
    return value


def validate_contact(contact: Any) -> str:
    if not isinstance(contact, str) or not CONTACT_PATTERN.match(contact.strip()):
        raise ReservationValidationError("contact 必须为 11 位数字")
    return contact.strip()


def validate_date_not_past(date_value: Any, now: datetime | None = None) -> str:
    parsed = parse_date(date_value, "date")
    current = normalize_now(now)
    if parsed < current.date():
        raise ReservationValidationError("date 不能早于当天")
    return parsed.isoformat()


def validate_time_range(start: Any, end: Any) -> tuple[str, str]:
    start_hour = parse_hour(start, "start")
    end_hour = parse_hour(end, "end")
    if start_hour >= end_hour:
        raise ReservationValidationError("start 必须早于 end")
    return f"{start_hour:02d}:00", f"{end_hour:02d}:00"


def validate_reservation_payload(
    payload: Any, *, now: datetime | None = None
) -> dict[str, Any]:
    """校验预约请求体，返回归一化后的字段字典。

    校验项：必填字段、类型、教室编号格式、日期格式与不早于当天、
    整点时间与 start < end、purpose 非空白、headcount 1-50、contact 11 位数字。
    教室是否存在由 service 层结合 classrooms.json 校验。
    """
    if not isinstance(payload, dict):
        raise ReservationValidationError("请求体必须为 JSON 对象")

    classroom_id = validate_classroom_id(payload.get("classroomId"))
    date_value = validate_date_not_past(payload.get("date"), now)
    start, end = validate_time_range(payload.get("start"), payload.get("end"))
    purpose = validate_purpose(payload.get("purpose"))
    headcount = validate_headcount(payload.get("headcount"))
    contact = validate_contact(payload.get("contact"))

    return {
        "classroomId": classroom_id,
        "date": date_value,
        "start": start,
        "end": end,
        "purpose": purpose,
        "headcount": headcount,
        "contact": contact,
    }


def is_valid_code(code: Any) -> bool:
    return isinstance(code, str) and bool(CODE_PATTERN.match(code))


def is_blocking_status(status: Any) -> bool:
    return isinstance(status, str) and status in BLOCKING_STATUSES


__all__ = [
    "RESERVATION_STATUSES",
    "INITIAL_STATUS",
    "BLOCKING_STATUSES",
    "MIN_HEADCOUNT",
    "MAX_HEADCOUNT",
    "CODE_LENGTH",
    "RESERVATION_FIELDS",
    "CLASSROOM_IDS",
    "STUDENTS_FILE",
    "CLASSROOMS_FILE",
    "TIMETABLE_FILE",
    "RESERVATIONS_FILE",
    "TIME_BASELINE",
    "DEFAULT_NOW",
    "DATE_PATTERN",
    "TIME_PATTERN",
    "CONTACT_PATTERN",
    "CODE_PATTERN",
    "ReservationError",
    "ReservationValidationError",
    "ReservationConflictError",
    "Reservation",
    "parse_date",
    "parse_time",
    "parse_hour",
    "time_to_minutes",
    "intervals_overlap",
    "normalize_now",
    "validate_classroom_id",
    "validate_purpose",
    "validate_headcount",
    "validate_contact",
    "validate_date_not_past",
    "validate_time_range",
    "validate_reservation_payload",
    "is_valid_code",
    "is_blocking_status",
]
