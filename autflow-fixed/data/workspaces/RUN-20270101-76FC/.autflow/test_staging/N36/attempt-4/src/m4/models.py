"""M4「评论、首次响应与客户可见性」数据模型与校验工具。

只使用 Python 标准库；所有时间均为 UTC ISO8601 且以 Z 结尾。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

UTC_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

VALID_PRIORITIES = ("P1", "P2", "P3", "P4")
VALID_STATUSES = ("new", "open", "pending", "resolved", "closed")
VALID_VISIBILITIES = ("public", "internal")
VALID_ROLES = ("employee", "agent", "tenant_admin", "platform_admin")
STAFF_ROLES = ("agent", "tenant_admin")
RESOLVABLE_STATUSES = ("open", "pending")

STANDARD_TICKET_FIELDS = (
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
    "resolved_at",
    "resolution_note",
    "created_at",
    "updated_at",
)


class ModelValidationError(ValueError):
    """模型字段校验失败（由 service 层转换为 VALIDATION_ERROR）。"""


def utc_now_string(moment: datetime | None = None) -> str:
    """返回 UTC ISO8601（以 Z 结尾）字符串。"""
    current = moment or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc).strftime(UTC_ISO_FORMAT)


def normalize_timestamp(value: Any) -> str:
    """把 datetime 或 ISO8601 字符串统一为 UTC ISO8601（Z 结尾）。"""
    if isinstance(value, datetime):
        return utc_now_string(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ModelValidationError("时间字段不能为空")
        candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError as exc:
            raise ModelValidationError(f"非法的时间格式: {value!r}") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return utc_now_string(parsed)
    raise ModelValidationError(f"非法的时间类型: {type(value)!r}")


def is_utc_iso(value: Any) -> bool:
    """判断值是否为以 Z 结尾的 UTC ISO8601 字符串。"""
    if not isinstance(value, str) or not value.endswith("Z"):
        return False
    try:
        normalize_timestamp(value)
    except ModelValidationError:
        return False
    return True


def validate_comment_body(body: Any) -> str:
    """评论正文校验：必须为非空字符串。"""
    if not isinstance(body, str):
        raise ModelValidationError("body 必须为字符串")
    text = body.strip()
    if not text:
        raise ModelValidationError("body 不能为空")
    return text


def normalize_visibility(visibility: Any) -> str:
    """评论可见性枚举校验，默认 public。"""
    if visibility is None:
        return "public"
    if not isinstance(visibility, str):
        raise ModelValidationError("visibility 必须为字符串")
    value = visibility.strip().lower() or "public"
    if value not in VALID_VISIBILITIES:
        raise ModelValidationError(f"visibility 仅支持 {list(VALID_VISIBILITIES)}")
    return value


def validate_comment_fields(body: Any, visibility: Any = "public") -> tuple[str, str]:
    """同时校验评论正文与可见性，返回规范化后的 (body, visibility)。"""
    return validate_comment_body(body), normalize_visibility(visibility)


def validate_resolution_note(note: Any) -> str:
    """解决说明校验：必须为非空字符串。"""
    if not isinstance(note, str):
        raise ModelValidationError("resolution_note 必须为字符串")
    text = note.strip()
    if not text:
        raise ModelValidationError("resolution_note 不能为空")
    return text


def comment_visible_to_role(comment: Any, role: str) -> bool:
    """按角色判定评论可见性：员工仅可见 public 评论，坐席/租户管理员可见全部。"""
    if isinstance(comment, dict):
        visibility = str(comment.get("visibility") or "public")
    elif isinstance(comment, Comment):
        visibility = str(comment.visibility or "public")
    else:
        visibility = str(getattr(comment, "visibility", "public") or "public")
    visibility = visibility.strip().lower()
    if role in STAFF_ROLES:
        return True
    return visibility == "public"


@dataclass
class Comment:
    """工单评论，嵌入 data/tickets.json 的 ticket.comments 数组。"""

    id: str
    ticket_id: str
    tenant_id: str
    author_id: str
    author_role: str
    body: str
    visibility: str = "public"
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ticket_id": self.ticket_id,
            "tenant_id": self.tenant_id,
            "author_id": self.author_id,
            "author_role": self.author_role,
            "body": self.body,
            "visibility": self.visibility,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Comment":
        payload = dict(data or {})
        return cls(
            id=str(payload.get("id") or ""),
            ticket_id=str(payload.get("ticket_id") or ""),
            tenant_id=str(payload.get("tenant_id") or ""),
            author_id=str(payload.get("author_id") or ""),
            author_role=str(payload.get("author_role") or "employee"),
            body=str(payload.get("body") or ""),
            visibility=str(payload.get("visibility") or "public"),
            created_at=str(payload.get("created_at") or ""),
        )


@dataclass
class TicketRecord:
    """data/tickets.json 中的工单存储对象，字段沿用共享存储约定。"""

    id: str
    tenant_id: str
    title: str = ""
    description: str = ""
    priority: str = "P3"
    status: str = "new"
    created_by: str = ""
    assignee_id: str | None = None
    version: int = 1
    first_response_due_at: str | None = None
    resolution_due_at: str | None = None
    first_response_at: str | None = None
    resolved_at: str | None = None
    resolution_note: str | None = None
    created_at: str = ""
    updated_at: str = ""
    comments: list[Comment] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.extra)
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
                "resolved_at": self.resolved_at,
                "resolution_note": self.resolution_note,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "comments": [comment.to_dict() for comment in self.comments],
            }
        )
        return data

    @classmethod
    def from_dict(cls, data: Any) -> "TicketRecord":
        raw = dict(data or {})
        extra = {k: v for k, v in raw.items() if k not in STANDARD_TICKET_FIELDS and k != "comments"}
        raw_comments = raw.get("comments")
        comments: list[Comment] = []
        if isinstance(raw_comments, list):
            comments = [c if isinstance(c, Comment) else Comment.from_dict(c) for c in raw_comments]
        try:
            version = int(raw.get("version")) if raw.get("version") is not None else 1
        except (TypeError, ValueError):
            version = 1
        return cls(
            id=str(raw.get("id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            title=str(raw.get("title") or ""),
            description=str(raw.get("description") or ""),
            priority=str(raw.get("priority") or "P3"),
            status=str(raw.get("status") or "new"),
            created_by=str(raw.get("created_by") or ""),
            assignee_id=raw.get("assignee_id"),
            version=version,
            first_response_due_at=raw.get("first_response_due_at"),
            resolution_due_at=raw.get("resolution_due_at"),
            first_response_at=raw.get("first_response_at"),
            resolved_at=raw.get("resolved_at"),
            resolution_note=raw.get("resolution_note"),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            comments=comments,
            extra=extra,
        )


@dataclass
class TicketDetail:
    """GET /api/tickets/{ticketId} 返回的工单详情，comments 已按 actor 可见性过滤。"""

    id: str
    tenant_id: str
    title: str = ""
    description: str = ""
    priority: str = "P3"
    status: str = "new"
    created_by: str = ""
    assignee_id: str | None = None
    version: int = 1
    first_response_due_at: str | None = None
    resolution_due_at: str | None = None
    first_response_at: str | None = None
    resolved_at: str | None = None
    resolution_note: str | None = None
    created_at: str = ""
    updated_at: str = ""
    comments: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.extra)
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
                "resolved_at": self.resolved_at,
                "resolution_note": self.resolution_note,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "comments": [
                    c if isinstance(c, dict) else Comment.from_dict(c).to_dict()
                    for c in self.comments
                ],
            }
        )
        return data

    @classmethod
    def from_record(
        cls, record: Any, comments: list[Any] | None = None
    ) -> "TicketDetail":
        raw = dict(record or {})
        extra = {k: v for k, v in raw.items() if k not in STANDARD_TICKET_FIELDS and k != "comments"}
        source_comments = comments if comments is not None else raw.get("comments")
        normalized: list[dict[str, Any]] = []
        if isinstance(source_comments, list):
            for item in source_comments:
                normalized.append(
                    item if isinstance(item, dict) else Comment.from_dict(item).to_dict()
                )
        try:
            version = int(raw.get("version")) if raw.get("version") is not None else 1
        except (TypeError, ValueError):
            version = 1
        return cls(
            id=str(raw.get("id") or ""),
            tenant_id=str(raw.get("tenant_id") or ""),
            title=str(raw.get("title") or ""),
            description=str(raw.get("description") or ""),
            priority=str(raw.get("priority") or "P3"),
            status=str(raw.get("status") or "new"),
            created_by=str(raw.get("created_by") or ""),
            assignee_id=raw.get("assignee_id"),
            version=version,
            first_response_due_at=raw.get("first_response_due_at"),
            resolution_due_at=raw.get("resolution_due_at"),
            first_response_at=raw.get("first_response_at"),
            resolved_at=raw.get("resolved_at"),
            resolution_note=raw.get("resolution_note"),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            comments=normalized,
            extra=extra,
        )


__all__ = [
    "Comment",
    "ModelValidationError",
    "RESOLVABLE_STATUSES",
    "STAFF_ROLES",
    "STANDARD_TICKET_FIELDS",
    "TicketDetail",
    "TicketRecord",
    "UTC_ISO_FORMAT",
    "VALID_PRIORITIES",
    "VALID_ROLES",
    "VALID_STATUSES",
    "VALID_VISIBILITIES",
    "comment_visible_to_role",
    "is_utc_iso",
    "normalize_timestamp",
    "normalize_visibility",
    "utc_now_string",
    "validate_comment_body",
    "validate_comment_fields",
    "validate_resolution_note",
]
