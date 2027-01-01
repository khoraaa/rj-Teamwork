"""M3 数据模型与校验：工单流转、版本冲突与并发解决。

本模块只依赖 Python 标准库，提供：
- 冻结的状态枚举与合法流转表
- 统一错误类型 M3Error（携带固定 error.code 与 HTTP 状态码）
- 工单模型 Ticket（dict 读写友好，保留未知扩展字段）
- 业务时间（APP_NOW）与优先级/角色校验辅助函数
"""
from __future__ import annotations

import datetime as _dt
import os
from typing import Any

# ---------------------------------------------------------------- 冻结枚举
STATUS_NEW = "new"
STATUS_OPEN = "open"
STATUS_PENDING = "pending"
STATUS_RESOLVED = "resolved"
STATUS_CLOSED = "closed"
STATUSES = (STATUS_NEW, STATUS_OPEN, STATUS_PENDING, STATUS_RESOLVED, STATUS_CLOSED)

PRIORITY_P1 = "P1"
PRIORITY_P2 = "P2"
PRIORITY_P3 = "P3"
PRIORITY_P4 = "P4"
PRIORITIES = (PRIORITY_P1, PRIORITY_P2, PRIORITY_P3, PRIORITY_P4)

ROLE_EMPLOYEE = "employee"
ROLE_AGENT = "agent"
ROLE_TENANT_ADMIN = "tenant_admin"
ROLE_PLATFORM_ADMIN = "platform_admin"
ROLES = (ROLE_EMPLOYEE, ROLE_AGENT, ROLE_TENANT_ADMIN, ROLE_PLATFORM_ADMIN)

_ROLE_ALIASES = {
    "employee": ROLE_EMPLOYEE,
    "requester": ROLE_EMPLOYEE,
    "reporter": ROLE_EMPLOYEE,
    "customer": ROLE_EMPLOYEE,
    "user": ROLE_EMPLOYEE,
    "agent": ROLE_AGENT,
    "staff": ROLE_AGENT,
    "tenant_agent": ROLE_AGENT,
    "tenant-admin": ROLE_TENANT_ADMIN,
    "tenantadmin": ROLE_TENANT_ADMIN,
    "tenant_admin": ROLE_TENANT_ADMIN,
    "admin": ROLE_TENANT_ADMIN,
    "tenant_manager": ROLE_TENANT_ADMIN,
    "platform_admin": ROLE_PLATFORM_ADMIN,
    "platform-admin": ROLE_PLATFORM_ADMIN,
    "platformadmin": ROLE_PLATFORM_ADMIN,
    "super_admin": ROLE_PLATFORM_ADMIN,
}

# ---------------------------------------------------------------- 错误语义
ERROR_UNAUTHENTICATED = "UNAUTHENTICATED"
ERROR_FORBIDDEN = "FORBIDDEN"
ERROR_NOT_FOUND = "NOT_FOUND"
ERROR_INVALID_TRANSITION = "INVALID_TRANSITION"
ERROR_VERSION_CONFLICT = "VERSION_CONFLICT"
ERROR_VALIDATION_ERROR = "VALIDATION_ERROR"

ERROR_STATUS = {
    ERROR_UNAUTHENTICATED: 401,
    ERROR_FORBIDDEN: 403,
    ERROR_NOT_FOUND: 404,
    ERROR_INVALID_TRANSITION: 409,
    ERROR_VERSION_CONFLICT: 409,
    ERROR_VALIDATION_ERROR: 400,
}

# 冻结流转表：new→open→pending↔open→resolved→closed 及 resolved/closed→open
TRANSITIONS = {
    STATUS_NEW: (STATUS_OPEN,),
    STATUS_OPEN: (STATUS_PENDING, STATUS_RESOLVED),
    STATUS_PENDING: (STATUS_OPEN,),
    STATUS_RESOLVED: (STATUS_CLOSED, STATUS_OPEN),
    STATUS_CLOSED: (STATUS_OPEN,),
}


class M3Error(Exception):
    """M3 模块统一错误：携带固定 error.code 与对应 HTTP 状态码。"""

    def __init__(self, code: str, message: str = "", status: int | None = None) -> None:
        self.code = str(code)
        self.message = message or str(code)
        self.status = int(status if status is not None else ERROR_STATUS.get(self.code, 400))
        super().__init__(self.message)

    @property
    def status_code(self) -> int:
        return self.status

    @property
    def http_status(self) -> int:
        return self.status

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"M3Error(code={self.code!r}, status={self.status}, message={self.message!r})"


# ---------------------------------------------------------------- 业务时间
def utc_now_iso() -> str:
    """当前 UTC 时间，ISO8601 且以 Z 结尾。"""
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def resolve_now(now: str | None = None) -> str:
    """统一业务时间：显式 now > 环境变量 APP_NOW > 系统 UTC 时间。"""
    if now is not None and str(now).strip():
        return str(now).strip()
    env_now = os.environ.get("APP_NOW", "").strip()
    if env_now:
        return env_now
    return utc_now_iso()


# ---------------------------------------------------------------- 校验辅助
def normalize_role(role: Any) -> str:
    """把角色别名归一到冻结角色名；未知角色原样小写返回。"""
    text = str(role or "").strip().lower()
    if not text:
        return ""
    return _ROLE_ALIASES.get(text, text)


def normalize_status(status: Any) -> str:
    return str(status or "").strip().lower()


def can_transition(current: Any, target: Any) -> bool:
    """判断 current -> target 是否为合法流转。"""
    cur = normalize_status(current)
    nxt = normalize_status(target)
    return nxt in TRANSITIONS.get(cur, ())


def validate_transition(current: Any, target: Any) -> None:
    """校验流转合法性，非法流转抛出 409 INVALID_TRANSITION。"""
    cur = normalize_status(current)
    nxt = normalize_status(target)
    if cur not in TRANSITIONS:
        raise M3Error(ERROR_INVALID_TRANSITION, f"未知的工单状态：{current}", 409)
    if nxt not in TRANSITIONS.get(cur, ()):
        raise M3Error(
            ERROR_INVALID_TRANSITION,
            f"不允许从 {cur} 流转到 {nxt}",
            409,
        )


def normalize_priority(priority: Any, default: str = PRIORITY_P3) -> str:
    """归一优先级；空值取默认，非法值抛 400 VALIDATION_ERROR。"""
    if priority is None or str(priority).strip() == "":
        return default
    text = str(priority).strip().upper()
    if text not in PRIORITIES:
        raise M3Error(ERROR_VALIDATION_ERROR, f"非法优先级：{priority}", 400)
    return text


def require_resolution_note(resolution_note: Any) -> str:
    """解决说明必填，缺失或空白抛 400 VALIDATION_ERROR。"""
    if not isinstance(resolution_note, str) or not resolution_note.strip():
        raise M3Error(ERROR_VALIDATION_ERROR, "解决工单必须填写 resolution_note", 400)
    return resolution_note.strip()


def to_version(value: Any, default: int = 1) -> int:
    """把版本号规范成整数；非法值抛 400 VALIDATION_ERROR。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        raise M3Error(ERROR_VALIDATION_ERROR, "version 必须是整数", 400)
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        raise M3Error(ERROR_VALIDATION_ERROR, "version 必须是整数", 400)
    return parsed


# ---------------------------------------------------------------- 工单模型
_TICKET_FIELDS = (
    "id",
    "tenant_id",
    "title",
    "description",
    "priority",
    "status",
    "created_by",
    "assignee_id",
    "version",
    "created_at",
    "updated_at",
    "first_response_due_at",
    "resolution_due_at",
    "first_responded_at",
    "resolved_at",
    "closed_at",
    "resolution_note",
)


class Ticket:
    """工单模型：属性访问 + dict 访问双兼容，未知扩展字段原样保留。"""

    STATUSES = STATUSES
    TRANSITIONS = TRANSITIONS
    PRIORITIES = PRIORITIES
    FIELDS = _TICKET_FIELDS

    def __init__(
        self,
        id: str = "",
        tenant_id: str = "",
        title: str = "",
        description: str = "",
        priority: str = PRIORITY_P3,
        status: str = STATUS_NEW,
        created_by: str = "",
        assignee_id: str | None = None,
        version: int = 1,
        created_at: str = "",
        updated_at: str = "",
        first_response_due_at: str | None = None,
        resolution_due_at: str | None = None,
        first_responded_at: str | None = None,
        resolved_at: str | None = None,
        closed_at: str | None = None,
        resolution_note: str | None = None,
        **extra: Any,
    ) -> None:
        self.id = str(id)
        self.tenant_id = str(tenant_id)
        self.title = str(title)
        self.description = str(description)
        self.priority = str(priority or PRIORITY_P3)
        self.status = normalize_status(status) or STATUS_NEW
        self.created_by = str(created_by)
        self.assignee_id = assignee_id
        self.version = to_version(version, 1)
        self.created_at = str(created_at or "")
        self.updated_at = str(updated_at or "")
        self.first_response_due_at = first_response_due_at
        self.resolution_due_at = resolution_due_at
        self.first_responded_at = first_responded_at
        self.resolved_at = resolved_at
        self.closed_at = closed_at
        self.resolution_note = resolution_note
        self.extra = dict(extra)

    # -------------------------------------------------- 构造/序列化
    @classmethod
    def from_dict(cls, data: dict) -> "Ticket":
        payload = dict(data or {})
        known = {name: payload.pop(name) for name in _TICKET_FIELDS if name in payload}
        return cls(**known, **payload)

    def to_dict(self) -> dict:
        data = {name: getattr(self, name) for name in _TICKET_FIELDS}
        data.update(self.extra)
        return data

    # -------------------------------------------------- dict 兼容
    def __getitem__(self, key: str) -> Any:
        if key in _TICKET_FIELDS:
            return getattr(self, key)
        if key in self.extra:
            return self.extra[key]
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        if key in _TICKET_FIELDS:
            setattr(self, key, value)
        else:
            self.extra[key] = value

    def __contains__(self, key: object) -> bool:
        return key in _TICKET_FIELDS or key in self.extra

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def keys(self) -> list:
        return list(self.to_dict().keys())

    # -------------------------------------------------- 便捷属性
    @property
    def current_version(self) -> int:
        return to_version(self.version, 1)

    @property
    def is_staff(self) -> bool:
        return bool(self.assignee_id)

    def can_go(self, target: str) -> bool:
        return can_transition(self.status, target)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Ticket):
            return self.to_dict() == other.to_dict()
        if isinstance(other, dict):
            return self.to_dict() == other
        return NotImplemented

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"Ticket(id={self.id!r}, status={self.status!r}, version={self.version!r})"


__all__ = [
    "STATUS_NEW",
    "STATUS_OPEN",
    "STATUS_PENDING",
    "STATUS_RESOLVED",
    "STATUS_CLOSED",
    "STATUSES",
    "PRIORITY_P1",
    "PRIORITY_P2",
    "PRIORITY_P3",
    "PRIORITY_P4",
    "PRIORITIES",
    "ROLE_EMPLOYEE",
    "ROLE_AGENT",
    "ROLE_TENANT_ADMIN",
    "ROLE_PLATFORM_ADMIN",
    "ROLES",
    "ERROR_UNAUTHENTICATED",
    "ERROR_FORBIDDEN",
    "ERROR_NOT_FOUND",
    "ERROR_INVALID_TRANSITION",
    "ERROR_VERSION_CONFLICT",
    "ERROR_VALIDATION_ERROR",
    "ERROR_STATUS",
    "TRANSITIONS",
    "M3Error",
    "Ticket",
    "utc_now_iso",
    "resolve_now",
    "normalize_role",
    "normalize_status",
    "normalize_priority",
    "can_transition",
    "validate_transition",
    "require_resolution_note",
    "to_version",
]
