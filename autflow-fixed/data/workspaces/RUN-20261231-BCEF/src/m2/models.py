"""M2 商品发布与审核：数据模型与校验。

所有金额以整数分记录与比较，禁止浮点。
时间统一使用项目业务时间 APP_NOW（ISO8601 字符串）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any

CATEGORIES = ("BOOK", "ELECTRONICS", "DAILY", "OTHER")

STATUS_PENDING = "PENDING"
STATUS_BIDDING = "BIDDING"
STATUS_REJECTED = "REJECTED"
STATUS_ENDED = "ENDED"
STATUS_SOLD = "SOLD"
STATUS_CLOSED = "CLOSED"

ITEM_STATUSES = (
    STATUS_PENDING,
    STATUS_BIDDING,
    STATUS_REJECTED,
    STATUS_ENDED,
    STATUS_SOLD,
    STATUS_CLOSED,
)

TITLE_MIN_LEN = 1
TITLE_MAX_LEN = 100
DESC_MIN_LEN = 1
DESC_MAX_LEN = 2000
REASON_MAX_LEN = 500


class ValidationError(ValueError):
    """输入校验失败，对应 HTTP 400。"""

    def __init__(self, message: str, field_name: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field_name = field_name


class NotFoundError(LookupError):
    """资源不存在或对当前访问者不可见，对应 HTTP 404。"""

    def __init__(self, message: str = "资源不存在") -> None:
        super().__init__(message)
        self.message = message


class ForbiddenError(PermissionError):
    """越权访问，对应 HTTP 403。"""

    def __init__(self, message: str = "无权访问") -> None:
        super().__init__(message)
        self.message = message


class ConflictError(RuntimeError):
    """状态冲突，对应 HTTP 409。"""

    def __init__(self, message: str = "状态冲突") -> None:
        super().__init__(message)
        self.message = message


_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$"
)


def parse_time(value: Any) -> datetime:
    """把 ISO8601 字符串解析为带时区的 datetime（UTC）。"""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or not _ISO_RE.match(text):
            raise ValidationError("时间格式非法，需为 ISO8601 字符串", "endTime")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:  # pragma: no cover - 正则已过滤
            raise ValidationError("时间格式非法，需为 ISO8601 字符串", "endTime") from exc
    else:
        raise ValidationError("时间格式非法，需为 ISO8601 字符串", "endTime")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso(now: str | None = None) -> str:
    """返回业务时间字符串；未提供时使用当前 UTC 时间。"""
    if now is None:
        return format_time(datetime.now(timezone.utc))
    return format_time(parse_time(now))


def _require_text(payload: dict, key: str, min_len: int, max_len: int) -> str:
    if key not in payload:
        raise ValidationError(f"{key} 必填", key)
    value = payload.get(key)
    if not isinstance(value, str):
        raise ValidationError(f"{key} 必须为字符串", key)
    text = value.strip()
    if len(text) < min_len:
        raise ValidationError(f"{key} 长度不能少于 {min_len} 个字符", key)
    if len(text) > max_len:
        raise ValidationError(f"{key} 长度不能超过 {max_len} 个字符", key)
    return text


def _require_positive_int(payload: dict, key: str) -> int:
    if key not in payload:
        raise ValidationError(f"{key} 必填", key)
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{key} 必须为正整数（单位：分）", key)
    if value <= 0:
        raise ValidationError(f"{key} 必须为正整数（单位：分）", key)
    return int(value)


@dataclass
class Item:
    """商品实体。金额字段均为整数分。"""

    id: str
    ownerId: str
    title: str
    description: str
    category: str
    startPriceCents: int
    minIncrementCents: int
    endTime: str
    status: str = STATUS_PENDING
    currentPriceCents: int = 0
    bidCount: int = 0
    highestBidderId: str | None = None
    rejectReason: str | None = None
    reviewedBy: str | None = None
    reviewedAt: str | None = None
    createdAt: str = ""
    updatedAt: str = ""
    statusHistory: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Item":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in known}
        filtered.setdefault("statusHistory", [])
        return cls(**filtered)

    def public_dict(self) -> dict:
        """对外响应体（不含内部审核备注之外的敏感信息）。"""
        return {
            "id": self.id,
            "ownerId": self.ownerId,
            "title": self.title,
            "description": self.description,
            "category": self.category,
            "startPriceCents": int(self.startPriceCents),
            "minIncrementCents": int(self.minIncrementCents),
            "currentPriceCents": int(self.currentPriceCents),
            "bidCount": int(self.bidCount),
            "highestBidderId": self.highestBidderId,
            "endTime": self.endTime,
            "status": self.status,
            "rejectReason": self.rejectReason,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }


@dataclass
class Audit:
    """审计记录。"""

    id: str
    action: str
    actorId: str
    actorRole: str
    targetType: str
    targetId: str
    detail: dict = field(default_factory=dict)
    createdAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Audit":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in data.items() if k in known}
        filtered.setdefault("detail", {})
        return cls(**filtered)


def validate_create_payload(payload: Any, now: str) -> dict:
    """校验创建商品请求体，返回规范化后的字段字典。"""
    if not isinstance(payload, dict):
        raise ValidationError("请求体必须为 JSON 对象")

    title = _require_text(payload, "title", TITLE_MIN_LEN, TITLE_MAX_LEN)
    description = _require_text(payload, "description", DESC_MIN_LEN, DESC_MAX_LEN)

    category = payload.get("category")
    if not isinstance(category, str) or category.strip().upper() not in CATEGORIES:
        raise ValidationError(
            "category 必须为 BOOK/ELECTRONICS/DAILY/OTHER 之一", "category"
        )
    category = category.strip().upper()

    start_price = _require_positive_int(payload, "startPriceCents")
    min_increment = _require_positive_int(payload, "minIncrementCents")

    if "endTime" not in payload:
        raise ValidationError("endTime 必填", "endTime")
    end_dt = parse_time(payload.get("endTime"))
    now_dt = parse_time(now)
    if end_dt <= now_dt:
        raise ValidationError("endTime 必须晚于当前业务时间 APP_NOW", "endTime")

    return {
        "title": title,
        "description": description,
        "category": category,
        "startPriceCents": start_price,
        "minIncrementCents": min_increment,
        "endTime": format_time(end_dt),
    }


def validate_reject_reason(reason: Any) -> str:
    if reason is None:
        raise ValidationError("拒绝原因必填", "reason")
    if not isinstance(reason, str):
        raise ValidationError("拒绝原因必须为字符串", "reason")
    text = reason.strip()
    if not text:
        raise ValidationError("拒绝原因必填", "reason")
    if len(text) > REASON_MAX_LEN:
        raise ValidationError(f"拒绝原因长度不能超过 {REASON_MAX_LEN} 个字符", "reason")
    return text
