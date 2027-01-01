"""M2 领域模型：入库计划、批次、库存流水、审计与错误响应。"""
from __future__ import annotations



from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------------------
# 领域异常
# ---------------------------------------------------------------------------

class DomainError(Exception):
    """领域异常，携带 HTTP 状态码、业务错误码与消息。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def to_response(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}

    def to_dict(self) -> dict[str, str]:
        return self.to_response()


# ---------------------------------------------------------------------------
# 状态常量
# ---------------------------------------------------------------------------

INBOUND_STATUS_PLANNED = "planned"
INBOUND_STATUS_PARTIALLY_RECEIVED = "partially_received"
INBOUND_STATUS_RECEIVED = "received"
INBOUND_STATUS_CANCELLED = "cancelled"

INBOUND_STATUSES = (
    INBOUND_STATUS_PLANNED,
    INBOUND_STATUS_PARTIALLY_RECEIVED,
    INBOUND_STATUS_RECEIVED,
    INBOUND_STATUS_CANCELLED,
)

LEDGER_TYPE_INBOUND = "inbound"
LEDGER_REFERENCE_TYPE_INBOUND_ORDER = "inbound_order"

ROLE_OWNER = "owner"
ROLE_WAREHOUSE_CLERK = "warehouse_clerk"
ROLE_ADMIN = "admin"


# ---------------------------------------------------------------------------
# 实体模型
# ---------------------------------------------------------------------------

@dataclass
class InboundOrder:
    """入库计划。"""

    id: str
    warehouseId: str
    skuId: str
    ownerId: str
    plannedQuantity: int
    receivedQuantity: int = 0
    expectedArrivalDate: str = ""
    status: str = INBOUND_STATUS_PLANNED
    createdAt: str = ""
    updatedAt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "warehouseId": self.warehouseId,
            "skuId": self.skuId,
            "ownerId": self.ownerId,
            "plannedQuantity": self.plannedQuantity,
            "receivedQuantity": self.receivedQuantity,
            "expectedArrivalDate": self.expectedArrivalDate,
            "status": self.status,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "InboundOrder":
        return cls(
            id=str(data.get("id", "")),
            warehouseId=str(data.get("warehouseId", "")),
            skuId=str(data.get("skuId", "")),
            ownerId=str(data.get("ownerId", "")),
            plannedQuantity=int(data.get("plannedQuantity", 0)),
            receivedQuantity=int(data.get("receivedQuantity", 0)),
            expectedArrivalDate=str(data.get("expectedArrivalDate", "")),
            status=str(data.get("status", INBOUND_STATUS_PLANNED)),
            createdAt=str(data.get("createdAt", "")),
            updatedAt=str(data.get("updatedAt", "")),
        )


@dataclass
class Batch:
    """收货生成的独立库存批次。"""

    id: str
    batchNo: str
    inboundOrderId: str
    warehouseId: str
    skuId: str
    ownerId: str
    quantity: int
    reserved: int = 0
    availableQuantity: int = 0
    productionDate: str = ""
    expiryDate: str = ""
    location: str = ""
    expired: bool = False
    createdAt: str = ""

    def __post_init__(self) -> None:
        if self.availableQuantity == 0 and self.quantity != 0:
            self.availableQuantity = self.quantity - self.reserved

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "batchNo": self.batchNo,
            "inboundOrderId": self.inboundOrderId,
            "warehouseId": self.warehouseId,
            "skuId": self.skuId,
            "ownerId": self.ownerId,
            "quantity": self.quantity,
            "reserved": self.reserved,
            "availableQuantity": self.availableQuantity,
            "productionDate": self.productionDate,
            "expiryDate": self.expiryDate,
            "location": self.location,
            "expired": self.expired,
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Batch":
        quantity = int(data.get("quantity", 0))
        reserved = int(data.get("reserved", 0))
        available = data.get("availableQuantity")
        if available is None:
            available = quantity - reserved
        return cls(
            id=str(data.get("id", "")),
            batchNo=str(data.get("batchNo", "")),
            inboundOrderId=str(data.get("inboundOrderId", "")),
            warehouseId=str(data.get("warehouseId", "")),
            skuId=str(data.get("skuId", "")),
            ownerId=str(data.get("ownerId", "")),
            quantity=quantity,
            reserved=reserved,
            availableQuantity=int(available),
            productionDate=str(data.get("productionDate", "")),
            expiryDate=str(data.get("expiryDate", "")),
            location=str(data.get("location", "")),
            expired=bool(data.get("expired", False)),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class StockLedgerEntry:
    """库存流水。"""

    id: str
    batchId: str
    warehouseId: str
    skuId: str
    ownerId: str
    delta: int
    type: str = LEDGER_TYPE_INBOUND
    referenceType: str = LEDGER_REFERENCE_TYPE_INBOUND_ORDER
    referenceId: str = ""
    occurredAt: str = ""
    quantityAfter: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "batchId": self.batchId,
            "warehouseId": self.warehouseId,
            "skuId": self.skuId,
            "ownerId": self.ownerId,
            "delta": self.delta,
            "type": self.type,
            "referenceType": self.referenceType,
            "referenceId": self.referenceId,
            "occurredAt": self.occurredAt,
            "quantityAfter": self.quantityAfter,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StockLedgerEntry":
        return cls(
            id=str(data.get("id", "")),
            batchId=str(data.get("batchId", "")),
            warehouseId=str(data.get("warehouseId", "")),
            skuId=str(data.get("skuId", "")),
            ownerId=str(data.get("ownerId", "")),
            delta=int(data.get("delta", 0)),
            type=str(data.get("type", LEDGER_TYPE_INBOUND)),
            referenceType=str(data.get("referenceType", LEDGER_REFERENCE_TYPE_INBOUND_ORDER)),
            referenceId=str(data.get("referenceId", "")),
            occurredAt=str(data.get("occurredAt", "")),
            quantityAfter=int(data.get("quantityAfter", 0)),
        )


@dataclass
class AllocationRelease:
    """冻结契约要求的精确响应模型。"""

    batchId: str
    quantity: int
    released: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "batchId": self.batchId,
            "quantity": self.quantity,
            "released": self.released,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AllocationRelease":
        return cls(
            batchId=str(data.get("batchId", "")),
            quantity=int(data.get("quantity", 0)),
            released=int(data.get("released", 0)),
        )


@dataclass
class ErrorResponse:
    """统一错误响应体。"""

    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ErrorResponse":
        return cls(
            code=str(data.get("code", "")),
            message=str(data.get("message", "")),
        )


@dataclass
class AuditLogEntry:
    """关键操作审计记录。"""

    id: str
    actorId: str
    action: str
    objectType: str
    objectId: str
    occurredAt: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "actorId": self.actorId,
            "action": self.action,
            "objectType": self.objectType,
            "objectId": self.objectId,
            "occurredAt": self.occurredAt,
            "detail": dict(self.detail),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AuditLogEntry":
        detail = data.get("detail")
        if not isinstance(detail, dict):
            detail = {}
        return cls(
            id=str(data.get("id", "")),
            actorId=str(data.get("actorId", "")),
            action=str(data.get("action", "")),
            objectType=str(data.get("objectType", "")),
            objectId=str(data.get("objectId", "")),
            occurredAt=str(data.get("occurredAt", "")),
            detail=dict(detail),
        )


# ---------------------------------------------------------------------------
# 错误工厂
# ---------------------------------------------------------------------------

def validation_error(message: str) -> DomainError:
    return DomainError(400, "VALIDATION_ERROR", message)


def unauthorized_error(message: str = "未授权") -> DomainError:
    return DomainError(401, "UNAUTHORIZED", message)


def forbidden_error(message: str = "无权限执行该操作") -> DomainError:
    return DomainError(403, "FORBIDDEN", message)


def not_found_error(message: str = "资源不存在") -> DomainError:
    return DomainError(404, "NOT_FOUND", message)


def invalid_state_error(message: str = "当前状态不允许该操作") -> DomainError:
    return DomainError(409, "INVALID_STATE", message)


def over_receive_error(message: str = "累计实收超过计划数量") -> DomainError:
    return DomainError(409, "OVER_RECEIVE", message)


def cannot_cancel_error(message: str = "当前状态不允许取消") -> DomainError:
    return DomainError(409, "CANNOT_CANCEL", message)


__all__ = [
    "DomainError",
    "InboundOrder",
    "Batch",
    "StockLedgerEntry",
    "AllocationRelease",
    "ErrorResponse",
    "AuditLogEntry",
    "INBOUND_STATUS_PLANNED",
    "INBOUND_STATUS_PARTIALLY_RECEIVED",
    "INBOUND_STATUS_RECEIVED",
    "INBOUND_STATUS_CANCELLED",
    "INBOUND_STATUSES",
    "LEDGER_TYPE_INBOUND",
    "LEDGER_REFERENCE_TYPE_INBOUND_ORDER",
    "ROLE_OWNER",
    "ROLE_WAREHOUSE_CLERK",
    "ROLE_ADMIN",
    "validation_error",
    "unauthorized_error",
    "forbidden_error",
    "not_found_error",
    "invalid_state_error",
    "over_receive_error",
    "cannot_cancel_error",
]