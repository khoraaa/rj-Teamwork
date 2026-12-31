"""M7 评价与争议处理：数据模型与校验。

所有金额字段均为整数分；时间字段为 ISO8601 字符串，比较统一使用业务时间 APP_NOW。
"""
from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------- 常量

REVIEW_MIN_RATING = 1
REVIEW_MAX_RATING = 5
REVIEW_CONTENT_MAX_LEN = 1000

DISPUTE_REASON_MIN_LEN = 1
DISPUTE_REASON_MAX_LEN = 1000

DISPUTE_STATUS_OPEN = "OPEN"
DISPUTE_STATUS_RESOLVED = "RESOLVED"
DISPUTE_STATUSES = (DISPUTE_STATUS_OPEN, DISPUTE_STATUS_RESOLVED)

DECISION_REFUND = "REFUND"
DECISION_RELEASE = "RELEASE"
DECISION_REJECT = "REJECT"
DECISIONS = (DECISION_REFUND, DECISION_RELEASE, DECISION_REJECT)

ORDER_STATUS_PENDING_PAYMENT = "PENDING_PAYMENT"
ORDER_STATUS_PAID = "PAID"
ORDER_STATUS_COMPLETED = "COMPLETED"
ORDER_STATUS_REFUNDED = "REFUNDED"
ORDER_STATUS_CANCELLED = "CANCELLED"

# 订单处于这些状态后不得再发起争议，也不得再评价
ORDER_TERMINAL_STATUSES = (ORDER_STATUS_COMPLETED, ORDER_STATUS_REFUNDED)

ROLE_STUDENT = "STUDENT"
ROLE_ADMIN = "ADMIN"

# 争议发起方在订单中的身份（设计文档 entities.Dispute.initiatorRole）
INITIATOR_ROLE_BUYER = "BUYER"
INITIATOR_ROLE_SELLER = "SELLER"
INITIATOR_ROLES = (INITIATOR_ROLE_BUYER, INITIATOR_ROLE_SELLER)

_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$"
)


# ---------------------------------------------------------------- 异常


class ValidationError(ValueError):
    """输入校验失败（对应 HTTP 400）。"""


class ForbiddenError(PermissionError):
    """越权操作（对应 HTTP 403）。"""


class NotFoundError(LookupError):
    """资源不存在或不可见（对应 HTTP 404）。"""


class ConflictError(RuntimeError):
    """状态冲突（对应 HTTP 409）。"""


# ---------------------------------------------------------------- 工具


def is_int(value: Any) -> bool:
    """严格整数判断：bool 不算整数，浮点数不算整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def require_int(value: Any, field: str) -> int:
    if not is_int(value):
        raise ValidationError(f"{field} 必须为整数")
    return int(value)


def require_str(value: Any, field: str, *, min_len: int = 1, max_len: int = 2000) -> str:
    if not isinstance(value, str):
        raise ValidationError(f"{field} 必须为字符串")
    text = value.strip()
    if len(text) < min_len:
        raise ValidationError(f"{field} 不能为空")
    if len(text) > max_len:
        raise ValidationError(f"{field} 长度不能超过 {max_len}")
    return text


def normalize_time(value: Any, field: str = "now") -> str:
    if not isinstance(value, str) or not _ISO_RE.match(value.strip()):
        raise ValidationError(f"{field} 必须为 ISO8601 时间字符串")
    return value.strip()


def validate_rating(rating: Any) -> int:
    if not is_int(rating):
        raise ValidationError("rating 必须为 1 到 5 的整数")
    if rating < REVIEW_MIN_RATING or rating > REVIEW_MAX_RATING:
        raise ValidationError("rating 必须为 1 到 5 的整数")
    return int(rating)


def validate_content(content: Any) -> str:
    if content is None:
        return ""
    if not isinstance(content, str):
        raise ValidationError("content 必须为字符串")
    text = content.strip()
    if len(text) > REVIEW_CONTENT_MAX_LEN:
        raise ValidationError(f"content 长度不能超过 {REVIEW_CONTENT_MAX_LEN}")
    return text


def validate_reason(reason: Any) -> str:
    return require_str(
        reason,
        "reason",
        min_len=DISPUTE_REASON_MIN_LEN,
        max_len=DISPUTE_REASON_MAX_LEN,
    )


def validate_decision(decision: Any) -> str:
    if not isinstance(decision, str):
        raise ValidationError("decision 必须为 REFUND/RELEASE/REJECT 之一")
    value = decision.strip().upper()
    if value not in DECISIONS:
        raise ValidationError("decision 必须为 REFUND/RELEASE/REJECT 之一")
    return value


def validate_initiator_role(role: Any) -> str:
    if not isinstance(role, str):
        raise ValidationError("initiatorRole 必须为 BUYER/SELLER 之一")
    value = role.strip().upper()
    if value not in INITIATOR_ROLES:
        raise ValidationError("initiatorRole 必须为 BUYER/SELLER 之一")
    return value


def validate_dispute_status(status: Any) -> str | None:
    if status is None:
        return None
    if not isinstance(status, str):
        raise ValidationError("status 必须为 OPEN/RESOLVED 之一")
    value = status.strip().upper()
    if value not in DISPUTE_STATUSES:
        raise ValidationError("status 必须为 OPEN/RESOLVED 之一")
    return value


# ---------------------------------------------------------------- 模型


class Review:
    """订单评价。一个订单最多一条评价。"""

    __slots__ = (
        "id",
        "order_id",
        "item_id",
        "reviewer_id",
        "reviewee_id",
        "rating",
        "content",
        "created_at",
    )

    def __init__(
        self,
        id: str,
        order_id: str,
        item_id: str,
        reviewer_id: str,
        reviewee_id: str,
        rating: int,
        content: str,
        created_at: str,
    ) -> None:
        self.id = id
        self.order_id = order_id
        self.item_id = item_id
        self.reviewer_id = reviewer_id
        self.reviewee_id = reviewee_id
        self.rating = validate_rating(rating)
        self.content = validate_content(content)
        self.created_at = normalize_time(created_at, "created_at")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "orderId": self.order_id,
            "itemId": self.item_id,
            "reviewerId": self.reviewer_id,
            "revieweeId": self.reviewee_id,
            "rating": self.rating,
            "content": self.content,
            "createdAt": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Review":
        return cls(
            id=str(data.get("id", "")),
            order_id=str(data.get("orderId", "")),
            item_id=str(data.get("itemId", "")),
            reviewer_id=str(data.get("reviewerId", "")),
            reviewee_id=str(data.get("revieweeId", "")),
            rating=data.get("rating", 0),
            content=data.get("content", ""),
            created_at=str(data.get("createdAt", "")),
        )

    @classmethod
    def build(
        cls,
        review_id: str,
        order: "Order",
        actor_id: str,
        rating: Any,
        content: Any,
        now: str,
    ) -> "Review":
        return cls(
            id=review_id,
            order_id=order.id,
            item_id=order.item_id,
            reviewer_id=actor_id,
            reviewee_id=order.seller_id,
            rating=validate_rating(rating),
            content=validate_content(content),
            created_at=normalize_time(now, "now"),
        )


class Dispute:
    """订单争议。同一订单同一时间只能有一个 OPEN 争议。"""

    __slots__ = (
        "id",
        "order_id",
        "item_id",
        "buyer_id",
        "seller_id",
        "initiator_id",
        "initiator_role",
        "reason",
        "status",
        "decision",
        "resolution_note",
        "resolved_by",
        "created_at",
        "resolved_at",
    )

    def __init__(
        self,
        id: str,
        order_id: str,
        item_id: str,
        buyer_id: str,
        seller_id: str,
        initiator_id: str,
        initiator_role: str,
        reason: str,
        status: str = DISPUTE_STATUS_OPEN,
        decision: str | None = None,
        resolution_note: str | None = None,
        resolved_by: str | None = None,
        created_at: str = "",
        resolved_at: str | None = None,
    ) -> None:
        self.id = id
        self.order_id = order_id
        self.item_id = item_id
        self.buyer_id = buyer_id
        self.seller_id = seller_id
        self.initiator_id = initiator_id
        self.initiator_role = validate_initiator_role(initiator_role)
        self.reason = validate_reason(reason)
        self.status = validate_dispute_status(status) or DISPUTE_STATUS_OPEN
        self.decision = decision
        self.resolution_note = resolution_note
        self.resolved_by = resolved_by
        self.created_at = normalize_time(created_at, "created_at")
        self.resolved_at = resolved_at

    @property
    def is_open(self) -> bool:
        return self.status == DISPUTE_STATUS_OPEN

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "orderId": self.order_id,
            "itemId": self.item_id,
            "buyerId": self.buyer_id,
            "sellerId": self.seller_id,
            "initiatorId": self.initiator_id,
            "initiatorRole": self.initiator_role,
            "reason": self.reason,
            "status": self.status,
            "decision": self.decision,
            "resolutionNote": self.resolution_note,
            "resolvedBy": self.resolved_by,
            "createdAt": self.created_at,
            "resolvedAt": self.resolved_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Dispute":
        return cls(
            id=str(data.get("id", "")),
            order_id=str(data.get("orderId", "")),
            item_id=str(data.get("itemId", "")),
            buyer_id=str(data.get("buyerId", "")),
            seller_id=str(data.get("sellerId", "")),
            initiator_id=str(data.get("initiatorId", "")),
            initiator_role=str(data.get("initiatorRole", "")),
            reason=data.get("reason", ""),
            status=data.get("status", DISPUTE_STATUS_OPEN),
            decision=data.get("decision"),
            resolution_note=data.get("resolutionNote"),
            resolved_by=data.get("resolvedBy"),
            created_at=str(data.get("createdAt", "")),
            resolved_at=data.get("resolvedAt"),
        )

    @classmethod
    def build(
        cls,
        dispute_id: str,
        order: "Order",
        actor_id: str,
        actor_role: str,
        reason: Any,
        now: str,
    ) -> "Dispute":
        return cls(
            id=dispute_id,
            order_id=order.id,
            item_id=order.item_id,
            buyer_id=order.buyer_id,
            seller_id=order.seller_id,
            initiator_id=actor_id,
            initiator_role=(
                INITIATOR_ROLE_BUYER if actor_id == order.buyer_id else INITIATOR_ROLE_SELLER
            ),
            reason=validate_reason(reason),
            status=DISPUTE_STATUS_OPEN,
            created_at=normalize_time(now, "now"),
        )


class Order:
    """订单（M7 视角的只读视图，金额均为整数分）。"""

    __slots__ = (
        "id",
        "item_id",
        "item_title",
        "buyer_id",
        "seller_id",
        "amount_cents",
        "status",
        "created_at",
        "paid_at",
    )

    def __init__(
        self,
        id: str,
        item_id: str,
        item_title: str,
        buyer_id: str,
        seller_id: str,
        amount_cents: int,
        status: str,
        created_at: str = "",
        paid_at: str | None = None,
    ) -> None:
        self.id = id
        self.item_id = item_id
        self.item_title = item_title
        self.buyer_id = buyer_id
        self.seller_id = seller_id
        self.amount_cents = require_int(amount_cents, "amountCents")
        self.status = status
        self.created_at = created_at
        self.paid_at = paid_at

    @property
    def is_paid(self) -> bool:
        return self.status in (
            ORDER_STATUS_PAID,
            ORDER_STATUS_COMPLETED,
            ORDER_STATUS_REFUNDED,
        )

    @property
    def is_terminal(self) -> bool:
        return self.status in ORDER_TERMINAL_STATUSES

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "itemId": self.item_id,
            "itemTitle": self.item_title,
            "buyerId": self.buyer_id,
            "sellerId": self.seller_id,
            "amountCents": self.amount_cents,
            "status": self.status,
            "createdAt": self.created_at,
            "paidAt": self.paid_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Order":
        return cls(
            id=str(data.get("id", "")),
            item_id=str(data.get("itemId", "")),
            item_title=str(data.get("itemTitle", "")),
            buyer_id=str(data.get("buyerId", "")),
            seller_id=str(data.get("sellerId", "")),
            amount_cents=data.get("amountCents", 0),
            status=str(data.get("status", "")),
            created_at=str(data.get("createdAt", "")),
            paid_at=data.get("paidAt"),
        )
