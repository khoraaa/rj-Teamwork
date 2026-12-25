"""M6 本地启动与运行入口 —— 数据模型与校验。

本模块只依赖 Python 标准库，提供：
- 持久化数据文件（data/*.json）对应的数据模型：Student / Classroom /
  TimetableEntry / Reservation；
- GET /api/health 的响应模型 HealthResponse；
- 与冻结契约一致的常量（数据文件名、教室编号集合、预约状态枚举）与
  字段级校验函数。

说明：模型使用普通类（而非 dataclass），以避免在非常规导入方式下
dataclasses 解析注解时的问题。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "DATA_FILE_NAMES",
    "STUDENTS_FILE",
    "CLASSROOMS_FILE",
    "TIMETABLE_FILE",
    "RESERVATIONS_FILE",
    "CLASSROOM_IDS",
    "BUILDING",
    "RESERVATION_STATUSES",
    "ALLOWED_STATUSES",
    "HEALTH_STATUS_OK",
    "DATE_PATTERN",
    "TIME_PATTERN",
    "CODE_PATTERN",
    "ValidationError",
    "HealthResponse",
    "Student",
    "Classroom",
    "TimetableEntry",
    "Reservation",
    "is_valid_date",
    "is_valid_time",
    "is_valid_code",
    "normalize_time",
    "parse_records",
    "optional_str",
]

# ---------------------------------------------------------------------------
# 冻结契约常量
# ---------------------------------------------------------------------------

STUDENTS_FILE = "students.json"
CLASSROOMS_FILE = "classrooms.json"
TIMETABLE_FILE = "timetable.json"
RESERVATIONS_FILE = "reservations.json"

#: 四个持久化数据文件（固定名称，禁止新增）
DATA_FILE_NAMES: Tuple[str, ...] = (
    STUDENTS_FILE,
    CLASSROOMS_FILE,
    TIMETABLE_FILE,
    RESERVATIONS_FILE,
)

#: 教室编号集合必须恰为 A-101 至 A-110（共 10 间）
CLASSROOM_IDS: Tuple[str, ...] = tuple(f"A-{n}" for n in range(101, 111))

#: 楼栋固定为 A
BUILDING = "A"

#: 预约状态枚举（冻结，禁止别名；本轮不产生 expired）
RESERVATION_STATUSES: Tuple[str, ...] = (
    "reserved",
    "checked_in",
    "canceled",
    "released",
    "expired",
)
ALLOWED_STATUSES = frozenset(RESERVATION_STATUSES)

#: 服务就绪时 /api/health 的 status 固定值
HEALTH_STATUS_OK = "ok"

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_PATTERN = re.compile(r"^\d{2}:\d{2}$")
CODE_PATTERN = re.compile(r"^\d{6}$")


class ValidationError(ValueError):
    """数据模型字段校验失败。"""


# ---------------------------------------------------------------------------
# 基础校验工具
# ---------------------------------------------------------------------------


def _days_in_month(year: int, month: int) -> int:
    if month == 2:
        leap = (year % 4 == 0 and year % 100 != 0) or year % 400 == 0
        return 29 if leap else 28
    if month in (4, 6, 9, 11):
        return 30
    return 31


def is_valid_date(value: Any) -> bool:
    """校验 YYYY-MM-DD 形式的日期字符串（含真实日历校验）。"""
    if not isinstance(value, str) or not DATE_PATTERN.match(value):
        return False
    year, month, day = (int(part) for part in value.split("-"))
    if not 1 <= month <= 12:
        return False
    return 1 <= day <= _days_in_month(year, month)


def is_valid_time(value: Any) -> bool:
    """校验 HH:MM 形式的时间字符串。"""
    if not isinstance(value, str) or not TIME_PATTERN.match(value):
        return False
    hour, minute = (int(part) for part in value.split(":"))
    return 0 <= hour <= 23 and 0 <= minute <= 59


def is_valid_code(value: Any) -> bool:
    """校验 6 位数字预约码。"""
    return isinstance(value, str) and bool(CODE_PATTERN.match(value))


def normalize_time(value: str) -> str:
    """把 HH:MM 或 HH:MM:SS 归一化为 HH:MM；非法输入抛 ValidationError。"""
    if not isinstance(value, str):
        raise ValidationError("时间必须为字符串")
    parts = value.split(":")
    if len(parts) == 3:
        value = f"{parts[0]}:{parts[1]}"
    if not is_valid_time(value):
        raise ValidationError(f"非法时间: {value!r}")
    return value


def _require_str(payload: Dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"字段 {key} 必须为非空字符串")
    return value


def optional_str(payload: Dict[str, Any], key: str) -> Optional[str]:
    """读取可选字符串字段；缺失或 None 返回 None。"""
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"字段 {key} 必须为字符串")
    return value


# ---------------------------------------------------------------------------
# 响应模型
# ---------------------------------------------------------------------------


class HealthResponse:
    """GET /api/health 的 JSON 响应体（键集合与实体字段集合完全一致）。"""

    def __init__(self, status: str = HEALTH_STATUS_OK) -> None:
        self.status = status

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"HealthResponse(status={self.status!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, HealthResponse):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def to_dict(self) -> Dict[str, Any]:
        return {"status": self.status}

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "HealthResponse":
        if not isinstance(payload, dict):
            raise ValidationError("HealthResponse 需要 JSON 对象")
        status = payload.get("status", HEALTH_STATUS_OK)
        if not isinstance(status, str) or not status:
            raise ValidationError("字段 status 必须为非空字符串")
        return cls(status=status)


# ---------------------------------------------------------------------------
# 持久化数据模型
# ---------------------------------------------------------------------------


class Student:
    """data/students.json 数组元素（白名单学生）。"""

    def __init__(self, studentId: str, name: str) -> None:
        self.studentId = studentId
        self.name = name

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"Student(studentId={self.studentId!r}, name={self.name!r})"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Student):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def to_dict(self) -> Dict[str, Any]:
        return {"studentId": self.studentId, "name": self.name}

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "Student":
        if not isinstance(payload, dict):
            raise ValidationError("Student 需要 JSON 对象")
        return cls(
            studentId=_require_str(payload, "studentId"),
            name=_require_str(payload, "name"),
        )


class Classroom:
    """data/classrooms.json 数组元素。"""

    def __init__(
        self,
        id: str,
        building: str = BUILDING,
        capacity: int = 40,
        multimedia: bool = False,
    ) -> None:
        self.id = id
        self.building = building
        self.capacity = capacity
        self.multimedia = multimedia

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"Classroom(id={self.id!r}, building={self.building!r}, "
            f"capacity={self.capacity!r}, multimedia={self.multimedia!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Classroom):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "building": self.building,
            "capacity": self.capacity,
            "multimedia": self.multimedia,
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "Classroom":
        if not isinstance(payload, dict):
            raise ValidationError("Classroom 需要 JSON 对象")
        room_id = _require_str(payload, "id")
        if room_id not in CLASSROOM_IDS:
            raise ValidationError(f"非法教室编号: {room_id!r}")
        building = payload.get("building", BUILDING)
        if not isinstance(building, str) or not building:
            raise ValidationError("字段 building 必须为非空字符串")
        capacity = payload.get("capacity")
        if isinstance(capacity, bool) or not isinstance(capacity, int):
            raise ValidationError("字段 capacity 必须为整数")
        if capacity <= 0:
            raise ValidationError("字段 capacity 必须为正整数")
        multimedia = payload.get("multimedia")
        if not isinstance(multimedia, bool):
            raise ValidationError("字段 multimedia 必须为布尔值")
        return cls(
            id=room_id,
            building=building,
            capacity=capacity,
            multimedia=multimedia,
        )


class TimetableEntry:
    """data/timetable.json 数组元素（排课占用）。"""

    def __init__(self, classroomId: str, date: str, start: str, end: str) -> None:
        self.classroomId = classroomId
        self.date = date
        self.start = start
        self.end = end

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"TimetableEntry(classroomId={self.classroomId!r}, date={self.date!r}, "
            f"start={self.start!r}, end={self.end!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, TimetableEntry):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "classroomId": self.classroomId,
            "date": self.date,
            "start": self.start,
            "end": self.end,
        }

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "TimetableEntry":
        if not isinstance(payload, dict):
            raise ValidationError("TimetableEntry 需要 JSON 对象")
        classroom_id = _require_str(payload, "classroomId")
        if classroom_id not in CLASSROOM_IDS:
            raise ValidationError(f"非法教室编号: {classroom_id!r}")
        date = _require_str(payload, "date")
        if not is_valid_date(date):
            raise ValidationError(f"非法日期: {date!r}")
        start = normalize_time(_require_str(payload, "start"))
        end = normalize_time(_require_str(payload, "end"))
        if start >= end:
            raise ValidationError("排课开始时间必须早于结束时间")
        return cls(classroomId=classroom_id, date=date, start=start, end=end)


class Reservation:
    """data/reservations.json 数组元素。"""

    def __init__(
        self,
        id: str,
        classroomId: str,
        studentId: str,
        date: str,
        start: str,
        end: str,
        code: str,
        status: str = "reserved",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.id = id
        self.classroomId = classroomId
        self.studentId = studentId
        self.date = date
        self.start = start
        self.end = end
        self.code = code
        self.status = status
        self.extra: Dict[str, Any] = dict(extra or {})

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return (
            f"Reservation(id={self.id!r}, classroomId={self.classroomId!r}, "
            f"studentId={self.studentId!r}, date={self.date!r}, "
            f"start={self.start!r}, end={self.end!r}, status={self.status!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Reservation):
            return NotImplemented
        return self.to_dict() == other.to_dict()

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "id": self.id,
            "classroomId": self.classroomId,
            "studentId": self.studentId,
            "date": self.date,
            "start": self.start,
            "end": self.end,
            "code": self.code,
            "status": self.status,
        }
        for key, value in self.extra.items():
            payload.setdefault(key, value)
        return payload

    @classmethod
    def from_dict(cls, payload: Dict[str, Any]) -> "Reservation":
        if not isinstance(payload, dict):
            raise ValidationError("Reservation 需要 JSON 对象")
        reservation_id = _require_str(payload, "id")
        classroom_id = _require_str(payload, "classroomId")
        if classroom_id not in CLASSROOM_IDS:
            raise ValidationError(f"非法教室编号: {classroom_id!r}")
        student_id = _require_str(payload, "studentId")
        date = _require_str(payload, "date")
        if not is_valid_date(date):
            raise ValidationError(f"非法日期: {date!r}")
        start = normalize_time(_require_str(payload, "start"))
        end = normalize_time(_require_str(payload, "end"))
        if start >= end:
            raise ValidationError("预约开始时间必须早于结束时间")
        code = _require_str(payload, "code")
        if not is_valid_code(code):
            raise ValidationError(f"非法预约码: {code!r}")
        status = payload.get("status", "reserved")
        if status not in ALLOWED_STATUSES:
            raise ValidationError(f"非法预约状态: {status!r}")
        known = {
            "id",
            "classroomId",
            "studentId",
            "date",
            "start",
            "end",
            "code",
            "status",
        }
        extra = {k: v for k, v in payload.items() if k not in known}
        return cls(
            id=reservation_id,
            classroomId=classroom_id,
            studentId=student_id,
            date=date,
            start=start,
            end=end,
            code=code,
            status=status,
            extra=extra,
        )


def parse_records(payload: Any, model: type, label: str) -> List[Any]:
    """把 JSON 数组解析为模型对象列表；结构非法时抛 ValidationError。"""
    if not isinstance(payload, list):
        raise ValidationError(f"{label} 顶层必须为 JSON 数组")
    records: List[Any] = []
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise ValidationError(f"{label}[{index}] 必须为 JSON 对象")
        records.append(model.from_dict(item))
    return records
