"""M9 本地 JSON 持久化 —— 数据模型、错误类型与 SLA 期限计算。

仅使用 Python 标准库；不连接任何数据库或外部服务。
"""

import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

# ---------------------------------------------------------------------------
# 固定枚举（与项目冻结契约逐字一致，禁止别名）
# ---------------------------------------------------------------------------
STATUSES: tuple[str, ...] = ("new", "open", "pending", "resolved", "closed")
PRIORITIES: tuple[str, ...] = ("P1", "P2", "P3", "P4")

DEFAULT_STATUS = "new"
DEFAULT_PRIORITY = "P3"
DEFAULT_WORK_HOURS: dict[str, Any] = {
    "weekdays": [1, 2, 3, 4, 5],
    "start": "09:00",
    "end": "18:00",
    "timezone": "UTC",
}
DEFAULT_POLICIES: dict[str, dict[str, Any]] = {
    "P1": {"priority": "P1", "first_response_minutes": 30, "resolution_minutes": 240},
    "P2": {"priority": "P2", "first_response_minutes": 60, "resolution_minutes": 480},
    "P3": {"priority": "P3", "first_response_minutes": 120, "resolution_minutes": 1440},
    "P4": {"priority": "P4", "first_response_minutes": 240, "resolution_minutes": 2880},
}

# ---------------------------------------------------------------------------
# 错误类型：统一携带 error.code
# ---------------------------------------------------------------------------


class ServiceError(Exception):
    """业务错误基类，error.code 与 HTTP 状态码按冻结错误语义给出。"""

    code: str = "ERROR"
    http_status: int = 400

    def __init__(
        self,
        message: str = "",
        *,
        code: str | None = None,
        http_status: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        self.message = message or self.code
        self.details = details or {}
        super().__init__(self.message)
        self.error = self.to_error_dict()

    def to_error_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            data["details"] = self.details
        return data

    def to_dict(self) -> dict[str, Any]:
        return ErrorResponse(error=ErrorDetail(code=self.code, message=self.message)).to_dict()


class ValidationError(ServiceError):
    code = "VALIDATION_ERROR"
    http_status = 400


class NotFoundError(ServiceError):
    code = "NOT_FOUND"
    http_status = 404


class VersionConflictError(ServiceError):
    code = "VERSION_CONFLICT"
    http_status = 409


class ForbiddenError(ServiceError):
    code = "FORBIDDEN"
    http_status = 403


class UnauthenticatedError(ServiceError):
    code = "UNAUTHENTICATED"
    http_status = 401


# ---------------------------------------------------------------------------
# 响应外壳模型
# ---------------------------------------------------------------------------


@dataclass
class ErrorDetail:
    code: str
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message or self.code}
        if self.details:
            data["details"] = self.details
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ErrorDetail":
        return cls(
            code=str(raw.get("code", "")),
            message=str(raw.get("message", "")),
            details=dict(raw.get("details") or {}),
        )


@dataclass
class ErrorResponse:
    error: ErrorDetail

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.error.to_dict()}

    @classmethod
    def from_error(cls, exc: ServiceError) -> "ErrorResponse":
        return cls(error=ErrorDetail(code=exc.code, message=exc.message, details=dict(exc.details)))


@dataclass
class PageMeta:
    page: int = 1
    page_size: int = 20
    total: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"page": self.page, "page_size": self.page_size, "total": self.total}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PageMeta":
        return cls(
            page=int(raw.get("page", 1)),
            page_size=int(raw.get("page_size", 20)),
            total=int(raw.get("total", 0)),
        )


# ---------------------------------------------------------------------------
# 工单模型
# ---------------------------------------------------------------------------


def _env_now() -> str | None:
    """读取统一业务时间 APP_NOW（非空才生效）。"""
    raw = os.environ.get("APP_NOW")
    if raw is None:
        return None
    text = raw.strip()
    return text or None


def now_iso(now: str | datetime | None = None) -> str:
    """统一业务时间：显式 now > 非空 APP_NOW > 当前 UTC，返回 Z 结尾 ISO8601。

    非法时间字符串不允许静默回退到真实时钟，必须抛 ServiceError(400)。
    """
    if now is not None:
        source: str | datetime | None = now
    else:
        env_value = _env_now()
        source = env_value if env_value is not None else None
    try:
        moment = parse_iso(source)
    except (ValueError, TypeError) as exc:
        raise ServiceError(
            f"invalid business time: {source!r}",
            details={"value": str(source), "reason": str(exc)},
        ) from exc
    return to_iso(moment)


def parse_iso(value: str | datetime | None) -> datetime:
    """解析 ISO8601 字符串/时间对象为 UTC aware datetime。"""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        moment = datetime.fromisoformat(text)
    else:
        moment = datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def to_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Ticket:
    id: str = ""
    tenant_id: str = ""
    title: str = ""
    description: str = ""
    priority: str = DEFAULT_PRIORITY
    status: str = DEFAULT_STATUS
    created_by: str = ""
    assignee_id: str | None = None
    version: int = 1
    first_response_due_at: str | None = None
    resolution_due_at: str | None = None
    first_response_at: str | None = None
    resolution_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = dict(self.extra)
        data.update(
            {
                "id": self.id,
                "tenant_id": self.tenant_id,
                "title": self.title,
                "description": self.description,
                "priority": self.priority,
                "status": self.status,
                "created_by": self.created_by,
                "assignee_id": self.assignee_id,
                "version": self.version,
                "first_response_due_at": self.first_response_due_at,
                "resolution_due_at": self.resolution_due_at,
                "first_response_at": self.first_response_at,
                "resolution_at": self.resolution_at,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }
        )
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Ticket":
        known = {
            "id",
            "tenant_id",
            "title",
            "description",
            "priority",
            "status",
            "created_by",
            "assignee_id",
            "version",
            "first_response_due_at",
            "resolution_due_at",
            "first_response_at",
            "resolution_at",
            "created_at",
            "updated_at",
        }
        return cls(
            id=str(raw.get("id", "")),
            tenant_id=str(raw.get("tenant_id", "")),
            title=str(raw.get("title", "")),
            description=str(raw.get("description", "") or ""),
            priority=str(raw.get("priority", DEFAULT_PRIORITY)),
            status=str(raw.get("status", DEFAULT_STATUS)),
            created_by=str(raw.get("created_by", "")),
            assignee_id=raw.get("assignee_id"),
            version=int(raw.get("version", 1) or 1),
            first_response_due_at=raw.get("first_response_due_at"),
            resolution_due_at=raw.get("resolution_due_at"),
            first_response_at=raw.get("first_response_at"),
            resolution_at=raw.get("resolution_at"),
            created_at=raw.get("created_at"),
            updated_at=raw.get("updated_at"),
            extra={k: v for k, v in raw.items() if k not in known},
        )


@dataclass
class TicketListResponse:
    items: list[dict[str, Any]] = field(default_factory=list)
    meta: PageMeta = field(default_factory=PageMeta)

    def to_dict(self) -> dict[str, Any]:
        return {"items": [dict(item) for item in self.items], "meta": self.meta.to_dict()}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TicketListResponse":
        return cls(
            items=[dict(item) for item in (raw.get("items") or [])],
            meta=PageMeta.from_dict(raw.get("meta") or {}),
        )


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------


@dataclass
class TicketCreateRequest:
    title: str = ""
    description: str = ""
    priority: str = DEFAULT_PRIORITY
    tenant_id: str = ""
    created_by: str = ""
    assignee_id: str | None = None
    status: str = DEFAULT_STATUS
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = dict(self.extra)
        data.update(
            {
                "title": self.title,
                "description": self.description,
                "priority": self.priority,
                "tenant_id": self.tenant_id,
                "created_by": self.created_by,
                "assignee_id": self.assignee_id,
                "status": self.status,
            }
        )
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TicketCreateRequest":
        known = {
            "title",
            "description",
            "priority",
            "tenant_id",
            "created_by",
            "assignee_id",
            "status",
        }
        return cls(
            title=str(raw.get("title", "") or ""),
            description=str(raw.get("description", "") or ""),
            priority=str(raw.get("priority") or DEFAULT_PRIORITY),
            tenant_id=str(raw.get("tenant_id", "") or ""),
            created_by=str(raw.get("created_by", "") or ""),
            assignee_id=raw.get("assignee_id"),
            status=str(raw.get("status") or DEFAULT_STATUS),
            extra={k: v for k, v in raw.items() if k not in known},
        )

    def validate(self) -> None:
        validate_ticket_payload(
            {
                "title": self.title,
                "priority": self.priority,
                "tenant_id": self.tenant_id,
                "created_by": self.created_by,
                "status": self.status,
            }
        )


@dataclass
class TicketUpdateRequest:
    title: str | None = None
    description: str | None = None
    priority: str | None = None
    status: str | None = None
    assignee_id: str | None = None
    expected_version: int | None = None
    changes: dict[str, Any] = field(default_factory=dict)

    def to_changes(self) -> dict[str, Any]:
        data = dict(self.changes)
        for key in ("title", "description", "priority", "status", "assignee_id"):
            value = getattr(self, key)
            if value is not None:
                data[key] = value
        return data

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "TicketUpdateRequest":
        changes = {
            k: v
            for k, v in raw.items()
            if k not in {"version", "expected_version"}
        }
        version = raw.get("expected_version", raw.get("version"))
        try:
            version = int(version) if version is not None else None
        except (TypeError, ValueError) as exc:
            raise ValidationError("expected_version must be an integer") from exc
        return cls(
            title=raw.get("title"),
            description=raw.get("description"),
            priority=raw.get("priority"),
            status=raw.get("status"),
            assignee_id=raw.get("assignee_id"),
            expected_version=version,
            changes=changes,
        )


# ---------------------------------------------------------------------------
# 校验辅助
# ---------------------------------------------------------------------------


def validate_ticket_payload(raw: dict[str, Any]) -> None:
    """校验工单创建/更新的基础字段，非法输入抛 ValidationError。"""
    title = raw.get("title")
    if title is None or not str(title).strip():
        raise ValidationError("title is required")
    priority = raw.get("priority")
    if priority is not None and priority not in PRIORITIES:
        raise ValidationError(f"invalid priority: {priority}")
    status = raw.get("status")
    if status is not None and status not in STATUSES:
        raise ValidationError(f"invalid status: {status}")
    for key in ("tenant_id", "created_by"):
        value = raw.get(key)
        if value is None or not str(value).strip():
            raise ValidationError(f"{key} is required")
    description = raw.get("description")
    if description is not None and not isinstance(description, str):
        raise ValidationError("description must be a string")


def validate_changes(changes: dict[str, Any]) -> None:
    if not isinstance(changes, dict):
        raise ValidationError("changes must be an object")
    if set(changes) - {"title", "description", "priority", "status", "assignee_id"}:
        raise ValidationError("changes contain a protected field")
    if "status" in changes and changes["status"] not in STATUSES:
        raise ValidationError(f"invalid status: {changes['status']}")
    if "priority" in changes and changes["priority"] not in PRIORITIES:
        raise ValidationError(f"invalid priority: {changes['priority']}")
    if "title" in changes and (changes["title"] is None or not str(changes["title"]).strip()):
        raise ValidationError("title must not be empty")


# ---------------------------------------------------------------------------
# SLA 期限计算（工作日历 + 节假日）
# ---------------------------------------------------------------------------


def _minutes_of_day(text: str, default: int) -> int:
    try:
        hour_text, minute_text = str(text).split(":")[:2]
        return int(hour_text) * 60 + int(minute_text)
    except (ValueError, AttributeError):
        return default


def _holiday_dates(holidays: Any) -> set[str]:
    result: set[str] = set()
    if isinstance(holidays, (list, tuple, set)):
        for item in holidays:
            text = str(item).strip()[:10]
            if text:
                result.add(text)
    return result


def add_business_minutes(
    start: str | datetime,
    minutes: int,
    work_hours: dict[str, Any] | None = None,
    holidays: Any = None,
) -> str:
    """从 start 起按工作日历推进 minutes 个业务分钟，返回 UTC ISO8601（Z 结尾）。"""
    hours = dict(DEFAULT_WORK_HOURS)
    if isinstance(work_hours, dict):
        hours.update({k: v for k, v in work_hours.items() if v is not None})
    weekdays = {int(day) for day in (hours.get("weekdays") or DEFAULT_WORK_HOURS["weekdays"])}
    start_min = _minutes_of_day(hours.get("start", "09:00"), 9 * 60)
    end_min = _minutes_of_day(hours.get("end", "18:00"), 18 * 60)
    if end_min <= start_min:
        start_min, end_min = 9 * 60, 18 * 60
    holiday_set = _holiday_dates(holidays)

    remaining = max(int(minutes or 0), 0)
    moment = parse_iso(start)
    guard = 0

    def day_start(day: date) -> datetime:
        return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=start_min)

    def day_end(day: date) -> datetime:
        return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=end_min)

    def is_working(day: date) -> bool:
        return day.isoweekday() in weekdays and day.isoformat() not in holiday_set

    while remaining > 0 and guard < 3650:
        guard += 1
        day = moment.date()
        if not is_working(day):
            moment = day_start(day + timedelta(days=1))
            continue
        current_start = day_start(day)
        current_end = day_end(day)
        if moment < current_start:
            moment = current_start
        if moment >= current_end:
            moment = day_start(day + timedelta(days=1))
            continue
        available = int((current_end - moment).total_seconds() // 60)
        if remaining <= available:
            moment = moment + timedelta(minutes=remaining)
            remaining = 0
        else:
            remaining -= available
            moment = day_start(day + timedelta(days=1))
    return to_iso(moment)


def compute_due_times(
    priority: str,
    base_time: str | datetime | None = None,
    policies: dict[str, Any] | None = None,
    work_hours: dict[str, Any] | None = None,
    holidays: Any = None,
) -> tuple[str, str]:
    """按优先级与工作日历返回 (first_response_due_at, resolution_due_at)。"""
    table: dict[str, Any] = dict(DEFAULT_POLICIES)
    if isinstance(policies, dict):
        for key, value in policies.items():
            if isinstance(value, dict):
                merged = dict(table.get(key, {}))
                merged.update(value)
                table[key] = merged
    policy = table.get(priority) or table[DEFAULT_PRIORITY]
    first_minutes = int(policy.get("first_response_minutes", 60))
    resolution_minutes = int(policy.get("resolution_minutes", 480))
    base = parse_iso(base_time)
    return (
        add_business_minutes(base, first_minutes, work_hours, holidays),
        add_business_minutes(base, resolution_minutes, work_hours, holidays),
    )
