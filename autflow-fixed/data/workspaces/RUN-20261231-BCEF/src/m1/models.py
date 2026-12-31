"""数据模型与校验（M1 身份认证与角色隔离）。

金额字段一律为整数分（int）；时间字段为 ISO8601 字符串，业务时间由 APP_NOW 提供。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any

ROLE_STUDENT = "STUDENT"
ROLE_ADMIN = "ADMIN"
ROLES = (ROLE_STUDENT, ROLE_ADMIN)

ITEM_STATUS_PENDING = "PENDING"
ITEM_STATUS_BIDDING = "BIDDING"
ITEM_STATUS_REJECTED = "REJECTED"
ITEM_STATUS_CLOSED = "CLOSED"
ITEM_STATUS_SOLD = "SOLD"
ITEM_STATUSES = (
    ITEM_STATUS_PENDING,
    ITEM_STATUS_BIDDING,
    ITEM_STATUS_REJECTED,
    ITEM_STATUS_CLOSED,
    ITEM_STATUS_SOLD,
)

CATEGORIES = ("BOOK", "ELECTRONICS", "DAILY", "OTHER")

ORDER_STATUS_PENDING_PAYMENT = "PENDING_PAYMENT"
ORDER_STATUS_PAID = "PAID"
ORDER_STATUS_REFUNDED = "REFUNDED"
ORDER_STATUS_COMPLETED = "COMPLETED"
ORDER_STATUSES = (
    ORDER_STATUS_PENDING_PAYMENT,
    ORDER_STATUS_PAID,
    ORDER_STATUS_REFUNDED,
    ORDER_STATUS_COMPLETED,
)

DISPUTE_STATUS_OPEN = "OPEN"
DISPUTE_STATUS_RESOLVED = "RESOLVED"
DISPUTE_STATUSES = (DISPUTE_STATUS_OPEN, DISPUTE_STATUS_RESOLVED)

DISPUTE_RESOLUTION_REFUND = "REFUND"
DISPUTE_RESOLUTION_RELEASE = "RELEASE"
DISPUTE_RESOLUTION_REJECT = "REJECT"
DISPUTE_RESOLUTIONS = (
    DISPUTE_RESOLUTION_REFUND,
    DISPUTE_RESOLUTION_RELEASE,
    DISPUTE_RESOLUTION_REJECT,
)

DEFAULT_PAGE_SIZE = 12
MAX_PAGE_SIZE = 100

_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$"
)


class ApiError(Exception):
    """业务错误，携带 HTTP 状态码与错误码。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message)

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}


def bad_request(message: str, code: str = "BAD_REQUEST") -> ApiError:
    return ApiError(400, code, message)


def unauthorized(message: str = "未登录或会话已失效") -> ApiError:
    return ApiError(401, "UNAUTHORIZED", message)


def forbidden(message: str = "无权访问该资源") -> ApiError:
    return ApiError(403, "FORBIDDEN", message)


def not_found(message: str = "资源不存在") -> ApiError:
    return ApiError(404, "NOT_FOUND", message)


def conflict(message: str, code: str = "CONFLICT") -> ApiError:
    return ApiError(409, code, message)


def parse_time(value: Any) -> datetime:
    """解析 ISO8601 时间字符串为带时区的 datetime（UTC）。"""
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text or not _ISO_RE.match(text):
            raise bad_request("时间格式非法，需为 ISO8601 字符串")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        text = text.replace(" ", "T")
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise bad_request("时间格式非法，需为 ISO8601 字符串") from exc
    else:
        raise bad_request("时间格式非法，需为 ISO8601 字符串")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_time(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_time(value: Any) -> str:
    return format_time(parse_time(value))


def time_ge(left: Any, right: Any) -> bool:
    return parse_time(left) >= parse_time(right)


def time_gt(left: Any, right: Any) -> bool:
    return parse_time(left) > parse_time(right)


def require_str(value: Any, name: str, min_len: int = 1, max_len: int = 2000) -> str:
    if not isinstance(value, str):
        raise bad_request(f"{name} 必须为字符串")
    text = value.strip()
    if len(text) < min_len:
        raise bad_request(f"{name} 长度不能少于 {min_len} 个字符")
    if len(text) > max_len:
        raise bad_request(f"{name} 长度不能超过 {max_len} 个字符")
    return text


def require_int(value: Any, name: str, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise bad_request(f"{name} 必须为整数")
    if minimum is not None and value < minimum:
        raise bad_request(f"{name} 不能小于 {minimum}")
    return int(value)


def require_enum(value: Any, name: str, allowed: tuple) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise bad_request(f"{name} 取值非法，允许值：{'/'.join(allowed)}")
    return value


def require_role(value: Any, name: str = "role") -> str:
    return require_enum(value, name, ROLES)


@dataclass
class User:
    id: str
    username: str
    password: str = ""
    role: str = ROLE_STUDENT
    displayName: str = ""
    createdAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    def public_dict(self) -> dict:
        return {
            "id": self.id,
            "username": self.username,
            "role": self.role,
            "displayName": self.displayName or self.username,
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "User":
        return cls(
            id=str(data.get("id", "")),
            username=str(data.get("username", "")),
            password=str(data.get("password", "")),
            role=str(data.get("role", ROLE_STUDENT)),
            displayName=str(data.get("displayName") or data.get("username", "")),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class Session:
    id: str
    userId: str
    role: str = ROLE_STUDENT
    createdAt: str = ""
    expiresAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Session":
        return cls(
            id=str(data.get("id", "")),
            userId=str(data.get("userId", "")),
            role=str(data.get("role", ROLE_STUDENT)),
            createdAt=str(data.get("createdAt", "")),
            expiresAt=str(data.get("expiresAt", "")),
        )


@dataclass
class Item:
    id: str
    sellerId: str
    ownerId: str
    title: str
    description: str
    category: str = "OTHER"
    startPriceCents: int = 0
    minIncrementCents: int = 0
    currentPriceCents: int = 0
    currentBidderId: str | None = None
    highestBidderId: str = ""
    bidCount: int = 0
    status: str = ITEM_STATUS_PENDING
    endTime: str = ""
    rejectReason: str | None = None
    createdAt: str = ""
    updatedAt: str = ""
    approvedAt: str | None = None
    closedAt: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Item":
        start = int(data.get("startPriceCents", 0) or 0)
        return cls(
            id=str(data.get("id", "")),
            sellerId=str(data.get("sellerId") or data.get("ownerId") or ""),
            ownerId=str(data.get("ownerId") or data.get("sellerId") or ""),
            title=str(data.get("title", "")),
            description=str(data.get("description", "")),
            category=str(data.get("category", "OTHER")),
            startPriceCents=start,
            minIncrementCents=int(data.get("minIncrementCents", 0) or 0),
            currentPriceCents=int(data.get("currentPriceCents", start) or 0),
            currentBidderId=data.get("currentBidderId") or data.get("highestBidderId"),
            highestBidderId=str(data.get("highestBidderId") or data.get("currentBidderId") or ""),
            bidCount=int(data.get("bidCount", 0) or 0),
            status=str(data.get("status", ITEM_STATUS_PENDING)),
            endTime=str(data.get("endTime", "")),
            rejectReason=data.get("rejectReason"),
            createdAt=str(data.get("createdAt", "")),
            updatedAt=str(data.get("updatedAt", "")),
            approvedAt=data.get("approvedAt"),
            closedAt=data.get("closedAt"),
        )


@dataclass
class Bid:
    id: str
    itemId: str
    bidderId: str
    amountCents: int
    createdAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Bid":
        return cls(
            id=str(data.get("id", "")),
            itemId=str(data.get("itemId", "")),
            bidderId=str(data.get("bidderId", "")),
            amountCents=int(data.get("amountCents", 0) or 0),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class Extension:
    id: str
    itemId: str
    bidId: str | None = None
    previousEndTime: str = ""
    newEndTime: str = ""
    createdAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Extension":
        return cls(
            id=str(data.get("id", "")),
            itemId=str(data.get("itemId", "")),
            bidId=data.get("bidId"),
            previousEndTime=str(data.get("previousEndTime", "")),
            newEndTime=str(data.get("newEndTime", "")),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class Order:
    id: str
    itemId: str
    buyerId: str
    sellerId: str
    amountCents: int
    status: str = ORDER_STATUS_PENDING_PAYMENT
    createdAt: str = ""
    paidAt: str | None = None
    updatedAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Order":
        return cls(
            id=str(data.get("id", "")),
            itemId=str(data.get("itemId", "")),
            buyerId=str(data.get("buyerId", "")),
            sellerId=str(data.get("sellerId", "")),
            amountCents=int(data.get("amountCents", 0) or 0),
            status=str(data.get("status", ORDER_STATUS_PENDING_PAYMENT)),
            createdAt=str(data.get("createdAt", "")),
            paidAt=data.get("paidAt"),
            updatedAt=str(data.get("updatedAt", "")),
        )


@dataclass
class Review:
    id: str
    orderId: str
    itemId: str
    reviewerId: str
    revieweeId: str
    rating: int = 5
    content: str = ""
    createdAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Review":
        return cls(
            id=str(data.get("id", "")),
            orderId=str(data.get("orderId", "")),
            itemId=str(data.get("itemId", "")),
            reviewerId=str(data.get("reviewerId", "")),
            revieweeId=str(data.get("revieweeId", "")),
            rating=int(data.get("rating", 5) or 5),
            content=str(data.get("content", "")),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class Dispute:
    id: str
    orderId: str
    itemId: str
    initiatorId: str
    initiatorRole: str = "BUYER"
    reason: str = ""
    status: str = DISPUTE_STATUS_OPEN
    resolution: str | None = None
    resolutionNote: str | None = None
    resolvedBy: str | None = None
    createdAt: str = ""
    resolvedAt: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Dispute":
        return cls(
            id=str(data.get("id", "")),
            orderId=str(data.get("orderId", "")),
            itemId=str(data.get("itemId", "")),
            initiatorId=str(data.get("initiatorId", "")),
            initiatorRole=str(data.get("initiatorRole", "BUYER")),
            reason=str(data.get("reason", "")),
            status=str(data.get("status", DISPUTE_STATUS_OPEN)),
            resolution=data.get("resolution"),
            resolutionNote=data.get("resolutionNote"),
            resolvedBy=data.get("resolvedBy"),
            createdAt=str(data.get("createdAt", "")),
            resolvedAt=data.get("resolvedAt"),
        )


@dataclass
class Audit:
    id: str
    actorId: str
    actorRole: str
    action: str
    targetType: str = ""
    targetId: str = ""
    detail: dict = field(default_factory=dict)
    createdAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Audit":
        detail = data.get("detail")
        return cls(
            id=str(data.get("id", "")),
            actorId=str(data.get("actorId", "")),
            actorRole=str(data.get("actorRole", "")),
            action=str(data.get("action", "")),
            targetType=str(data.get("targetType", "")),
            targetId=str(data.get("targetId", "")),
            detail=detail if isinstance(detail, dict) else {},
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class AuctionScan:
    id: str
    scannedAt: str
    scannedBy: str = ""
    closedCount: int = 0
    closedItemIds: list = field(default_factory=list)
    createdAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "AuctionScan":
        closed = data.get("closedItemIds")
        return cls(
            id=str(data.get("id", "")),
            scannedAt=str(data.get("scannedAt", "")),
            scannedBy=str(data.get("scannedBy", "")),
            closedCount=int(data.get("closedCount", 0) or 0),
            closedItemIds=closed if isinstance(closed, list) else [],
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class AdminStats:
    userCount: int = 0
    itemStatusDistribution: dict = field(default_factory=dict)
    orderStatusDistribution: dict = field(default_factory=dict)
    openDisputeCount: int = 0
    activeAuctionCount: int = 0

    def to_dict(self) -> dict:
        return {
            "userCount": int(self.userCount),
            "itemStatusDistribution": dict(self.itemStatusDistribution),
            "orderStatusDistribution": dict(self.orderStatusDistribution),
            "openDisputeCount": int(self.openDisputeCount),
            "activeAuctionCount": int(self.activeAuctionCount),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AdminStats":
        return cls(
            userCount=int(data.get("userCount", 0) or 0),
            itemStatusDistribution=dict(data.get("itemStatusDistribution") or {}),
            orderStatusDistribution=dict(data.get("orderStatusDistribution") or {}),
            openDisputeCount=int(data.get("openDisputeCount", 0) or 0),
            activeAuctionCount=int(data.get("activeAuctionCount", 0) or 0),
        )


__all__ = [
    "ROLE_STUDENT", "ROLE_ADMIN", "ROLES",
    "ITEM_STATUS_PENDING", "ITEM_STATUS_BIDDING", "ITEM_STATUS_REJECTED",
    "ITEM_STATUS_CLOSED", "ITEM_STATUS_SOLD", "ITEM_STATUSES",
    "CATEGORIES",
    "ORDER_STATUS_PENDING_PAYMENT", "ORDER_STATUS_PAID", "ORDER_STATUS_REFUNDED",
    "ORDER_STATUS_COMPLETED", "ORDER_STATUSES",
    "DISPUTE_STATUS_OPEN", "DISPUTE_STATUS_RESOLVED", "DISPUTE_STATUSES",
    "DISPUTE_RESOLUTION_REFUND", "DISPUTE_RESOLUTION_RELEASE",
    "DISPUTE_RESOLUTION_REJECT", "DISPUTE_RESOLUTIONS",
    "DEFAULT_PAGE_SIZE", "MAX_PAGE_SIZE",
    "ApiError", "bad_request", "unauthorized", "forbidden", "not_found", "conflict",
    "parse_time", "format_time", "normalize_time", "time_ge", "time_gt",
    "require_str", "require_int", "require_enum", "require_role",
    "User", "Session", "Item", "Bid", "Extension", "Order", "Review",
    "Dispute", "Audit", "AuctionScan", "AdminStats",
]
