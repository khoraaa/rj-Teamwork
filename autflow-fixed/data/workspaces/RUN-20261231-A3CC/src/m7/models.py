from __future__ import annotations




from dataclasses import dataclass, field
from typing import Any, Optional


ROLE_ADMIN = "admin"
ROLE_SUPERVISOR = "supervisor"
ROLE_KEEPER = "keeper"
ROLE_OWNER = "owner"
ROLES = (ROLE_ADMIN, ROLE_SUPERVISOR, ROLE_KEEPER, ROLE_OWNER)

REF_TYPE_INBOUND = "inbound"
REF_TYPE_OUTBOUND = "outbound"
REF_TYPE_COUNT_ADJUST = "count_adjust"
REF_TYPE_ALLOCATION = "allocation"
REF_TYPE_RELEASE = "release"
REF_TYPE_MANUAL = "manual"
REF_TYPE_RECEIVE = "receive"
REF_TYPE_SHIP = "ship"
REF_TYPES = (
    REF_TYPE_INBOUND,
    REF_TYPE_OUTBOUND,
    REF_TYPE_COUNT_ADJUST,
    REF_TYPE_ALLOCATION,
    REF_TYPE_RELEASE,
    REF_TYPE_MANUAL,
    REF_TYPE_RECEIVE,
    REF_TYPE_SHIP,
)

CODE_VALIDATION_ERROR = "VALIDATION_ERROR"
CODE_UNAUTHORIZED = "UNAUTHORIZED"
CODE_FORBIDDEN = "FORBIDDEN"
CODE_NOT_FOUND = "NOT_FOUND"
CODE_INVALID_STATE = "INVALID_STATE"
CODE_INTERNAL_ERROR = "INTERNAL_ERROR"

STATUS_BY_CODE = {
    CODE_VALIDATION_ERROR: 400,
    CODE_UNAUTHORIZED: 401,
    CODE_FORBIDDEN: 403,
    CODE_NOT_FOUND: 404,
    CODE_INVALID_STATE: 409,
    CODE_INTERNAL_ERROR: 500,
}


class StockLedgerError(Exception):
    """M7 统一异常：携带固定错误码与 HTTP 状态码。"""

    def __init__(self, code: str, status: int, message: str) -> None:
        self.code = code
        self.status = int(status)
        self.message = message if isinstance(message, str) and message else code
        super().__init__(self.message)

    def to_response(self) -> dict:
        return {"code": self.code, "message": self.message}

    def to_dict(self) -> dict:
        return self.to_response()


def validation_error(message: str = "参数不合法") -> StockLedgerError:
    return StockLedgerError(CODE_VALIDATION_ERROR, 400, message)


def unauthorized_error(message: str = "未授权") -> StockLedgerError:
    return StockLedgerError(CODE_UNAUTHORIZED, 401, message)


def forbidden_error(message: str = "无权限执行该操作") -> StockLedgerError:
    return StockLedgerError(CODE_FORBIDDEN, 403, message)


def not_found_error(message: str = "资源不存在") -> StockLedgerError:
    return StockLedgerError(CODE_NOT_FOUND, 404, message)


def invalid_state_error(message: str = "当前状态不允许该操作") -> StockLedgerError:
    return StockLedgerError(CODE_INVALID_STATE, 409, message)


def internal_error(message: str = "内部错误") -> StockLedgerError:
    return StockLedgerError(CODE_INTERNAL_ERROR, 500, message)


@dataclass
class Batch:
    id: int
    warehouseId: int
    ownerId: int
    skuId: int
    quantity: int
    reserved: int
    availableQuantity: int
    inboundOrderId: Optional[int] = None
    productionDate: Optional[str] = None
    expiryDate: Optional[str] = None
    location: Optional[str] = None
    frozen: bool = False
    expired: bool = False
    createdAt: Optional[str] = None
    updatedAt: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "skuId": self.skuId,
            "quantity": self.quantity,
            "reserved": self.reserved,
            "availableQuantity": self.availableQuantity,
            "inboundOrderId": self.inboundOrderId,
            "productionDate": self.productionDate,
            "expiryDate": self.expiryDate,
            "location": self.location,
            "frozen": bool(self.frozen),
            "expired": bool(self.expired),
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }

    @classmethod
    def from_dict(cls, data: dict, *, expired: bool = False) -> "Batch":
        quantity = int(data.get("quantity", 0))
        reserved = int(data.get("reserved", 0))
        return cls(
            id=int(data.get("id", 0)),
            warehouseId=int(data.get("warehouseId", 0)),
            ownerId=int(data.get("ownerId", 0)),
            skuId=int(data.get("skuId", 0)),
            quantity=quantity,
            reserved=reserved,
            availableQuantity=quantity - reserved,
            inboundOrderId=data.get("inboundOrderId"),
            productionDate=data.get("productionDate"),
            expiryDate=data.get("expiryDate"),
            location=data.get("location"),
            frozen=bool(data.get("frozen", False)),
            expired=bool(expired),
            createdAt=data.get("createdAt"),
            updatedAt=data.get("updatedAt"),
        )


@dataclass
class StockLedgerEntry:
    id: int
    batchId: int
    delta: int
    beforeQuantity: int
    afterQuantity: int
    operatorId: int
    occurredAt: str
    refType: str
    refId: str
    warehouseId: Optional[int] = None
    ownerId: Optional[int] = None
    skuId: Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "batchId": self.batchId,
            "delta": self.delta,
            "beforeQuantity": self.beforeQuantity,
            "afterQuantity": self.afterQuantity,
            "operatorId": self.operatorId,
            "occurredAt": self.occurredAt,
            "refType": self.refType,
            "refId": self.refId,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "skuId": self.skuId,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "StockLedgerEntry":
        return cls(
            id=int(data.get("id", 0)),
            batchId=int(data.get("batchId", 0)),
            delta=int(data.get("delta", 0)),
            beforeQuantity=int(data.get("beforeQuantity", 0)),
            afterQuantity=int(data.get("afterQuantity", 0)),
            operatorId=int(data.get("operatorId", 0)),
            occurredAt=str(data.get("occurredAt", "")),
            refType=str(data.get("refType", "")),
            refId=str(data.get("refId", "")),
            warehouseId=data.get("warehouseId"),
            ownerId=data.get("ownerId"),
            skuId=data.get("skuId"),
        )


@dataclass
class AllocationItem:
    batchId: int
    quantity: int
    released: bool = False

    def to_dict(self) -> dict:
        return {
            "batchId": self.batchId,
            "quantity": self.quantity,
            "released": bool(self.released),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AllocationItem":
        return cls(
            batchId=int(data.get("batchId", 0)),
            quantity=int(data.get("quantity", 0)),
            released=bool(data.get("released", False)),
        )


@dataclass
class StockLedgerList:
    items: list[StockLedgerEntry] = field(default_factory=list)
    page: int = 1
    pageSize: int = 20
    total: int = 0

    def to_dict(self) -> dict:
        return {
            "items": [item.to_dict() for item in self.items],
            "page": self.page,
            "pageSize": self.pageSize,
            "total": self.total,
        }


@dataclass
class BatchList:
    items: list[Batch] = field(default_factory=list)
    page: int = 1
    pageSize: int = 20
    total: int = 0

    def to_dict(self) -> dict:
        return {
            "items": [item.to_dict() for item in self.items],
            "page": self.page,
            "pageSize": self.pageSize,
            "total": self.total,
        }


def error_response(code: str, message: str) -> dict:
    return {"code": code, "message": message if isinstance(message, str) and message else code}


def is_valid_role(role: Any) -> bool:
    return isinstance(role, str) and role in ROLES


def is_valid_ref_type(ref_type: Any) -> bool:
    return isinstance(ref_type, str) and ref_type in REF_TYPES


def as_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            return default
    return default