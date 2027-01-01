"""SLA 领域模型：工作日历、节假日、策略、告警与扫描结果（M5）。

仅依赖标准库。所有时间以 UTC ISO8601（以 Z 结尾）存储与返回。
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

__all__ = [
    "PRIORITIES",
    "ALERT_TYPES",
    "DEFAULT_WORK_HOURS",
    "DEFAULT_SLA_POLICIES",
    "SlaError",
    "WorkHours",
    "Holiday",
    "HolidayList",
    "SlaPolicy",
    "Alert",
    "AlertList",
    "SlaState",
    "ScanResult",
    "parse_hhmm",
    "format_hhmm",
    "parse_instant",
    "format_utc",
    "validate_date",
    "positive_int",
]

PRIORITIES: tuple[str, ...] = ("P1", "P2", "P3", "P4")
ALERT_TYPES: tuple[str, ...] = ("DUE_SOON", "OVERDUE")

DEFAULT_WORK_HOURS: dict = {
    "weekdays": [1, 2, 3, 4, 5],
    "start": "09:00",
    "end": "18:00",
    "timezone": "UTC",
}

DEFAULT_SLA_POLICIES: dict = {
    "P1": {"priority": "P1", "first_response_minutes": 30, "resolution_minutes": 240},
    "P2": {"priority": "P2", "first_response_minutes": 60, "resolution_minutes": 480},
    "P3": {"priority": "P3", "first_response_minutes": 120, "resolution_minutes": 1440},
    "P4": {"priority": "P4", "first_response_minutes": 240, "resolution_minutes": 2880},
}


class SlaError(Exception):
    """携带冻结 HTTP 状态与 error.code 语义的领域异常。"""

    def __init__(self, status: int = 400, code: str = "VALIDATION_ERROR", message: str = "") -> None:
        self.status = int(status)
        self.code = str(code)
        self.message = str(message or code)
        Exception.__init__(self, self.message)

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}

    @property
    def body(self) -> dict:
        return self.to_dict()


# ---------------------------------------------------------------------------
# 基础解析/格式化工具
# ---------------------------------------------------------------------------
def parse_hhmm(value: Any) -> tuple[int, int]:
    """解析 HH:MM 字符串为 (hour, minute)，非法输入抛出 VALIDATION_ERROR。"""
    if not isinstance(value, str) or not value.strip():
        raise SlaError(400, "VALIDATION_ERROR", "时间必须为 HH:MM 字符串")
    parts = value.strip().split(":")
    if len(parts) < 2:
        raise SlaError(400, "VALIDATION_ERROR", f"非法时间格式: {value}")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except (TypeError, ValueError) as exc:
        raise SlaError(400, "VALIDATION_ERROR", f"非法时间格式: {value}") from exc
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise SlaError(400, "VALIDATION_ERROR", f"时间超出范围: {value}")
    return hour, minute


def format_hhmm(hour: int, minute: int) -> str:
    return f"{int(hour):02d}:{int(minute):02d}"


def parse_instant(value: Any) -> datetime:
    """解析 UTC ISO8601 字符串为 aware datetime。"""
    if not isinstance(value, str) or not value.strip():
        raise SlaError(400, "VALIDATION_ERROR", "时间参数必须为非空 ISO8601 字符串")
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SlaError(400, "VALIDATION_ERROR", f"非法时间格式: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc(moment: datetime) -> str:
    """格式化为以 Z 结尾的 UTC ISO8601 字符串。"""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_date(value: Any) -> str:
    """校验 YYYY-MM-DD 日期字符串，返回归一化后的字符串。"""
    if not isinstance(value, str) or not value.strip():
        raise SlaError(400, "VALIDATION_ERROR", "date 必须为 YYYY-MM-DD 字符串")
    text = value.strip()
    head = text[:10]
    try:
        parsed = date.fromisoformat(head)
    except ValueError as exc:
        raise SlaError(400, "VALIDATION_ERROR", f"非法日期: {value}") from exc
    return parsed.isoformat()


def positive_int(value: Any, fallback: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return int(fallback)
    if isinstance(value, bool) or number <= 0:
        return int(fallback)
    return number


def _non_negative_int(value: Any, fallback: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return int(fallback)
    if isinstance(value, bool) or number < 0:
        return int(fallback)
    return number


# ---------------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------------
@dataclass
class WorkHours:
    weekdays: list[int] = field(default_factory=lambda: list(DEFAULT_WORK_HOURS["weekdays"]))
    start: str = "09:00"
    end: str = "18:00"
    timezone: str = "UTC"

    def validate(self) -> "WorkHours":
        if not isinstance(self.weekdays, (list, tuple)) or not self.weekdays:
            raise SlaError(400, "VALIDATION_ERROR", "weekdays 必须为非空数组")
        days: list[int] = []
        for item in self.weekdays:
            if isinstance(item, bool):
                raise SlaError(400, "VALIDATION_ERROR", "weekdays 元素必须为 1-7 的整数")
            try:
                number = int(item)
            except (TypeError, ValueError) as exc:
                raise SlaError(400, "VALIDATION_ERROR", "weekdays 元素必须为 1-7 的整数") from exc
            if not 1 <= number <= 7:
                raise SlaError(400, "VALIDATION_ERROR", f"weekdays 元素超出范围: {item}")
            days.append(number)
        if not days:
            raise SlaError(400, "VALIDATION_ERROR", "weekdays 不能为空")
        self.weekdays = sorted(set(days))
        start_h, start_m = parse_hhmm(self.start)
        end_h, end_m = parse_hhmm(self.end)
        if end_h * 60 + end_m <= start_h * 60 + start_m:
            raise SlaError(400, "VALIDATION_ERROR", "end 必须晚于 start")
        self.start = format_hhmm(start_h, start_m)
        self.end = format_hhmm(end_h, end_m)
        if not isinstance(self.timezone, str) or not self.timezone.strip():
            self.timezone = "UTC"
        else:
            self.timezone = self.timezone.strip()
        return self

    def to_dict(self) -> dict:
        return {
            "weekdays": [int(day) for day in self.weekdays],
            "start": self.start,
            "end": self.end,
            "timezone": self.timezone,
        }

    @classmethod
    def from_dict(cls, data: Any, strict: bool = False) -> "WorkHours":
        default = cls()
        source = data if isinstance(data, dict) else {}
        if not source:
            if strict:
                raise SlaError(400, "VALIDATION_ERROR", "工作时间请求体不能为空")
            return default

        raw_days = source.get("weekdays", default.weekdays)
        days: list[int] = []
        if isinstance(raw_days, (list, tuple)):
            for item in raw_days:
                if isinstance(item, bool):
                    if strict:
                        raise SlaError(400, "VALIDATION_ERROR", "weekdays 元素必须为 1-7 的整数")
                    continue
                try:
                    number = int(item)
                except (TypeError, ValueError):
                    if strict:
                        raise SlaError(400, "VALIDATION_ERROR", "weekdays 元素必须为 1-7 的整数")
                    continue
                if 1 <= number <= 7:
                    days.append(number)
                elif strict:
                    raise SlaError(400, "VALIDATION_ERROR", f"weekdays 元素超出范围: {item}")
        elif strict:
            raise SlaError(400, "VALIDATION_ERROR", "weekdays 必须为数组")
        if not days:
            if strict:
                raise SlaError(400, "VALIDATION_ERROR", "weekdays 不能为空")
            days = list(default.weekdays)

        def _time(key: str, fallback: str) -> tuple[int, int]:
            raw = source.get(key, fallback)
            try:
                return parse_hhmm(raw)
            except SlaError:
                if strict:
                    raise
                return parse_hhmm(fallback)

        start_h, start_m = _time("start", default.start)
        end_h, end_m = _time("end", default.end)
        if end_h * 60 + end_m <= start_h * 60 + start_m:
            if strict:
                raise SlaError(400, "VALIDATION_ERROR", "end 必须晚于 start")
            start_h, start_m = 9, 0
            end_h, end_m = 18, 0

        raw_tz = source.get("timezone", default.timezone)
        if isinstance(raw_tz, str) and raw_tz.strip():
            tz_name = raw_tz.strip()
        elif strict and raw_tz is not None and not isinstance(raw_tz, str):
            raise SlaError(400, "VALIDATION_ERROR", "timezone 必须为字符串")
        else:
            tz_name = default.timezone

        if tz_name != "UTC":
            raise SlaError(400, "VALIDATION_ERROR", "timezone 仅支持 UTC")

        return cls(
            weekdays=sorted(set(days)),
            start=format_hhmm(start_h, start_m),
            end=format_hhmm(end_h, end_m),
            timezone=tz_name,
        )


@dataclass
class Holiday:
    date: str = ""

    def validate(self) -> "Holiday":
        self.date = validate_date(self.date)
        return self

    def to_dict(self) -> dict:
        return {"date": self.date}

    @classmethod
    def from_dict(cls, data: Any, strict: bool = False) -> "Holiday":
        raw = data.get("date") if isinstance(data, dict) else data
        if raw is None:
            if strict:
                raise SlaError(400, "VALIDATION_ERROR", "date 字段必填")
            return cls(date="")
        try:
            return cls(date=validate_date(raw))
        except SlaError:
            if strict:
                raise
            return cls(date="")


@dataclass
class HolidayList:
    holidays: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"holidays": list(self.holidays)}


@dataclass
class SlaPolicy:
    priority: str = "P1"
    first_response_minutes: int = 30
    resolution_minutes: int = 240

    def validate(self) -> "SlaPolicy":
        priority = str(self.priority or "").strip().upper()
        if priority not in PRIORITIES:
            raise SlaError(400, "VALIDATION_ERROR", f"非法优先级: {self.priority}")
        self.priority = priority
        for name, value in (
            ("first_response_minutes", self.first_response_minutes),
            ("resolution_minutes", self.resolution_minutes),
        ):
            if isinstance(value, bool):
                raise SlaError(400, "VALIDATION_ERROR", f"{name} 必须为正整数")
            try:
                number = int(value)
            except (TypeError, ValueError) as exc:
                raise SlaError(400, "VALIDATION_ERROR", f"{name} 必须为正整数") from exc
            if number <= 0:
                raise SlaError(400, "VALIDATION_ERROR", f"{name} 必须为正整数")
            setattr(self, name, number)
        return self

    def to_dict(self) -> dict:
        return {
            "priority": self.priority,
            "first_response_minutes": int(self.first_response_minutes),
            "resolution_minutes": int(self.resolution_minutes),
        }

    @classmethod
    def from_dict(cls, data: Any, priority: str | None = None) -> "SlaPolicy":
        source = data if isinstance(data, dict) else {}
        key = priority or source.get("priority") or "P1"
        key = str(key).strip().upper()
        fallback = DEFAULT_SLA_POLICIES.get(key, DEFAULT_SLA_POLICIES["P3"])
        return cls(
            priority=key if key in PRIORITIES else "P3",
            first_response_minutes=positive_int(
                source.get("first_response_minutes"), fallback["first_response_minutes"]
            ),
            resolution_minutes=positive_int(
                source.get("resolution_minutes"), fallback["resolution_minutes"]
            ),
        )


@dataclass
class Alert:
    ticket_id: str = ""
    alert_type: str = "OVERDUE"
    due_at: str = ""
    created_at: str = ""

    def validate(self) -> "Alert":
        if not isinstance(self.ticket_id, str) or not self.ticket_id.strip():
            raise SlaError(400, "VALIDATION_ERROR", "ticket_id 不能为空")
        kind = str(self.alert_type or "").strip().upper()
        if kind not in ALERT_TYPES:
            raise SlaError(400, "VALIDATION_ERROR", f"非法告警类型: {self.alert_type}")
        self.ticket_id = self.ticket_id.strip()
        self.alert_type = kind
        self.due_at = format_utc(parse_instant(self.due_at))
        self.created_at = format_utc(parse_instant(self.created_at))
        return self

    def to_dict(self) -> dict:
        return {
            "ticket_id": self.ticket_id,
            "alert_type": self.alert_type,
            "due_at": self.due_at,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Alert":
        source = data if isinstance(data, dict) else {}
        return cls(
            ticket_id=str(source.get("ticket_id") or "").strip(),
            alert_type=str(source.get("alert_type") or "OVERDUE").strip().upper(),
            due_at=str(source.get("due_at") or ""),
            created_at=str(source.get("created_at") or ""),
        )


@dataclass
class AlertList:
    alerts: list[Alert] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"alerts": [alert.to_dict() for alert in self.alerts]}


@dataclass
class SlaState:
    tenant_id: str = ""
    work_hours: WorkHours = field(default_factory=WorkHours)
    holidays: list[str] = field(default_factory=list)
    policies: dict[str, SlaPolicy] = field(
        default_factory=lambda: {
            priority: SlaPolicy(
                priority=priority,
                first_response_minutes=int(DEFAULT_SLA_POLICIES[priority]["first_response_minutes"]),
                resolution_minutes=int(DEFAULT_SLA_POLICIES[priority]["resolution_minutes"]),
            )
            for priority in PRIORITIES
        }
    )
    alerts: list[Alert] = field(default_factory=list)

    def policy(self, priority: str) -> SlaPolicy:
        key = str(priority or "").strip().upper()
        if key in self.policies:
            return self.policies[key]
        fallback = DEFAULT_SLA_POLICIES.get(key)
        if fallback is None:
            raise SlaError(400, "VALIDATION_ERROR", f"非法优先级: {priority}")
        return SlaPolicy(
            priority=key,
            first_response_minutes=int(fallback["first_response_minutes"]),
            resolution_minutes=int(fallback["resolution_minutes"]),
        ).validate()

    def to_dict(self) -> dict:
        return {
            "work_hours": self.work_hours.to_dict(),
            "holidays": sorted(set(self.holidays)),
            "policies": {priority: self.policies[priority].to_dict() for priority in sorted(self.policies)},
            "alerts": [alert.to_dict() for alert in self.alerts],
        }

    @classmethod
    def from_dict(cls, tenant_id: str, data: Any) -> "SlaState":
        source = data if isinstance(data, dict) else {}
        holidays: list[str] = []
        raw_holidays = source.get("holidays")
        if isinstance(raw_holidays, (list, tuple)):
            for item in raw_holidays:
                raw = item.get("date") if isinstance(item, dict) else item
                try:
                    holidays.append(validate_date(raw))
                except SlaError:
                    continue
        policies: dict[str, SlaPolicy] = {}
        raw_policies = source.get("policies") if isinstance(source.get("policies"), dict) else {}
        for priority in PRIORITIES:
            policies[priority] = SlaPolicy.from_dict(raw_policies.get(priority), priority).validate()
        alerts: list[Alert] = []
        raw_alerts = source.get("alerts")
        if isinstance(raw_alerts, (list, tuple)):
            for item in raw_alerts:
                alert = Alert.from_dict(item)
                if alert.ticket_id and alert.alert_type in ALERT_TYPES:
                    alerts.append(alert)
        return cls(
            tenant_id=tenant_id,
            work_hours=WorkHours.from_dict(source.get("work_hours")),
            holidays=sorted(set(holidays)),
            policies=policies,
            alerts=alerts,
        )


@dataclass
class ScanResult:
    alerts: list[Alert] = field(default_factory=list)
    first_response_minutes: int = 30
    resolution_minutes: int = 240

    def to_dict(self) -> dict:
        return {
            "alerts": [alert.to_dict() for alert in self.alerts],
            "first_response_minutes": _non_negative_int(self.first_response_minutes, 0),
            "resolution_minutes": _non_negative_int(self.resolution_minutes, 0),
        }
