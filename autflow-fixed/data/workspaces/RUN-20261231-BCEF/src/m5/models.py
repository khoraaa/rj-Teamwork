"""M5 拍卖延时与到期扫描：数据模型。

金额统一整数分；时间统一 ISO8601 字符串（APP_NOW 可注入）。
"""
from dataclasses import asdict, dataclass, field
from typing import Any, Optional


class ValidationError(ValueError):
    """输入校验失败，对应 HTTP 400。"""

    def __init__(self, message: str, field_name: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.field_name = field_name


class NotFoundError(LookupError):
    """资源不存在或不可见，对应 HTTP 404。"""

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


@dataclass
class Item:
    id: str
    sellerId: str
    title: str
    description: str
    category: str
    startPriceCents: int
    minIncrementCents: int
    currentPriceCents: int
    endTime: str
    status: str
    winnerId: Optional[str] = None
    winningBidId: Optional[str] = None
    winningPriceCents: Optional[int] = None
    rejectReason: Optional[str] = None
    createdAt: str = ""
    updatedAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Item":
        return cls(
            id=str(raw.get("id", "")),
            sellerId=str(raw.get("sellerId", "")),
            title=str(raw.get("title", "")),
            description=str(raw.get("description", "")),
            category=str(raw.get("category", "")),
            startPriceCents=int(raw.get("startPriceCents", 0) or 0),
            minIncrementCents=int(raw.get("minIncrementCents", 0) or 0),
            currentPriceCents=int(raw.get("currentPriceCents", 0) or 0),
            endTime=str(raw.get("endTime", "")),
            status=str(raw.get("status", "")),
            winnerId=raw.get("winnerId"),
            winningBidId=raw.get("winningBidId"),
            winningPriceCents=(
                int(raw["winningPriceCents"])
                if raw.get("winningPriceCents") is not None
                else None
            ),
            rejectReason=raw.get("rejectReason"),
            createdAt=str(raw.get("createdAt", "") or ""),
            updatedAt=str(raw.get("updatedAt", "") or ""),
        )


@dataclass
class Bid:
    id: str
    itemId: str
    bidderId: str
    amountCents: int
    createdAt: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Bid":
        return cls(
            id=str(raw.get("id", "")),
            itemId=str(raw.get("itemId", "")),
            bidderId=str(raw.get("bidderId", "")),
            amountCents=int(raw.get("amountCents", 0) or 0),
            createdAt=str(raw.get("createdAt", "") or ""),
        )


@dataclass
class Extension:
    id: str
    itemId: str
    bidId: str
    previousEndTime: str
    newEndTime: str
    extendedSeconds: int
    createdAt: str

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Extension":
        return cls(
            id=str(raw.get("id", "")),
            itemId=str(raw.get("itemId", "")),
            bidId=str(raw.get("bidId", "")),
            previousEndTime=str(raw.get("previousEndTime", "") or ""),
            newEndTime=str(raw.get("newEndTime", "") or ""),
            extendedSeconds=int(raw.get("extendedSeconds", 0) or 0),
            createdAt=str(raw.get("createdAt", "") or ""),
        )


@dataclass
class AuctionScan:
    id: str
    scannedAt: str
    scannedCount: int
    closedCount: int
    unchangedCount: int
    results: list

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "AuctionScan":
        results = raw.get("results")
        return cls(
            id=str(raw.get("id", "")),
            scannedAt=str(raw.get("scannedAt", "") or ""),
            scannedCount=int(raw.get("scannedCount", 0) or 0),
            closedCount=int(raw.get("closedCount", 0) or 0),
            unchangedCount=int(raw.get("unchangedCount", 0) or 0),
            results=list(results) if isinstance(results, list) else [],
        )


@dataclass
class Audit:
    id: str
    actorId: str
    action: str
    targetType: str
    targetId: str
    detail: Any = None
    createdAt: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict) -> "Audit":
        return cls(
            id=str(raw.get("id", "")),
            actorId=str(raw.get("actorId", "")),
            action=str(raw.get("action", "")),
            targetType=str(raw.get("targetType", "")),
            targetId=str(raw.get("targetId", "")),
            detail=raw.get("detail"),
            createdAt=str(raw.get("createdAt", "") or ""),
        )


def validate_cents(value: Any, field_name: str, *, allow_zero: bool = False) -> int:
    """校验金额字段：必须为整数分（拒绝 bool/float/字符串小数）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field_name} 必须为整数分", field_name)
    if allow_zero:
        if value < 0:
            raise ValidationError(f"{field_name} 不能为负数", field_name)
    elif value <= 0:
        raise ValidationError(f"{field_name} 必须为正整数分", field_name)
    return value
