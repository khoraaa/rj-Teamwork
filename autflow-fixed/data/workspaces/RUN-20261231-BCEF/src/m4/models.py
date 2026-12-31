"""M4 竞价出价与并发控制：数据模型与校验。

所有金额均为整数分（int），禁止浮点。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ITEM_STATUS_PENDING = "PENDING"
ITEM_STATUS_BIDDING = "BIDDING"
ITEM_STATUS_REJECTED = "REJECTED"
ITEM_STATUS_CLOSED = "CLOSED"

BIDDABLE_STATUSES = (ITEM_STATUS_BIDDING,)

CATEGORIES = ("BOOK", "ELECTRONICS", "DAILY", "OTHER")


class BidError(Exception):
    """竞价业务错误基类，携带 HTTP 状态码与错误码。"""

    status = 400
    code = "BID_ERROR"

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


class BidValidationError(BidError):
    status = 400
    code = "VALIDATION_ERROR"


class BidForbiddenError(BidError):
    status = 403
    code = "FORBIDDEN"


class BidConflictError(BidError):
    status = 409
    code = "CONFLICT"


class BidNotFoundError(BidError):
    status = 404
    code = "NOT_FOUND"


def is_int_amount(value: Any) -> bool:
    """金额必须是整数（bool 不算整数）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def validate_amount_cents(amount_cents: Any) -> int:
    if not is_int_amount(amount_cents):
        raise BidValidationError("amountCents 必须为整数分")
    if amount_cents <= 0:
        raise BidValidationError("amountCents 必须为正整数分")
    return int(amount_cents)


def validate_item_id(item_id: Any) -> str:
    if not isinstance(item_id, str) or not item_id.strip():
        raise BidValidationError("itemId 不能为空")
    return item_id.strip()


def validate_bidder_id(bidder_id: Any) -> str:
    if not isinstance(bidder_id, str) or not bidder_id.strip():
        raise BidValidationError("bidderId 不能为空")
    return bidder_id.strip()


@dataclass
class Item:
    """商品（拍卖标的）模型。"""

    id: str
    sellerId: str
    title: str = ""
    description: str = ""
    category: str = "OTHER"
    startPriceCents: int = 0
    minIncrementCents: int = 0
    currentPriceCents: int = 0
    bidCount: int = 0
    highestBidderId: str | None = None
    status: str = ITEM_STATUS_PENDING
    endTime: str = ""
    rejectReason: str | None = None
    createdAt: str = ""
    updatedAt: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "Item":
        start = raw.get("startPriceCents", 0)
        increment = raw.get("minIncrementCents", 0)
        current = raw.get("currentPriceCents")
        if current is None:
            current = start
        return cls(
            id=str(raw.get("id", "")),
            sellerId=str(raw.get("sellerId", "")),
            title=str(raw.get("title", "")),
            description=str(raw.get("description", "")),
            category=str(raw.get("category", "OTHER")),
            startPriceCents=int(start) if is_int_amount(start) else 0,
            minIncrementCents=int(increment) if is_int_amount(increment) else 0,
            currentPriceCents=int(current) if is_int_amount(current) else 0,
            bidCount=int(raw.get("bidCount", 0) or 0),
            highestBidderId=raw.get("highestBidderId"),
            status=str(raw.get("status", ITEM_STATUS_PENDING)),
            endTime=str(raw.get("endTime", "")),
            rejectReason=raw.get("rejectReason"),
            createdAt=str(raw.get("createdAt", "")),
            updatedAt=str(raw.get("updatedAt", "")),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "sellerId": self.sellerId,
            "title": self.title,
            "description": self.description,
            "category": self.category,
            "startPriceCents": self.startPriceCents,
            "minIncrementCents": self.minIncrementCents,
            "currentPriceCents": self.currentPriceCents,
            "bidCount": self.bidCount,
            "highestBidderId": self.highestBidderId,
            "status": self.status,
            "endTime": self.endTime,
            "rejectReason": self.rejectReason,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }

    @property
    def has_bids(self) -> bool:
        return self.bidCount > 0 or self.highestBidderId is not None

    def minimum_acceptable_bid(self) -> int:
        """首次出价可等于起拍价；之后至少为当前价 + 最小加价幅度。"""
        if not self.has_bids:
            return self.startPriceCents
        return self.currentPriceCents + self.minIncrementCents


@dataclass
class Bid:
    """出价记录模型。"""

    id: str
    itemId: str
    bidderId: str
    amountCents: int
    createdAt: str = ""
    seq: int = 0

    @classmethod
    def from_dict(cls, raw: dict) -> "Bid":
        amount = raw.get("amountCents", 0)
        return cls(
            id=str(raw.get("id", "")),
            itemId=str(raw.get("itemId", "")),
            bidderId=str(raw.get("bidderId", "")),
            amountCents=int(amount) if is_int_amount(amount) else 0,
            createdAt=str(raw.get("createdAt", "")),
            seq=int(raw.get("seq", 0) or 0),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "itemId": self.itemId,
            "bidderId": self.bidderId,
            "amountCents": self.amountCents,
            "createdAt": self.createdAt,
            "seq": self.seq,
        }


@dataclass
class BidListResponse:
    """GET /api/items/{id}/bids 响应模型（契约字段：itemId + bids）。"""

    itemId: str
    bids: list[dict] = field(default_factory=list)
    currentPriceCents: int = 0
    bidCount: int = 0

    def to_dict(self) -> dict:
        return {
            "itemId": self.itemId,
            "bids": list(self.bids),
            "currentPriceCents": self.currentPriceCents,
            "bidCount": self.bidCount,
        }


@dataclass
class BidCreateResponse:
    """POST /api/items/{id}/bids 响应模型（契约字段：bid + item）。"""

    bid: dict
    item: dict | None = None
    itemId: str = ""
    currentPriceCents: int = 0
    bidCount: int = 0
    highestBidderId: str | None = None

    def to_dict(self) -> dict:
        return {
            "bid": dict(self.bid),
            "item": dict(self.item) if isinstance(self.item, dict) else self.item,
            "itemId": self.itemId,
            "currentPriceCents": self.currentPriceCents,
            "bidCount": self.bidCount,
            "highestBidderId": self.highestBidderId,
        }
