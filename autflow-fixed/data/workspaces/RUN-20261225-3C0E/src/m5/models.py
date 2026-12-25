"""M5 到场签到与自动释放：数据模型、常量与校验工具。

本模块只依赖 Python 标准库，可被 service 层与独立测试直接导入。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Mapping

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 预约状态枚举（全局冻结，禁止别名）
STATUS_RESERVED = "reserved"
STATUS_CHECKED_IN = "checked_in"
STATUS_CANCELED = "canceled"
STATUS_RELEASED = "released"
STATUS_EXPIRED = "expired"

ALLOWED_STATUSES: tuple[str, ...] = (
    STATUS_RESERVED,
    STATUS_CHECKED_IN,
    STATUS_CANCELED,
    STATUS_RELEASED,
    STATUS_EXPIRED,
)

#: 本轮流程允许产生的状态（不含 expired）
ACTIVE_STATUSES: tuple[str, ...] = (
    STATUS_RESERVED,
    STATUS_CHECKED_IN,
    STATUS_CANCELED,
    STATUS_RELEASED,
)

#: 签到窗口：预约开始前 15 分钟 ~ 预约开始后 15 分钟（左闭右开）
CHECKIN_WINDOW_MINUTES = 15

#: 预约码长度
CODE_LENGTH = 6

#: 统一时间基准 T=2030-05-20 09:50:00
TIME_BASE = "2030-05-20 09:50:00"

#: 持久化文件名
RESERVATIONS_FILE = "reservations.json"

#: 预约记录字段（顺序即响应键顺序）
RESERVATION_FIELDS: tuple[str, ...] = (
    "id",
    "studentId",
    "classroomId",
    "date",
    "start",
    "end",
    "status",
    "code",
    "createdAt",
)

_CODE_RE = re.compile(r"^\d{6}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}$")

# ---------------------------------------------------------------------------
# 时间解析
# ---------------------------------------------------------------------------


def _env_now() -> datetime | None:
    """读取 APP_NOW 环境变量（统一时间基准注入点），未设置或非法返回 None。"""
    raw = os.environ.get("APP_NOW")
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1]
    text = text.replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def parse_now(now: datetime | str | None = None) -> datetime:
    """把 now 归一化为 datetime；None 时优先取 APP_NOW，否则取当前系统时间。"""
    if now is None:
        env_moment = _env_now()
        if env_moment is not None:
            return env_moment
        return datetime.now()
    if isinstance(now, datetime):
        return now
    if isinstance(now, str):
        text = now.strip()
        if not text:
            env_moment = _env_now()
            if env_moment is not None:
                return env_moment
            return datetime.now()
        if text.endswith("Z"):
            text = text[:-1]
        text = text.replace("T", " ")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue
        try:
            return datetime.fromisoformat(text)
        except ValueError as exc:  # pragma: no cover - 防御性分支
            raise ValueError(f"invalid now value: {now!r}") from exc
    raise ValueError(f"invalid now value: {now!r}")


def parse_date(value: Any) -> str:
    """校验 YYYY-MM-DD 日期字符串，返回原值；非法抛 ValueError。"""
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise ValueError(f"invalid date: {value!r}")
    text = value.strip()
    datetime.strptime(text, "%Y-%m-%d")
    return text


def parse_time(value: Any) -> str:
    """校验 HH:MM 时间字符串，返回原值；非法抛 ValueError。"""
    if not isinstance(value, str) or not _TIME_RE.match(value.strip()):
        raise ValueError(f"invalid time: {value!r}")
    text = value.strip()
    datetime.strptime(text, "%H:%M")
    return text


def reservation_start(record: Mapping[str, Any]) -> datetime:
    """把预约记录的 date + start 组合成 datetime。"""
    date_text = parse_date(record.get("date"))
    start_text = parse_time(record.get("start"))
    return datetime.strptime(f"{date_text} {start_text}", "%Y-%m-%d %H:%M")


def reservation_end(record: Mapping[str, Any]) -> datetime:
    """把预约记录的 date + end 组合成 datetime。"""
    date_text = parse_date(record.get("date"))
    end_text = parse_time(record.get("end"))
    return datetime.strptime(f"{date_text} {end_text}", "%Y-%m-%d %H:%M")


def checkin_window(record: Mapping[str, Any]) -> tuple[datetime, datetime]:
    """返回签到窗口 [开始-15min, 开始+15min)。"""
    start = reservation_start(record)
    delta = timedelta(minutes=CHECKIN_WINDOW_MINUTES)
    return start - delta, start + delta


def in_checkin_window(record: Mapping[str, Any], now: datetime | str | None = None) -> bool:
    """当前时间是否落在签到窗口内（左闭右开）。"""
    moment = parse_now(now)
    window_start, window_end = checkin_window(record)
    return window_start <= moment < window_end


def is_release_due(record: Mapping[str, Any], now: datetime | str | None = None) -> bool:
    """reserved 记录是否已超过签到窗口仍未签到（应被自动释放）。"""
    if record.get("status") != STATUS_RESERVED:
        return False
    moment = parse_now(now)
    _, window_end = checkin_window(record)
    return moment >= window_end


# ---------------------------------------------------------------------------
# 预约码校验
# ---------------------------------------------------------------------------


def is_valid_code_format(code: Any) -> bool:
    """预约码格式是否为 6 位数字字符串。"""
    return isinstance(code, str) and bool(_CODE_RE.match(code))


def code_matches(record: Mapping[str, Any], code: Any) -> bool:
    """预约码是否与记录一致（格式非法一律视为不匹配）。"""
    if not is_valid_code_format(code):
        return False
    expected = record.get("code")
    return isinstance(expected, str) and code == expected


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class Reservation:
    """预约记录（data/reservations.json 元素与签到 200 响应体）。"""

    id: str
    studentId: str
    classroomId: str
    date: str
    start: str
    end: str
    status: str = STATUS_RESERVED
    code: str = ""
    createdAt: str = ""
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    # -- 构造 / 序列化 ----------------------------------------------------
    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "Reservation":
        """从 JSON 字典构造；未知字段保留在 extra 中，避免丢数据。"""
        if not isinstance(raw, Mapping):
            raise ValueError("reservation record must be a mapping")
        known = {key: raw.get(key) for key in RESERVATION_FIELDS}
        extra = {k: v for k, v in raw.items() if k not in RESERVATION_FIELDS}
        return cls(
            id=str(known["id"]) if known["id"] is not None else "",
            studentId=str(known["studentId"]) if known["studentId"] is not None else "",
            classroomId=str(known["classroomId"]) if known["classroomId"] is not None else "",
            date=str(known["date"]) if known["date"] is not None else "",
            start=str(known["start"]) if known["start"] is not None else "",
            end=str(known["end"]) if known["end"] is not None else "",
            status=str(known["status"]) if known["status"] is not None else STATUS_RESERVED,
            code=str(known["code"]) if known["code"] is not None else "",
            createdAt=str(known["createdAt"]) if known["createdAt"] is not None else "",
            extra=extra,
        )

    def to_dict(self) -> dict[str, Any]:
        """序列化为 JSON 字典，键集合与 RESERVATION_FIELDS 完全一致。"""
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
        }
        for key, value in self.extra.items():
            if key not in data:
                data[key] = value
        return data

    # -- 状态迁移 --------------------------------------------------------
    @property
    def is_reserved(self) -> bool:
        return self.status == STATUS_RESERVED

    def mark_checked_in(self) -> "Reservation":
        """reserved -> checked_in；非 reserved 抛 ValueError。"""
        if not self.is_reserved:
            raise ValueError("reservation not reserved")
        self.status = STATUS_CHECKED_IN
        return self

    def mark_released(self) -> "Reservation":
        """reserved -> released；非 reserved 抛 ValueError。"""
        if not self.is_reserved:
            raise ValueError("reservation not reserved")
        self.status = STATUS_RELEASED
        return self

    # -- 时间辅助 --------------------------------------------------------
    def start_at(self) -> datetime:
        return reservation_start(self.to_dict())

    def end_at(self) -> datetime:
        return reservation_end(self.to_dict())

    def window(self) -> tuple[datetime, datetime]:
        return checkin_window(self.to_dict())

    def in_window(self, now: datetime | str | None = None) -> bool:
        return in_checkin_window(self.to_dict(), now)

    def release_due(self, now: datetime | str | None = None) -> bool:
        return is_release_due(self.to_dict(), now)

    def code_matches(self, code: Any) -> bool:
        return code_matches(self.to_dict(), code)


# ---------------------------------------------------------------------------
# 响应模型
# ---------------------------------------------------------------------------


@dataclass
class ReleaseExpiredResponse:
    """POST /api/maintenance/release-expired 的 200 响应体。"""

    released: int = 0

    def to_dict(self) -> dict[str, int]:
        return {"released": int(self.released)}


# ---------------------------------------------------------------------------
# 错误响应辅助
# ---------------------------------------------------------------------------


def error_body(message: str) -> dict[str, str]:
    """统一错误响应外壳：{"error": "..."}。"""
    return {"error": message}


def unauthorized() -> tuple[int, dict]:
    return 401, error_body("unauthorized")


def not_found() -> tuple[int, dict]:
    return 404, error_body("reservation not found")


def forbidden() -> tuple[int, dict]:
    return 403, error_body("forbidden")


def not_reserved() -> tuple[int, dict]:
    return 409, error_body("reservation not reserved")


def invalid_code() -> tuple[int, dict]:
    return 400, error_body("invalid code")


def not_in_window() -> tuple[int, dict]:
    return 409, error_body("not in checkin window")


# ---------------------------------------------------------------------------
# 记录集合辅助
# ---------------------------------------------------------------------------


def normalize_records(raw: Any) -> list[dict[str, Any]]:
    """把 reservations.json 的原始内容归一化为记录字典列表。"""
    if isinstance(raw, Mapping):
        items: Iterable[Any] = raw.get("reservations") or []
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    records: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, Mapping):
            records.append(Reservation.from_dict(item).to_dict())
    return records


def find_record(records: Iterable[Mapping[str, Any]], reservation_id: str) -> dict[str, Any] | None:
    """按 id 查找记录，找不到返回 None。"""
    if not isinstance(reservation_id, str) or not reservation_id:
        return None
    for record in records:
        if isinstance(record, Mapping) and record.get("id") == reservation_id:
            return dict(record)
    return None


def statuses_of(records: Iterable[Mapping[str, Any]]) -> set[str]:
    """收集记录集合中出现的所有 status 取值。"""
    return {str(r.get("status")) for r in records if isinstance(r, Mapping)}
