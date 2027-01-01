from __future__ import annotations



from dataclasses import dataclass, field
from typing import Any


class FefoError(Exception):
    """FEFO 模块统一业务异常，携带 HTTP 状态码与错误码。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def to_response(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


def validation_error(message: str) -> FefoError:
    return FefoError("VALIDATION_ERROR", message, 400)


def unauthorized_error(message: str = "未授权") -> FefoError:
    return FefoError("UNAUTHORIZED", message, 401)


def forbidden_error(message: str = "无权限执行该操作") -> FefoError:
    return FefoError("FORBIDDEN", message, 403)


def not_found_error(message: str = "资源不存在") -> FefoError:
    return FefoError("NOT_FOUND", message, 404)


def invalid_state_error(message: str = "当前状态不允许该操作") -> FefoError:
    return FefoError("INVALID_STATE", message, 409)


ORDER_STATUS_CREATED = "created"
ORDER_STATUS_PARTIALLY_ALLOCATED = "partially_allocated"
ORDER_STATUS_ALLOCATED = "allocated"
ORDER_STATUS_PICKED = "picked"
ORDER_STATUS_PACKED = "packed"
ORDER_STATUS_SHIPPED = "shipped"
ORDER_STATUS_CANCELLED = "cancelled"

ORDER_STATUSES = (
    ORDER_STATUS_CREATED,
    ORDER_STATUS_PARTIALLY_ALLOCATED,
    ORDER_STATUS_ALLOCATED,
    ORDER_STATUS_PICKED,
    ORDER_STATUS_PACKED,
    ORDER_STATUS_SHIPPED,
    ORDER_STATUS_CANCELLED,
)

ALLOCATABLE_STATUSES = (ORDER_STATUS_CREATED, ORDER_STATUS_PARTIALLY_ALLOCATED)

BATCH_STATUS_EXPIRED = "expired"

ROLE_OWNER = "owner"
ROLE_SUPERVISOR = "supervisor"
ROLE_CLERK = "clerk"
ROLE_ADMIN = "admin"


@dataclass
class Allocation:
    batch_id: str
    quantity: int
    released: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "batchId": self.batch_id,
            "quantity": int(self.quantity),
            "released": bool(self.released),
        }


@dataclass
class OutboundAllocationRecord:
    order_id: str
    batch_id: str
    quantity: int
    released: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "orderId": self.order_id,
            "batchId": self.batch_id,
            "quantity": int(self.quantity),
            "released": bool(self.released),
        }


@dataclass
class OutboundOrder:
    id: str
    owner_id: str
    warehouse_id: str
    sku_id: str
    quantity: int
    status: str = ORDER_STATUS_CREATED
    allocated_quantity: int = 0
    allocations: list[Allocation] = field(default_factory=list)
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "ownerId": self.owner_id,
            "warehouseId": self.warehouse_id,
            "skuId": self.sku_id,
            "quantity": int(self.quantity),
            "status": self.status,
            "allocatedQuantity": int(self.allocated_quantity),
            "allocations": [a.to_dict() for a in self.allocations],
            "createdAt": self.created_at,
        }


@dataclass
class Batch:
    id: str
    warehouse_id: str
    sku_id: str
    quantity: int
    reserved: int = 0
    expiry_date: str = ""
    status: str = "available"
    frozen: bool = False

    @property
    def available_quantity(self) -> int:
        return int(self.quantity) - int(self.reserved)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "warehouseId": self.warehouse_id,
            "skuId": self.sku_id,
            "quantity": int(self.quantity),
            "reserved": int(self.reserved),
            "expiryDate": self.expiry_date,
            "status": self.status,
            "frozen": bool(self.frozen),
        }


def is_batch_expired(batch: Batch, business_date: str) -> bool:
    """业务日期晚于 expiryDate 才过期；expiryDate 当天仍可用。"""
    if batch.status == BATCH_STATUS_EXPIRED:
        return True
    if not batch.expiry_date:
        return False
    return business_date > batch.expiry_date


def is_batch_allocatable(batch: Batch, business_date: str) -> bool:
    if batch.frozen:
        return False
    if is_batch_expired(batch, business_date):
        return False
    return batch.available_quantity > 0


def sort_batches_fefo(batches: list[Batch]) -> list[Batch]:
    return sorted(batches, key=lambda b: (b.expiry_date or "", b.id))


def compute_order_status(allocated_quantity: int, quantity: int) -> str:
    if allocated_quantity <= 0:
        return ORDER_STATUS_CREATED
    if allocated_quantity < quantity:
        return ORDER_STATUS_PARTIALLY_ALLOCATED
    return ORDER_STATUS_ALLOCATED