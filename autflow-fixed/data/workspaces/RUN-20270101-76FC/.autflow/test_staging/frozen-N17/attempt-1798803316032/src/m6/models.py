"""M6「角色权限边界与平台隔离」数据模型、常量与校验。

本模块只使用 Python 标准库，不引入第三层依赖，也不连接任何外部服务。
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 常量（与项目冻结契约保持一致，禁止使用别名）
# ---------------------------------------------------------------------------

ROLE_PLATFORM_ADMIN = "platform_admin"
ROLE_TENANT_ADMIN = "tenant_admin"
ROLE_AGENT = "agent"
ROLE_EMPLOYEE = "employee"

ALL_ROLES = (ROLE_EMPLOYEE, ROLE_AGENT, ROLE_TENANT_ADMIN, ROLE_PLATFORM_ADMIN)
TENANT_ROLES = (ROLE_EMPLOYEE, ROLE_AGENT, ROLE_TENANT_ADMIN)

TICKET_STATUSES = ("new", "open", "pending", "resolved", "closed")

OPERATION_VIEW = ("view", "read", "get", "list", "detail")

ERROR_STATUS = {
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "INVALID_TRANSITION": 409,
    "VERSION_CONFLICT": 409,
    "VALIDATION_ERROR": 400,
    "CONFLICT": 409,
}

DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100

TICKETS_FILE = "tickets.json"
USERS_FILE = "users.json"
TENANTS_FILE = "tenants.json"


# ---------------------------------------------------------------------------
# 通用转换与校验
# ---------------------------------------------------------------------------


def object_as_dict(value: Any) -> dict:
    """把 dict / dataclass / 带 to_dict 的对象统一转成字典。"""
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    for name in ("to_dict", "model_dump", "dict"):
        fn = getattr(value, name, None)
        if callable(fn):
            data = fn()
            if isinstance(data, dict):
                return data
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if hasattr(value, "__dict__"):
        return dict(vars(value))
    return {}


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def normalize_role(value: Any) -> str:
    return normalize_text(value).lower()


def is_tenant_role(role: Any) -> bool:
    return normalize_role(role) in TENANT_ROLES


def is_valid_status(value: Any) -> bool:
    return normalize_text(value) in TICKET_STATUSES


# ---------------------------------------------------------------------------
# 错误模型
# ---------------------------------------------------------------------------


@dataclass
class ErrorBody:
    code: str
    message: str = ""

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


@dataclass
class ErrorEnvelope:
    error: ErrorBody

    def to_dict(self) -> dict:
        return {"error": self.error.to_dict()}


class ServiceError(Exception):
    """业务/权限错误，携带固定的 error.code 与 HTTP 状态码。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        status: Optional[int] = None,
        details: Optional[dict] = None,
    ) -> None:
        self.code = code
        self.message = message or code
        self.status = int(status) if status is not None else int(ERROR_STATUS.get(code, 400))
        self.details = dict(details) if isinstance(details, dict) else {}
        super().__init__(f"{self.code}: {self.message}")

    # 兼容不同调用方的属性命名
    @property
    def http_status(self) -> int:
        return self.status

    @property
    def status_code(self) -> int:
        return self.status

    @property
    def error(self) -> dict:
        return self.to_error_body().to_dict()

    def to_error_body(self) -> ErrorBody:
        return ErrorBody(code=self.code, message=self.message)

    def to_dict(self) -> dict:
        payload = {"error": self.to_error_body().to_dict()}
        if self.details:
            payload["error"]["details"] = dict(self.details)
        return payload

    def __repr__(self) -> str:  # pragma: no cover - 便于调试
        return f"ServiceError(code={self.code!r}, status={self.status!r}, message={self.message!r})"


# ---------------------------------------------------------------------------
# 身份 / 权限模型
# ---------------------------------------------------------------------------


@dataclass
class Actor:
    id: str = ""
    user_id: str = ""
    tenant_id: Optional[str] = None
    role: str = ""

    def __post_init__(self) -> None:
        self.id = normalize_text(self.id)
        self.user_id = normalize_text(self.user_id) or self.id
        self.id = self.id or self.user_id
        tenant = normalize_text(self.tenant_id)
        self.tenant_id = tenant or None
        self.role = normalize_role(self.role)

    @property
    def is_platform_admin(self) -> bool:
        return self.role == ROLE_PLATFORM_ADMIN

    @property
    def is_tenant_admin(self) -> bool:
        return self.role == ROLE_TENANT_ADMIN

    @property
    def is_agent(self) -> bool:
        return self.role == ROLE_AGENT

    @property
    def is_employee(self) -> bool:
        return self.role == ROLE_EMPLOYEE

    @classmethod
    def from_dict(cls, data: Any) -> "Actor":
        payload = object_as_dict(data)
        user_id = normalize_text(payload.get("user_id")) or normalize_text(payload.get("id"))
        return cls(
            id=user_id,
            user_id=user_id,
            tenant_id=payload.get("tenant_id"),
            role=payload.get("role"),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "role": self.role,
        }


def parse_actor(actor: Any) -> Actor:
    """把入参 actor 归一化为 Actor；无法识别时抛出 401 UNAUTHENTICATED。"""
    if actor is None:
        raise ServiceError("UNAUTHENTICATED", "authentication required")
    if isinstance(actor, Actor):
        parsed = actor
    else:
        parsed = Actor.from_dict(actor)
    if not parsed.id or not parsed.role:
        raise ServiceError("UNAUTHENTICATED", "authentication required")
    if parsed.role not in ALL_ROLES:
        raise ServiceError("FORBIDDEN", "role is not allowed")
    if parsed.role != ROLE_PLATFORM_ADMIN and not parsed.tenant_id:
        raise ServiceError("UNAUTHENTICATED", "tenant context required")
    return parsed


# ---------------------------------------------------------------------------
# 租户 / 用户模型
# ---------------------------------------------------------------------------


@dataclass
class Tenant:
    id: str
    name: str
    created_at: str = ""

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "created_at": self.created_at}


@dataclass
class TenantSummary:
    id: str
    name: str
    ticket_count: int = 0
    created_at: str = ""
    user_count: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "ticket_count": int(self.ticket_count),
            "created_at": self.created_at,
            "user_count": int(self.user_count),
        }


@dataclass
class User:
    id: str
    tenant_id: Optional[str] = None
    username: str = ""
    role: str = ROLE_EMPLOYEE
    created_at: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.id,
            "tenant_id": self.tenant_id,
            "username": self.username,
            "role": self.role,
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# 工单范围模型（只暴露权限范围内的字段，不含内部评论等内容）
# ---------------------------------------------------------------------------


@dataclass
class TicketScope:
    id: str = ""
    tenant_id: Optional[str] = None
    created_by: str = ""
    assignee_id: Optional[str] = None
    status: str = ""
    title: str = ""
    description: str = ""
    version: int = 1

    @classmethod
    def from_ticket(cls, ticket: Any) -> "TicketScope":
        payload = object_as_dict(ticket)
        assignee = normalize_text(payload.get("assignee_id")) or None
        try:
            version = int(payload.get("version") or 1)
        except (TypeError, ValueError):
            version = 1
        return cls(
            id=normalize_text(payload.get("id")),
            tenant_id=normalize_text(payload.get("tenant_id")) or None,
            created_by=normalize_text(payload.get("created_by")),
            assignee_id=assignee,
            status=normalize_text(payload.get("status")),
            title=normalize_text(payload.get("title")),
            description=payload.get("description") if isinstance(payload.get("description"), str) else "",
            version=version,
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "created_by": self.created_by,
            "assignee_id": self.assignee_id,
            "status": self.status,
            "title": self.title,
            "description": self.description,
            "version": int(self.version),
        }


@dataclass
class TicketRef:
    id: str = ""
    tenant_id: Optional[str] = None
    status: str = ""
    assignee_id: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "status": self.status,
            "assignee_id": self.assignee_id,
        }


# ---------------------------------------------------------------------------
# 审计 / SLA / 统计模型
# ---------------------------------------------------------------------------


@dataclass
class AuditEntryCore:
    action: str = ""
    actor_id: str = ""
    ticket_id: Optional[str] = None
    created_at: str = ""

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "actor_id": self.actor_id,
            "ticket_id": self.ticket_id,
            "created_at": self.created_at,
        }


@dataclass
class AuditEntry(AuditEntryCore):
    id: str = ""
    tenant_id: Optional[str] = None
    details: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        payload = {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "action": self.action,
            "actor_id": self.actor_id,
            "ticket_id": self.ticket_id,
            "created_at": self.created_at,
            "details": dict(self.details),
        }
        return payload


@dataclass
class SlaSummary:
    ticket_id: str = ""
    priority: str = ""
    first_response_due_at: Optional[str] = None
    resolution_due_at: Optional[str] = None
    first_response_breached: bool = False
    resolution_breached: bool = False
    overdue: bool = False

    def to_dict(self) -> dict:
        return {
            "ticket_id": self.ticket_id,
            "priority": self.priority,
            "first_response_due_at": self.first_response_due_at,
            "resolution_due_at": self.resolution_due_at,
            "first_response_breached": bool(self.first_response_breached),
            "resolution_breached": bool(self.resolution_breached),
            "overdue": bool(self.overdue),
        }


@dataclass
class TenantSlaConfig:
    tenant_id: str = ""
    work_hours: dict = field(default_factory=dict)
    holidays: list = field(default_factory=list)
    policies: dict = field(default_factory=dict)
    alerts: list = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "tenant_id": self.tenant_id,
            "work_hours": dict(self.work_hours),
            "holidays": list(self.holidays),
            "policies": dict(self.policies),
            "alerts": list(self.alerts),
        }


@dataclass
class StatusCounts:
    new: int = 0
    open: int = 0
    pending: int = 0
    resolved: int = 0
    closed: int = 0

    @classmethod
    def from_iterable(cls, statuses) -> "StatusCounts":
        counts = cls()
        for status in statuses:
            name = normalize_text(status)
            if name in TICKET_STATUSES:
                setattr(counts, name, getattr(counts, name) + 1)
        return counts

    def to_dict(self) -> dict:
        return {name: int(getattr(self, name)) for name in TICKET_STATUSES}


@dataclass
class StatsOverview:
    total: int = 0
    by_status: StatusCounts = field(default_factory=StatusCounts)
    sla_overdue: int = 0

    def to_dict(self) -> dict:
        counts = self.by_status if isinstance(self.by_status, StatusCounts) else StatusCounts()
        return {
            "total": int(self.total),
            "by_status": counts.to_dict(),
            "sla_overdue": int(self.sla_overdue),
        }


__all__ = [
    "Actor",
    "ALL_ROLES",
    "AuditEntry",
    "AuditEntryCore",
    "DEFAULT_PAGE",
    "DEFAULT_PAGE_SIZE",
    "ERROR_STATUS",
    "ErrorBody",
    "ErrorEnvelope",
    "MAX_PAGE_SIZE",
    "OPERATION_VIEW",
    "ROLE_AGENT",
    "ROLE_EMPLOYEE",
    "ROLE_PLATFORM_ADMIN",
    "ROLE_TENANT_ADMIN",
    "ServiceError",
    "SlaSummary",
    "StatsOverview",
    "StatusCounts",
    "TENANT_ROLES",
    "TENANTS_FILE",
    "TICKET_STATUSES",
    "TICKETS_FILE",
    "Tenant",
    "TenantSlaConfig",
    "TenantSummary",
    "TicketRef",
    "TicketScope",
    "USERS_FILE",
    "User",
    "is_tenant_role",
    "is_valid_status",
    "normalize_role",
    "normalize_text",
    "object_as_dict",
    "parse_actor",
]
