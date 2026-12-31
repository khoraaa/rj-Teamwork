"""M6 订单与模拟支付：数据模型与校验。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ORDER_STATUS_PENDING_PAYMENT = "PENDING_PAYMENT"
ORDER_STATUS_PAID = "PAID"
ORDER_STATUS_CANCELLED = "CANCELLED"
ORDER_STATUS_COMPLETED = "COMPLETED"
ORDER_STATUS_REFUNDED = "REFUNDED"

ORDER_STATUSES = (
    ORDER_STATUS_PENDING_PAYMENT,
    ORDER_STATUS_PAID,
    ORDER_STATUS_CANCELLED,
    ORDER_STATUS_COMPLETED,
    ORDER_STATUS_REFUNDED,
)

PAYMENT_METHOD_SIMULATED = "SIMULATED"
PAYMENT_METHODS = (PAYMENT_METHOD_SIMULATED,)

PAYMENT_WINDOW_HOURS = 24
PAYMENT_WINDOW_SECONDS = PAYMENT_WINDOW_HOURS * 3600


class OrderError(Exception):
    """订单业务错误基类。"""

    status_code = 400
    code = "ORDER_ERROR"

    def __init__(self, message: str, status_code: int | None = None, code: str | None = None):
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        if code is not None:
            self.code = code

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


class OrderValidationError(OrderError):
    status_code = 400
    code = "VALIDATION_ERROR"


class OrderForbiddenError(OrderError):
    status_code = 403
    code = "FORBIDDEN"


class OrderNotFoundError(OrderError):
    status_code = 404
    code = "NOT_FOUND"


class OrderConflictError(OrderError):
    status_code = 409
    code = "CONFLICT"


@dataclass
class Order:
    id: str = ""
    itemId: str = ""
    itemTitle: str = ""
    sellerId: str = ""
    buyerId: str = ""
    amountCents: int = 0
    status: str = ORDER_STATUS_PENDING_PAYMENT
    paymentMethod: str | None = None
    createdAt: str = ""
    updatedAt: str = ""
    paymentDeadline: str = ""
    paidAt: str | None = None
    cancelledAt: str | None = None
    cancelReason: str | None = None
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        data = {
            "id": self.id,
            "itemId": self.itemId,
            "itemTitle": self.itemTitle,
            "sellerId": self.sellerId,
            "buyerId": self.buyerId,
            "amountCents": int(self.amountCents),
            "status": self.status,
            "paymentMethod": self.paymentMethod,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
            "paymentDeadline": self.paymentDeadline,
            "paidAt": self.paidAt,
            "cancelledAt": self.cancelledAt,
            "cancelReason": self.cancelReason,
        }
        if self.extra:
            for key, value in self.extra.items():
                data.setdefault(key, value)
        return data

    @classmethod
    def from_dict(cls, raw: dict) -> "Order":
        known = {
            "id",
            "itemId",
            "itemTitle",
            "sellerId",
            "buyerId",
            "amountCents",
            "status",
            "paymentMethod",
            "createdAt",
            "updatedAt",
            "paymentDeadline",
            "paidAt",
            "cancelledAt",
            "cancelReason",
        }
        extra = {k: v for k, v in raw.items() if k not in known}
        return cls(
            id=str(raw.get("id", "")),
            itemId=str(raw.get("itemId", "")),
            itemTitle=str(raw.get("itemTitle", "")),
            sellerId=str(raw.get("sellerId", "")),
            buyerId=str(raw.get("buyerId", "")),
            amountCents=int(raw.get("amountCents", 0) or 0),
            status=str(raw.get("status", ORDER_STATUS_PENDING_PAYMENT)),
            paymentMethod=raw.get("paymentMethod"),
            createdAt=str(raw.get("createdAt", "")),
            updatedAt=str(raw.get("updatedAt", "")),
            paymentDeadline=str(raw.get("paymentDeadline", "")),
            paidAt=raw.get("paidAt"),
            cancelledAt=raw.get("cancelledAt"),
            cancelReason=raw.get("cancelReason"),
            extra=extra,
        )


@dataclass
class OrderCreateRequest:
    itemId: str

    @classmethod
    def from_dict(cls, payload: Any) -> "OrderCreateRequest":
        if not isinstance(payload, dict):
            raise OrderValidationError("请求体必须为 JSON 对象")
        item_id = payload.get("itemId")
        if not isinstance(item_id, str) or not item_id.strip():
            raise OrderValidationError("itemId 必填")
        return cls(itemId=item_id.strip())


@dataclass
class OrderPayRequest:
    paymentMethod: str = PAYMENT_METHOD_SIMULATED

    @classmethod
    def from_dict(cls, payload: Any) -> "OrderPayRequest":
        if payload is None:
            return cls()
        if not isinstance(payload, dict):
            raise OrderValidationError("请求体必须为 JSON 对象")
        method = payload.get("paymentMethod", PAYMENT_METHOD_SIMULATED)
        if method is None:
            method = PAYMENT_METHOD_SIMULATED
        if not isinstance(method, str) or method not in PAYMENT_METHODS:
            raise OrderValidationError("paymentMethod 仅支持 SIMULATED")
        return cls(paymentMethod=method)


@dataclass
class OrderListResponse:
    items: list[dict] = field(default_factory=list)
    total: int = 0
    page: int = 1
    pageSize: int = 20
    totalPages: int = 0

    def to_dict(self) -> dict:
        return {
            "items": self.items,
            "total": self.total,
            "page": self.page,
            "pageSize": self.pageSize,
            "totalPages": self.totalPages,
        }


def validate_status_filter(status: str | None) -> str | None:
    if status is None:
        return None
    if not isinstance(status, str) or not status.strip():
        return None
    value = status.strip().upper()
    if value not in ORDER_STATUSES:
        raise OrderValidationError(f"未知订单状态: {status}")
    return value


def validate_pagination(page: Any, page_size: Any) -> tuple[int, int]:
    try:
        page_num = int(page)
    except (TypeError, ValueError):
        raise OrderValidationError("page 必须为整数")
    try:
        size_num = int(page_size)
    except (TypeError, ValueError):
        raise OrderValidationError("pageSize 必须为整数")
    if page_num < 1:
        raise OrderValidationError("page 必须大于等于 1")
    if size_num < 1 or size_num > 100:
        raise OrderValidationError("pageSize 必须在 1-100 之间")
    return page_num, size_num


def validate_amount_cents(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise OrderValidationError("金额必须为整数分")
    if value < 0:
        raise OrderValidationError("金额不能为负")
    return value
