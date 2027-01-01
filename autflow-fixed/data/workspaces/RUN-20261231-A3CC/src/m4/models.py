"""m4 模块数据模型定义。"""
from __future__ import annotations



from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class AllocationView:
    """出库单内部的批次锁定记录视图。"""

    id: str
    orderId: str
    batchId: str
    quantity: int
    released: bool
    createdAt: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "orderId": self.orderId,
            "batchId": self.batchId,
            "quantity": self.quantity,
            "released": self.released,
            "createdAt": self.createdAt,
        }


@dataclass
class OutboundOrderView:
    """出库单视图。"""

    id: str
    warehouseId: str
    ownerId: str
    skuId: str
    quantity: int
    allocatedQuantity: int
    status: str
    allocations: list[AllocationView] = field(default_factory=list)
    createdAt: Optional[str] = None
    updatedAt: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "skuId": self.skuId,
            "quantity": self.quantity,
            "allocatedQuantity": self.allocatedQuantity,
            "status": self.status,
            "allocations": [a.to_dict() for a in self.allocations],
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }


@dataclass
class BatchView:
    """批次视图。"""

    id: str
    warehouseId: str
    ownerId: str
    skuId: str
    quantity: int
    reserved: int
    expiryDate: str
    frozen: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "skuId": self.skuId,
            "quantity": self.quantity,
            "reserved": self.reserved,
            "expiryDate": self.expiryDate,
            "frozen": self.frozen,
        }


@dataclass
class StockLedgerEntry:
    """库存流水记录。"""

    id: str
    batchId: str
    delta: int
    refType: str
    refId: str
    occurredAt: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "batchId": self.batchId,
            "delta": self.delta,
            "refType": self.refType,
            "refId": self.refId,
            "occurredAt": self.occurredAt,
        }


@dataclass
class AuditLogEntry:
    """关键操作审计记录。"""

    id: str
    actorId: str
    actorRole: str
    action: str
    objectType: str
    objectId: str
    occurredAt: str
    detail: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "actorId": self.actorId,
            "actorRole": self.actorRole,
            "action": self.action,
            "objectType": self.objectType,
            "objectId": self.objectId,
            "occurredAt": self.occurredAt,
            "detail": self.detail,
        }


@dataclass
class ErrorResponse:
    """统一错误响应体。"""

    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


@dataclass
class ApiResponse:
    """handle_request 返回的分发结果。"""

    status: int
    body: Any

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "body": self.body}


class ServiceError(Exception):
    """服务层业务异常，携带 HTTP 状态码、固定 code 与 message。"""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message

    def to_response(self) -> ErrorResponse:
        return ErrorResponse(code=self.code, message=self.message)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}