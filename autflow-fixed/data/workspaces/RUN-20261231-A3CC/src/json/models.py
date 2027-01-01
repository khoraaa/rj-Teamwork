"""本地 JSON 持久化数据模型与异常类型。

本模块定义 JSON 存储层使用的数据结构（BatchRecord、LedgerEntry、
JsonStoreData、AllocationResult）以及异常类型（JsonStoreError 及其子类）。
所有类型均为纯标准库实现，不依赖外部服务。
"""
from __future__ import annotations



from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------------------
# 异常类型
# ---------------------------------------------------------------------------

class JsonStoreError(Exception):
    """JSON 存储层公共异常基类。

    属性：
        code: 错误码字符串。
        message: 人类可读的错误描述。
        status: 建议的 HTTP 状态码。
    """

    code: str = "STORAGE_ERROR"
    status: int = 500

    def __init__(self, message: str = "", *, code: Optional[str] = None,
                 status: Optional[int] = None) -> None:
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.message = message or self.__class__.__name__
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        """返回错误响应体结构。"""
        return {"code": self.code, "message": self.message}

    def to_response(self) -> tuple[int, dict[str, Any]]:
        """返回 (status, body) 形式的错误响应。"""
        return self.status, self.to_dict()


class JsonValidationError(JsonStoreError):
    """输入数据校验失败（映射 400，code=VALIDATION_ERROR）。"""

    code = "VALIDATION_ERROR"
    status = 400


class JsonIntegrityError(JsonStoreError):
    """数据不变量被破坏（映射 409，code=INVALID_STATE）。"""

    code = "INVALID_STATE"
    status = 409


class JsonStorageError(JsonStoreError):
    """文件不可读/不可写等存储故障（映射 500，code=STORAGE_ERROR）。"""

    code = "STORAGE_ERROR"
    status = 500


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class BatchRecord:
    """批次记录。

    字段与设计契约一致；quantity 与 reserved 为整数，且应满足
    quantity >= reserved >= 0。
    """

    id: str
    batchNo: str
    warehouseId: str
    ownerId: str
    skuId: str
    quantity: int
    reserved: int
    expiryDate: str
    frozen: bool
    receivedAt: str = ""
    createdAt: str = ""
    updatedAt: str = ""

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 化的字典。"""
        return {
            "id": self.id,
            "batchNo": self.batchNo,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "skuId": self.skuId,
            "quantity": self.quantity,
            "reserved": self.reserved,
            "expiryDate": self.expiryDate,
            "frozen": self.frozen,
            "receivedAt": self.receivedAt,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BatchRecord":
        """从字典构造批次记录。"""
        return cls(
            id=str(data.get("id", "")),
            batchNo=str(data.get("batchNo", "")),
            warehouseId=str(data.get("warehouseId", "")),
            ownerId=str(data.get("ownerId", "")),
            skuId=str(data.get("skuId", "")),
            quantity=int(data.get("quantity", 0)),
            reserved=int(data.get("reserved", 0)),
            expiryDate=str(data.get("expiryDate", "")),
            frozen=bool(data.get("frozen", False)),
            receivedAt=str(data.get("receivedAt", "")),
            createdAt=str(data.get("createdAt", "")),
            updatedAt=str(data.get("updatedAt", "")),
        )


@dataclass
class LedgerEntry:
    """库存流水记录。"""

    id: str
    batchId: str
    delta: int
    type: str
    occurredAt: str
    refType: str = ""
    refId: str = ""
    operatorId: str = ""
    warehouseId: str = ""
    ownerId: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 化的字典。"""
        return {
            "id": self.id,
            "batchId": self.batchId,
            "delta": self.delta,
            "type": self.type,
            "occurredAt": self.occurredAt,
            "refType": self.refType,
            "refId": self.refId,
            "operatorId": self.operatorId,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LedgerEntry":
        """从字典构造流水记录。"""
        return cls(
            id=str(data.get("id", "")),
            batchId=str(data.get("batchId", "")),
            delta=int(data.get("delta", 0)),
            type=str(data.get("type", "")),
            occurredAt=str(data.get("occurredAt", "")),
            refType=str(data.get("refType", "")),
            refId=str(data.get("refId", "")),
            operatorId=str(data.get("operatorId", "")),
            warehouseId=str(data.get("warehouseId", "")),
            ownerId=str(data.get("ownerId", "")),
            note=str(data.get("note", "")),
        )


@dataclass
class JsonStoreData:
    """JSON 存储根结构。

    保留设计契约中列出的全部根键；额外键可通过 extra 保留。
    """

    version: int = 1
    updatedAt: str = ""
    warehouses: list[Any] = field(default_factory=list)
    owners: list[Any] = field(default_factory=list)
    skus: list[Any] = field(default_factory=list)
    accounts: list[Any] = field(default_factory=list)
    inboundOrders: list[Any] = field(default_factory=list)
    outboundOrders: list[Any] = field(default_factory=list)
    batches: list[Any] = field(default_factory=list)
    allocations: list[Any] = field(default_factory=list)
    countTasks: list[Any] = field(default_factory=list)
    stockLedger: list[Any] = field(default_factory=list)
    auditLogs: list[Any] = field(default_factory=list)
    sessions: list[Any] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 化的字典，保留额外键。"""
        result: dict[str, Any] = {
            "version": self.version,
            "updatedAt": self.updatedAt,
            "warehouses": list(self.warehouses),
            "owners": list(self.owners),
            "skus": list(self.skus),
            "accounts": list(self.accounts),
            "inboundOrders": list(self.inboundOrders),
            "outboundOrders": list(self.outboundOrders),
            "batches": list(self.batches),
            "allocations": list(self.allocations),
            "countTasks": list(self.countTasks),
            "stockLedger": list(self.stockLedger),
            "auditLogs": list(self.auditLogs),
            "sessions": list(self.sessions),
        }
        for key, value in self.extra.items():
            if key not in result:
                result[key] = value
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JsonStoreData":
        """从字典构造存储根结构。"""
        known = {
            "version", "updatedAt", "warehouses", "owners", "skus", "accounts",
            "inboundOrders", "outboundOrders", "batches", "allocations",
            "countTasks", "stockLedger", "auditLogs", "sessions",
        }
        extra = {k: v for k, v in data.items() if k not in known}
        return cls(
            version=int(data.get("version", 1)),
            updatedAt=str(data.get("updatedAt", "")),
            warehouses=list(data.get("warehouses", []) or []),
            owners=list(data.get("owners", []) or []),
            skus=list(data.get("skus", []) or []),
            accounts=list(data.get("accounts", []) or []),
            inboundOrders=list(data.get("inboundOrders", []) or []),
            outboundOrders=list(data.get("outboundOrders", []) or []),
            batches=list(data.get("batches", []) or []),
            allocations=list(data.get("allocations", []) or []),
            countTasks=list(data.get("countTasks", []) or []),
            stockLedger=list(data.get("stockLedger", []) or []),
            auditLogs=list(data.get("auditLogs", []) or []),
            sessions=list(data.get("sessions", []) or []),
            extra=extra,
        )


@dataclass
class AllocationResult:
    """分配结果。"""

    batchId: str
    quantity: int
    released: int = 0

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 化的字典。"""
        return {
            "batchId": self.batchId,
            "quantity": self.quantity,
            "released": self.released,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AllocationResult":
        """从字典构造分配结果。"""
        return cls(
            batchId=str(data.get("batchId", "")),
            quantity=int(data.get("quantity", 0)),
            released=int(data.get("released", 0)),
        )


__all__ = [
    "BatchRecord",
    "LedgerEntry",
    "JsonStoreData",
    "AllocationResult",
    "JsonStoreError",
    "JsonValidationError",
    "JsonIntegrityError",
    "JsonStorageError",
]