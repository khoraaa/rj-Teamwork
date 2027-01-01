"""Data models and validation for the ticket creation / SLA due-date module (M2)."""

from dataclasses import dataclass, field
from typing import Any

PRIORITIES = ("P1", "P2", "P3", "P4")

TICKET_STATUSES = ("new", "open", "pending", "resolved", "closed")

DEFAULT_WORK_HOURS = {
    "weekdays": [1, 2, 3, 4, 5],
    "start": "09:00",
    "end": "18:00",
    "timezone": "UTC",
}

# Fallback defaults only; data/sla.json configuration always wins when present.
DEFAULT_SLA_POLICIES = {
    "P1": {"priority": "P1", "first_response_minutes": 30, "resolution_minutes": 240},
    "P2": {"priority": "P2", "first_response_minutes": 60, "resolution_minutes": 480},
    "P3": {"priority": "P3", "first_response_minutes": 120, "resolution_minutes": 960},
    "P4": {"priority": "P4", "first_response_minutes": 240, "resolution_minutes": 1920},
}


class ModelValidationError(ValueError):
    """Raised when a payload does not satisfy the model constraints."""


def _as_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool):
        raise ModelValidationError(f"{field_name} 必须为整数")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text and (text.isdigit() or (text[0] in "+-" and text[1:].isdigit())):
            return int(text)
    raise ModelValidationError(f"{field_name} 必须为整数")


def _as_text(value: Any, field_name: str, required: bool = True) -> str:
    if value is None:
        if required:
            raise ModelValidationError(f"{field_name} 不能为空")
        return ""
    if not isinstance(value, str):
        raise ModelValidationError(f"{field_name} 必须为字符串")
    if required and not value.strip():
        raise ModelValidationError(f"{field_name} 不能为空")
    return value.strip() if required else value


@dataclass
class Ticket:
    id: str
    tenant_id: str
    title: str
    description: str
    priority: str
    status: str = "new"
    created_by: str = ""
    assignee_id: str | None = None
    first_response_due_at: str = ""
    resolution_due_at: str = ""
    first_response_at: str | None = None
    resolved_at: str | None = None
    closed_at: str | None = None
    version: int = 1
    created_at: str = ""
    updated_at: str = ""

    REQUIRED_FIELDS = (
        "id",
        "tenant_id",
        "title",
        "description",
        "priority",
        "status",
        "created_by",
        "first_response_due_at",
        "resolution_due_at",
        "version",
        "created_at",
        "updated_at",
    )

    def validate(self) -> None:
        for name in self.REQUIRED_FIELDS:
            value = getattr(self, name, None)
            if value is None or (isinstance(value, str) and not value.strip()):
                raise ModelValidationError(f"工单缺少必填字段 {name}")
        if self.priority not in PRIORITIES:
            raise ModelValidationError("priority 必须为 P1、P2、P3、P4 之一")
        if self.status not in TICKET_STATUSES:
            raise ModelValidationError("status 非法")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            raise ModelValidationError("version 必须为大于等于 1 的整数")
        if not isinstance(self.title, str) or not self.title.strip():
            raise ModelValidationError("title 不能为空")
        if not isinstance(self.description, str) or not self.description.strip():
            raise ModelValidationError("description 不能为空")
        if self.assignee_id is not None and not isinstance(self.assignee_id, str):
            raise ModelValidationError("assignee_id 必须为字符串或 null")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "title": self.title,
            "description": self.description,
            "priority": self.priority,
            "status": self.status,
            "created_by": self.created_by,
            "assignee_id": self.assignee_id,
            "first_response_due_at": self.first_response_due_at,
            "resolution_due_at": self.resolution_due_at,
            "first_response_at": self.first_response_at,
            "resolved_at": self.resolved_at,
            "closed_at": self.closed_at,
            "version": self.version,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Ticket":
        if not isinstance(data, dict):
            raise ModelValidationError("工单数据必须为对象")
        ticket = cls(
            id=str(data.get("id") or ""),
            tenant_id=str(data.get("tenant_id") or ""),
            title=str(data.get("title") or ""),
            description=str(data.get("description") or ""),
            priority=str(data.get("priority") or ""),
            status=str(data.get("status") or "new"),
            created_by=str(data.get("created_by") or ""),
            assignee_id=data.get("assignee_id") if data.get("assignee_id") is not None else None,
            first_response_due_at=str(data.get("first_response_due_at") or ""),
            resolution_due_at=str(data.get("resolution_due_at") or ""),
            first_response_at=data.get("first_response_at"),
            resolved_at=data.get("resolved_at"),
            closed_at=data.get("closed_at"),
            version=_as_int(data.get("version", 1), "version"),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
        )
        ticket.validate()
        return ticket


@dataclass
class SlaPolicy:
    priority: str
    first_response_minutes: int
    resolution_minutes: int

    def validate(self) -> None:
        if self.priority not in PRIORITIES:
            raise ModelValidationError("priority 必须为 P1、P2、P3、P4 之一")
        self.first_response_minutes = _as_int(self.first_response_minutes, "first_response_minutes")
        self.resolution_minutes = _as_int(self.resolution_minutes, "resolution_minutes")
        if self.first_response_minutes <= 0:
            raise ModelValidationError("first_response_minutes 必须大于 0")
        if self.resolution_minutes <= 0:
            raise ModelValidationError("resolution_minutes 必须大于 0")

    def to_dict(self) -> dict:
        return {
            "priority": self.priority,
            "first_response_minutes": int(self.first_response_minutes),
            "resolution_minutes": int(self.resolution_minutes),
        }

    @classmethod
    def from_dict(cls, data: dict, priority: str | None = None) -> "SlaPolicy":
        if not isinstance(data, dict):
            raise ModelValidationError("SLA 策略必须为对象")
        raw_priority = priority or data.get("priority")
        if not isinstance(raw_priority, str) or not raw_priority.strip():
            raise ModelValidationError("SLA 策略缺少 priority")
        policy = cls(
            priority=raw_priority.strip().upper(),
            first_response_minutes=_as_int(data.get("first_response_minutes"), "first_response_minutes"),
            resolution_minutes=_as_int(data.get("resolution_minutes"), "resolution_minutes"),
        )
        policy.validate()
        return policy


@dataclass
class SlaPolicyList:
    items: list[SlaPolicy] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"items": [item.to_dict() for item in self.items]}

    @classmethod
    def from_dict(cls, data: dict) -> "SlaPolicyList":
        if not isinstance(data, dict):
            raise ModelValidationError("SLA 策略列表必须为对象")
        raw_items = data.get("items")
        if not isinstance(raw_items, list):
            raise ModelValidationError("items 必须为数组")
        return cls(items=[SlaPolicy.from_dict(item) for item in raw_items])


@dataclass
class TicketCreateRequest:
    title: str = ""
    description: str = ""
    priority: str = ""

    def validate(self) -> None:
        self.title = _as_text(self.title, "title")
        self.description = _as_text(self.description, "description")
        priority = _as_text(self.priority, "priority")
        self.priority = priority.upper()
        if self.priority not in PRIORITIES:
            raise ModelValidationError("priority 必须为 P1、P2、P3、P4 之一")

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "description": self.description,
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "TicketCreateRequest":
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise ModelValidationError("请求体必须为 JSON 对象")
        request = cls(
            title=data.get("title") if isinstance(data.get("title"), str) else "",
            description=data.get("description") if isinstance(data.get("description"), str) else "",
            priority=data.get("priority") if isinstance(data.get("priority"), str) else "",
        )
        if data.get("title") is not None and not isinstance(data.get("title"), str):
            raise ModelValidationError("title 必须为字符串")
        if data.get("description") is not None and not isinstance(data.get("description"), str):
            raise ModelValidationError("description 必须为字符串")
        if data.get("priority") is not None and not isinstance(data.get("priority"), str):
            raise ModelValidationError("priority 必须为字符串")
        request.validate()
        return request


@dataclass
class ErrorResponse:
    code: str
    message: str = ""

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}

    @classmethod
    def from_dict(cls, data: dict) -> "ErrorResponse":
        if not isinstance(data, dict):
            raise ModelValidationError("错误响应必须为对象")
        error = data.get("error")
        if not isinstance(error, dict) or not isinstance(error.get("code"), str) or not error.get("code"):
            raise ModelValidationError("error.code 不能为空")
        return cls(code=error["code"], message=str(error.get("message") or ""))

    @classmethod
    def from_code(cls, code: str, message: str = "") -> "ErrorResponse":
        if not isinstance(code, str) or not code:
            raise ModelValidationError("code 不能为空")
        return cls(code=code, message=message)
