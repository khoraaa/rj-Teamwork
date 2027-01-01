"""按批次盘点、录入与审批的数据模型。

本模块定义盘点任务、盘点任务项、批次释放信息、分页响应以及共享存储中
批次、库存流水、审计日志等实体的数据结构。所有模型均提供 to_dict /
from_dict 以便与共享 JSON 存储互操作。
"""
from __future__ import annotations



from dataclasses import dataclass, field
from typing import Any, Optional


# ---------------------------------------------------------------------------
# 状态常量
# ---------------------------------------------------------------------------

COUNT_TASK_STATUS_COUNTING = "counting"
COUNT_TASK_STATUS_REVIEW = "review"
COUNT_TASK_STATUS_APPROVED = "approved"
COUNT_TASK_STATUS_REJECTED = "rejected"
COUNT_TASK_STATUSES = (
    COUNT_TASK_STATUS_COUNTING,
    COUNT_TASK_STATUS_REVIEW,
    COUNT_TASK_STATUS_APPROVED,
    COUNT_TASK_STATUS_REJECTED,
)

REF_TYPE_COUNT_TASK = "COUNT_TASK"


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_optional_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "y"):
            return True
        if lowered in ("false", "0", "no", "n", ""):
            return False
    return default


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _as_optional_str(value: Any) -> Optional[str]:
    if value is None:
        return None
    return str(value)


# ---------------------------------------------------------------------------
# 盘点任务项
# ---------------------------------------------------------------------------


@dataclass
class CountTaskItem:
    """盘点任务中的单个批次快照与实盘数量。"""

    batchId: str
    snapshotQuantity: int = 0
    countedQuantity: Optional[int] = None
    quantity: int = 0
    released: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "batchId": self.batchId,
            "snapshotQuantity": self.snapshotQuantity,
            "countedQuantity": self.countedQuantity,
            "quantity": self.quantity,
            "released": self.released,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CountTaskItem":
        data = data or {}
        snapshot = _as_int(data.get("snapshotQuantity"), 0)
        counted = _as_optional_int(data.get("countedQuantity"))
        quantity = _as_int(data.get("quantity"), snapshot)
        return cls(
            batchId=_as_str(data.get("batchId")),
            snapshotQuantity=snapshot,
            countedQuantity=counted,
            quantity=quantity,
            released=_as_bool(data.get("released"), False),
        )


# ---------------------------------------------------------------------------
# 批次释放信息
# ---------------------------------------------------------------------------


@dataclass
class BatchRelease:
    """审批/驳回响应中的批次释放信息。"""

    batchId: str
    quantity: int = 0
    released: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "batchId": self.batchId,
            "quantity": self.quantity,
            "released": self.released,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "BatchRelease":
        data = data or {}
        return cls(
            batchId=_as_str(data.get("batchId")),
            quantity=_as_int(data.get("quantity"), 0),
            released=_as_bool(data.get("released"), True),
        )


# ---------------------------------------------------------------------------
# 盘点任务
# ---------------------------------------------------------------------------


@dataclass
class CountTask:
    """盘点任务。"""

    id: str
    status: str = COUNT_TASK_STATUS_COUNTING
    warehouseId: str = ""
    batchIds: list[str] = field(default_factory=list)
    items: list[CountTaskItem] = field(default_factory=list)
    createdBy: str = ""
    createdAt: str = ""
    updatedAt: str = ""
    submittedAt: Optional[str] = None
    approvedAt: Optional[str] = None
    rejectedAt: Optional[str] = None
    rejectReason: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "warehouseId": self.warehouseId,
            "batchIds": list(self.batchIds),
            "items": [item.to_dict() for item in self.items],
            "createdBy": self.createdBy,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
            "submittedAt": self.submittedAt,
            "approvedAt": self.approvedAt,
            "rejectedAt": self.rejectedAt,
            "rejectReason": self.rejectReason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CountTask":
        data = data or {}
        raw_items = data.get("items") or []
        items = [
            item if isinstance(item, CountTaskItem) else CountTaskItem.from_dict(item)
            for item in raw_items
            if isinstance(item, (dict, CountTaskItem))
        ]
        raw_batch_ids = data.get("batchIds")
        if isinstance(raw_batch_ids, list):
            batch_ids = [_as_str(b) for b in raw_batch_ids]
        else:
            batch_ids = [item.batchId for item in items]
        return cls(
            id=_as_str(data.get("id")),
            status=_as_str(data.get("status"), COUNT_TASK_STATUS_COUNTING),
            warehouseId=_as_str(data.get("warehouseId")),
            batchIds=batch_ids,
            items=items,
            createdBy=_as_str(data.get("createdBy")),
            createdAt=_as_str(data.get("createdAt")),
            updatedAt=_as_str(data.get("updatedAt")),
            submittedAt=_as_optional_str(data.get("submittedAt")),
            approvedAt=_as_optional_str(data.get("approvedAt")),
            rejectedAt=_as_optional_str(data.get("rejectedAt")),
            rejectReason=_as_optional_str(data.get("rejectReason")),
        )


# ---------------------------------------------------------------------------
# 分页响应
# ---------------------------------------------------------------------------


@dataclass
class CountTaskPage:
    """盘点任务分页响应。"""

    items: list[CountTask] = field(default_factory=list)
    total: int = 0
    page: int = 1
    pageSize: int = 20

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [
                item.to_dict() if isinstance(item, CountTask) else dict(item)
                for item in self.items
            ],
            "total": self.total,
            "page": self.page,
            "pageSize": self.pageSize,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CountTaskPage":
        data = data or {}
        raw_items = data.get("items") or []
        items = [
            item if isinstance(item, CountTask) else CountTask.from_dict(item)
            for item in raw_items
            if isinstance(item, (dict, CountTask))
        ]
        return cls(
            items=items,
            total=_as_int(data.get("total"), len(items)),
            page=_as_int(data.get("page"), 1),
            pageSize=_as_int(data.get("pageSize"), 20),
        )


# ---------------------------------------------------------------------------
# 批次
# ---------------------------------------------------------------------------


@dataclass
class Batch:
    """库存批次（共享存储中的 batches 实体）。"""

    id: str
    warehouseId: str = ""
    ownerId: str = ""
    skuId: str = ""
    batchNo: str = ""
    quantity: int = 0
    reserved: int = 0
    status: str = ""
    expiryDate: str = ""
    frozen: bool = False
    createdAt: str = ""
    updatedAt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "skuId": self.skuId,
            "batchNo": self.batchNo,
            "quantity": self.quantity,
            "reserved": self.reserved,
            "status": self.status,
            "expiryDate": self.expiryDate,
            "frozen": self.frozen,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Batch":
        data = data or {}
        return cls(
            id=_as_str(data.get("id")),
            warehouseId=_as_str(data.get("warehouseId")),
            ownerId=_as_str(data.get("ownerId")),
            skuId=_as_str(data.get("skuId")),
            batchNo=_as_str(data.get("batchNo")),
            quantity=_as_int(data.get("quantity"), 0),
            reserved=_as_int(data.get("reserved"), 0),
            status=_as_str(data.get("status")),
            expiryDate=_as_str(data.get("expiryDate")),
            frozen=_as_bool(data.get("frozen"), False),
            createdAt=_as_str(data.get("createdAt")),
            updatedAt=_as_str(data.get("updatedAt")),
        )


# ---------------------------------------------------------------------------
# 库存流水
# ---------------------------------------------------------------------------


@dataclass
class StockLedgerEntry:
    """库存流水（共享存储中的 stockLedger 实体）。"""

    id: str
    batchId: str = ""
    warehouseId: str = ""
    skuId: str = ""
    delta: int = 0
    refType: str = ""
    refId: str = ""
    occurredAt: str = ""
    operatorId: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "batchId": self.batchId,
            "warehouseId": self.warehouseId,
            "skuId": self.skuId,
            "delta": self.delta,
            "refType": self.refType,
            "refId": self.refId,
            "occurredAt": self.occurredAt,
            "operatorId": self.operatorId,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "StockLedgerEntry":
        data = data or {}
        return cls(
            id=_as_str(data.get("id")),
            batchId=_as_str(data.get("batchId")),
            warehouseId=_as_str(data.get("warehouseId")),
            skuId=_as_str(data.get("skuId")),
            delta=_as_int(data.get("delta"), 0),
            refType=_as_str(data.get("refType")),
            refId=_as_str(data.get("refId")),
            occurredAt=_as_str(data.get("occurredAt")),
            operatorId=_as_str(data.get("operatorId")),
            note=_as_str(data.get("note")),
        )


# ---------------------------------------------------------------------------
# 审计日志
# ---------------------------------------------------------------------------


@dataclass
class AuditLog:
    """审计日志（共享存储中的 auditLogs 实体）。"""

    id: str
    operatorId: str = ""
    action: str = ""
    objectType: str = ""
    objectId: str = ""
    occurredAt: str = ""
    warehouseId: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "operatorId": self.operatorId,
            "action": self.action,
            "objectType": self.objectType,
            "objectId": self.objectId,
            "occurredAt": self.occurredAt,
            "warehouseId": self.warehouseId,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "AuditLog":
        data = data or {}
        return cls(
            id=_as_str(data.get("id")),
            operatorId=_as_str(data.get("operatorId")),
            action=_as_str(data.get("action")),
            objectType=_as_str(data.get("objectType")),
            objectId=_as_str(data.get("objectId")),
            occurredAt=_as_str(data.get("occurredAt")),
            warehouseId=_as_str(data.get("warehouseId")),
            detail=_as_str(data.get("detail")),
        )