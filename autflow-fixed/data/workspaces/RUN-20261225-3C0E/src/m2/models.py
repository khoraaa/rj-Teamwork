"""M2 空教室查询：数据模型与参数校验。

仅使用 Python 标准库，不依赖第三方包。
"""

from __future__ import annotations

import datetime as _dt
import re

__all__ = [
    "Classroom",
    "ClassroomsQueryError",
    "OPEN_TIME",
    "CLOSE_TIME",
    "DATE_PATTERN",
    "TIME_PATTERN",
    "parse_date",
    "parse_time",
    "parse_min_capacity",
    "parse_multimedia",
    "validate_window",
    "overlaps",
]

# 查询时段允许范围（整点，含端点）
OPEN_TIME = "08:00"
CLOSE_TIME = "22:00"

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_PATTERN = re.compile(r"^\d{2}:\d{2}$")


class ClassroomsQueryError(ValueError):
    """空教室查询参数非法时抛出的异常。

    接口层捕获后应返回 HTTP 400 且响应体包含非空 ``error`` 字段。
    """

    def __init__(self, message: str) -> None:
        text = str(message).strip() or "invalid classroom query parameter"
        super().__init__(text)
        self.message = text

    def __str__(self) -> str:  # pragma: no cover - 简单转发
        return self.message


class Classroom:
    """教室实体，字段集合恰为 id / capacity / multimedia。"""

    __slots__ = ("id", "capacity", "multimedia")

    def __init__(self, id: str, capacity: int, multimedia: bool) -> None:
        self.id = id
        self.capacity = capacity
        self.multimedia = multimedia

    def __repr__(self) -> str:
        return (
            f"Classroom(id={self.id!r}, capacity={self.capacity!r}, "
            f"multimedia={self.multimedia!r})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Classroom):
            return NotImplemented
        return (
            self.id == other.id
            and self.capacity == other.capacity
            and self.multimedia == other.multimedia
        )

    def __hash__(self) -> int:
        return hash((self.id, self.capacity, self.multimedia))

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "capacity": self.capacity,
            "multimedia": self.multimedia,
        }

    @classmethod
    def from_dict(cls, raw: object) -> "Classroom":
        if not isinstance(raw, dict):
            raise ClassroomsQueryError("classroom record must be an object")
        room_id = raw.get("id")
        if not isinstance(room_id, str) or not room_id.strip():
            raise ClassroomsQueryError("classroom record missing id")
        capacity = raw.get("capacity")
        if isinstance(capacity, bool) or not isinstance(capacity, int):
            raise ClassroomsQueryError(f"classroom {room_id} capacity must be an integer")
        multimedia = raw.get("multimedia")
        if not isinstance(multimedia, bool):
            raise ClassroomsQueryError(f"classroom {room_id} multimedia must be a boolean")
        return cls(id=room_id.strip(), capacity=capacity, multimedia=multimedia)


def parse_date(value: object, field: str = "date") -> str:
    """校验并返回 YYYY-MM-DD 日期字符串。"""
    if not isinstance(value, str) or not value.strip():
        raise ClassroomsQueryError(f"{field} is required and must be a YYYY-MM-DD string")
    text = value.strip()
    if not DATE_PATTERN.match(text):
        raise ClassroomsQueryError(f"{field} must use YYYY-MM-DD format, got {text!r}")
    try:
        _dt.date.fromisoformat(text)
    except ValueError as exc:
        raise ClassroomsQueryError(f"{field} is not a valid calendar date: {text!r}") from exc
    return text


def parse_time(value: object, field: str = "time") -> str:
    """校验并返回整点 HH:MM 时间字符串（分钟必须为 00）。"""
    if not isinstance(value, str) or not value.strip():
        raise ClassroomsQueryError(f"{field} is required and must be a HH:MM string")
    text = value.strip()
    if not TIME_PATTERN.match(text):
        raise ClassroomsQueryError(f"{field} must use HH:MM format, got {text!r}")
    hour_text, minute_text = text.split(":")
    hour, minute = int(hour_text), int(minute_text)
    if hour > 23 or minute > 59:
        raise ClassroomsQueryError(f"{field} is not a valid time: {text!r}")
    if minute != 0:
        raise ClassroomsQueryError(f"{field} must be on the hour (minutes must be 00), got {text!r}")
    return f"{hour:02d}:00"


def parse_min_capacity(value: object) -> int:
    """校验 minCapacity：必须是非负整数。"""
    if isinstance(value, bool):
        raise ClassroomsQueryError("minCapacity must be an integer")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ClassroomsQueryError("minCapacity must be an integer")
        if not re.fullmatch(r"[+-]?\d+", text):
            raise ClassroomsQueryError(f"minCapacity must be an integer, got {text!r}")
        number = int(text)
    else:
        raise ClassroomsQueryError("minCapacity must be an integer")
    if number < 0:
        raise ClassroomsQueryError("minCapacity must be greater than or equal to 0")
    return number


def parse_multimedia(value: object) -> bool:
    """校验 multimedia：仅接受 true / false（布尔或对应字符串）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text == "true":
            return True
        if text == "false":
            return False
        raise ClassroomsQueryError(f"multimedia must be true or false, got {value!r}")
    raise ClassroomsQueryError("multimedia must be true or false")


def validate_window(start: str, end: str) -> tuple[str, str]:
    """校验查询时段：整点、位于 08:00–22:00 且 start < end。"""
    start_text = parse_time(start, "start")
    end_text = parse_time(end, "end")
    if start_text < OPEN_TIME or start_text > CLOSE_TIME:
        raise ClassroomsQueryError(
            f"start must be within {OPEN_TIME}-{CLOSE_TIME}, got {start_text}"
        )
    if end_text < OPEN_TIME or end_text > CLOSE_TIME:
        raise ClassroomsQueryError(
            f"end must be within {OPEN_TIME}-{CLOSE_TIME}, got {end_text}"
        )
    if start_text >= end_text:
        raise ClassroomsQueryError(
            f"start must be earlier than end, got start={start_text} end={end_text}"
        )
    return start_text, end_text


def overlaps(a_start: str, a_end: str, b_start: str, b_end: str) -> bool:
    """判断两个 [start, end) 区间是否重叠。"""
    return a_start < b_end and b_start < a_end
