"""履约流转、取消与并发控制服务。"""
from __future__ import annotations


import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Callable, Optional

from src.m4.models import (
    AllocationView,
    AuditLogEntry,
    BatchView,
    OutboundOrderView,
    ServiceError,
    StockLedgerEntry,
)


# ----------------------------------------------------------------------
# 兼容保留：履约状态机（原有公开接口）
# ----------------------------------------------------------------------
class FulfillmentError(Exception):
    """履约相关异常基类。"""


class FulfillmentNotFoundError(FulfillmentError):
    """履约单不存在。"""


class InvalidStateTransitionError(FulfillmentError):
    """非法的状态流转。"""


class ConcurrencyConflictError(FulfillmentError):
    """并发冲突。"""


class CancellationNotAllowedError(FulfillmentError):
    """当前状态不允许取消。"""


class FulfillmentStatus(str, Enum):
    """履约状态。"""

    PENDING = "pending"
    PROCESSING = "processing"
    SHIPPED = "shipped"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


_ALLOWED_TRANSITIONS: dict[FulfillmentStatus, frozenset[FulfillmentStatus]] = {
    FulfillmentStatus.PENDING: frozenset(
        {FulfillmentStatus.PROCESSING, FulfillmentStatus.CANCELLED}
    ),
    FulfillmentStatus.PROCESSING: frozenset(
        {FulfillmentStatus.SHIPPED, FulfillmentStatus.CANCELLED}
    ),
    FulfillmentStatus.SHIPPED: frozenset({FulfillmentStatus.COMPLETED}),
    FulfillmentStatus.COMPLETED: frozenset(),
    FulfillmentStatus.CANCELLED: frozenset(),
}

_CANCELLABLE_STATUSES: frozenset[FulfillmentStatus] = frozenset(
    {FulfillmentStatus.PENDING, FulfillmentStatus.PROCESSING}
)


@dataclass
class FulfillmentRecord:
    """履约单记录。"""

    fulfillment_id: str
    order_id: str
    status: FulfillmentStatus = FulfillmentStatus.PENDING
    version: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    cancelled_at: Optional[datetime] = None
    cancel_reason: Optional[str] = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "fulfillment_id": self.fulfillment_id,
            "order_id": self.order_id,
            "status": self.status.value,
            "version": self.version,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "cancelled_at": self.cancelled_at.isoformat() if self.cancelled_at else None,
            "cancel_reason": self.cancel_reason,
            "history": list(self.history),
        }


class FulfillmentService:
    """履约流转、取消与并发控制服务（内存实现，保留原有接口）。"""

    def __init__(self, clock: Optional[Callable[[], datetime]] = None) -> None:
        self._lock = threading.RLock()
        self._records: dict[str, FulfillmentRecord] = {}
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        return self._clock()

    def _get_record(self, fulfillment_id: str) -> FulfillmentRecord:
        record = self._records.get(fulfillment_id)
        if record is None:
            raise FulfillmentNotFoundError(f"履约单不存在: {fulfillment_id}")
        return record

    def _check_version(self, record: FulfillmentRecord, expected_version: Optional[int]) -> None:
        if expected_version is not None and record.version != expected_version:
            raise ConcurrencyConflictError(
                f"版本冲突: 期望 {expected_version}, 实际 {record.version}"
            )

    def _append_history(
        self,
        record: FulfillmentRecord,
        action: str,
        from_status: Optional[FulfillmentStatus],
        to_status: FulfillmentStatus,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        entry: dict[str, Any] = {
            "action": action,
            "from_status": from_status.value if from_status else None,
            "to_status": to_status.value,
            "timestamp": self._now().isoformat(),
            "version": record.version,
        }
        if extra:
            entry.update(extra)
        record.history.append(entry)

    def create_fulfillment(self, fulfillment_id: str, order_id: str) -> dict[str, Any]:
        with self._lock:
            if fulfillment_id in self._records:
                raise FulfillmentError(f"履约单已存在: {fulfillment_id}")
            now = self._now()
            record = FulfillmentRecord(
                fulfillment_id=fulfillment_id,
                order_id=order_id,
                status=FulfillmentStatus.PENDING,
                version=0,
                created_at=now,
                updated_at=now,
            )
            self._append_history(record, "create", None, FulfillmentStatus.PENDING)
            self._records[fulfillment_id] = record
            return record.to_dict()

    def get_fulfillment(self, fulfillment_id: str) -> dict[str, Any]:
        with self._lock:
            return self._get_record(fulfillment_id).to_dict()

    def list_fulfillments(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r.to_dict() for r in self._records.values()]

    def transition(
        self,
        fulfillment_id: str,
        target_status: FulfillmentStatus,
        expected_version: Optional[int] = None,
    ) -> dict[str, Any]:
        with self._lock:
            record = self._get_record(fulfillment_id)
            self._check_version(record, expected_version)
            current = record.status
            allowed = _ALLOWED_TRANSITIONS.get(current, frozenset())
            if target_status not in allowed:
                raise InvalidStateTransitionError(
                    f"非法状态流转: {current.value} -> {target_status.value}"
                )
            record.status = target_status
            record.version += 1
            record.updated_at = self._now()
            self._append_history(record, "transition", current, target_status)
            return record.to_dict()

    def start_processing(
        self, fulfillment_id: str, expected_version: Optional[int] = None
    ) -> dict[str, Any]:
        return self.transition(
            fulfillment_id, FulfillmentStatus.PROCESSING, expected_version
        )

    def ship(
        self, fulfillment_id: str, expected_version: Optional[int] = None
    ) -> dict[str, Any]:
        return self.transition(
            fulfillment_id, FulfillmentStatus.SHIPPED, expected_version
        )

    def complete(
        self, fulfillment_id: str, expected_version: Optional[int] = None
    ) -> dict[str, Any]:
        return self.transition(
            fulfillment_id, FulfillmentStatus.COMPLETED, expected_version
        )

    def cancel(
        self,
        fulfillment_id: str,
        reason: Optional[str] = None,
        expected_version: Optional[int] = None,
    ) -> dict[str, Any]:
        with self._lock:
            record = self._get_record(fulfillment_id)
            self._check_version(record, expected_version)
            current = record.status
            if current not in _CANCELLABLE_STATUSES:
                raise CancellationNotAllowedError(
                    f"当前状态不允许取消: {current.value}"
                )
            now = self._now()
            record.status = FulfillmentStatus.CANCELLED
            record.version += 1
            record.updated_at = now
            record.cancelled_at = now
            record.cancel_reason = reason
            self._append_history(
                record,
                "cancel",
                current,
                FulfillmentStatus.CANCELLED,
                {"reason": reason},
            )
            return record.to_dict()

    def compare_and_swap(
        self,
        fulfillment_id: str,
        expected_version: int,
        target_status: FulfillmentStatus,
    ) -> dict[str, Any]:
        return self.transition(fulfillment_id, target_status, expected_version)

    def retry_transition(
        self,
        fulfillment_id: str,
        target_status: FulfillmentStatus,
        max_retries: int = 3,
        retry_delay: float = 0.01,
    ) -> dict[str, Any]:
        last_error: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            try:
                with self._lock:
                    record = self._get_record(fulfillment_id)
                    version = record.version
                return self.transition(fulfillment_id, target_status, version)
            except ConcurrencyConflictError as exc:
                last_error = exc
                if attempt < max_retries:
                    time.sleep(retry_delay)
        assert last_error is not None
        raise last_error


_default_service: Optional[FulfillmentService] = None
_default_lock = threading.Lock()


def get_service() -> FulfillmentService:
    global _default_service
    if _default_service is None:
        with _default_lock:
            if _default_service is None:
                _default_service = FulfillmentService()
    return _default_service


def reset_service() -> None:
    global _default_service
    with _default_lock:
        _default_service = None


# ----------------------------------------------------------------------
# m4 出库履约服务：状态常量、错误码、持久化与订单级互斥锁
# ----------------------------------------------------------------------
ORDER_STATUS_CREATED = "created"
ORDER_STATUS_PARTIALLY_ALLOCATED = "partially_allocated"
ORDER_STATUS_ALLOCATED = "allocated"
ORDER_STATUS_PICKED = "picked"
ORDER_STATUS_PACKED = "packed"
ORDER_STATUS_SHIPPED = "shipped"
ORDER_STATUS_CANCELLED = "cancelled"

ALLOCATABLE_STATUSES = frozenset(
    {ORDER_STATUS_CREATED, ORDER_STATUS_PARTIALLY_ALLOCATED}
)
CANCELLABLE_STATUSES = frozenset(
    {
        ORDER_STATUS_CREATED,
        ORDER_STATUS_PARTIALLY_ALLOCATED,
        ORDER_STATUS_ALLOCATED,
    }
)

ROLE_PLATFORM_ADMIN = "platform_admin"
ROLE_OWNER = "owner"
ROLE_WAREHOUSE_KEEPER = "warehouse_keeper"
ROLE_WAREHOUSE_SUPERVISOR = "warehouse_supervisor"

REF_TYPE_OUTBOUND_ORDER = "OUTBOUND_ORDER"
OBJECT_TYPE_OUTBOUND_ORDER = "OUTBOUND_ORDER"
OBJECT_TYPE_BATCH = "BATCH"

_CODE_UNAUTHORIZED = "UNAUTHORIZED"
_CODE_FORBIDDEN = "FORBIDDEN"
_CODE_NOT_FOUND = "NOT_FOUND"
_CODE_INVALID_STATE = "INVALID_STATE"


# ----------------------------------------------------------------------
# 订单级互斥锁注册表
# ----------------------------------------------------------------------
_locks_guard = threading.Lock()
_order_locks: dict[tuple[str, str], threading.RLock] = {}


def _order_lock(store_path: str, order_id: str) -> threading.RLock:
    key = (store_path, order_id)
    with _locks_guard:
        lock = _order_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _order_locks[key] = lock
        return lock


# ----------------------------------------------------------------------
# 存储路径与读写
# ----------------------------------------------------------------------
def _resolve_store_path(data_dir: Optional[str]) -> str:
    if data_dir:
        return os.path.join(data_dir, "db.json")
    env_file = os.environ.get("DATA_FILE")
    if env_file:
        return env_file
    return os.path.join("data", "db.json")


def _empty_db() -> dict[str, Any]:
    return {
        "outboundOrders": [],
        "batches": [],
        "stockLedger": [],
        "auditLogs": [],
    }


def _load_db(store_path: str) -> dict[str, Any]:
    if not os.path.exists(store_path):
        return _empty_db()
    try:
        with open(store_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return _empty_db()
    if not isinstance(data, dict):
        return _empty_db()
    db = _empty_db()
    for key in db:
        value = data.get(key)
        if isinstance(value, list):
            db[key] = value
    return db


def _save_db(store_path: str, db: dict[str, Any]) -> None:
    directory = os.path.dirname(store_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_path = f"{store_path}.{uuid.uuid4().hex}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, store_path)


# ----------------------------------------------------------------------
# 业务时间
# ----------------------------------------------------------------------
def _resolve_now(now: Optional[str]) -> str:
    if now:
        return now
    env_now = os.environ.get("APP_NOW")
    if env_now:
        return env_now
    return date.today().isoformat()


# ----------------------------------------------------------------------
# 鉴权与对象级隔离
# ----------------------------------------------------------------------
def _require_actor(actor: Optional[dict]) -> dict:
    if not isinstance(actor, dict):
        raise ServiceError(401, _CODE_UNAUTHORIZED, "缺少有效身份信息")
    role = actor.get("role")
    actor_id = actor.get("id")
    if not role or not actor_id:
        raise ServiceError(401, _CODE_UNAUTHORIZED, "缺少有效身份信息")
    return actor


def _can_view_order(order: dict, actor: dict) -> bool:
    role = actor.get("role")
    if role == ROLE_PLATFORM_ADMIN:
        return True
    if role == ROLE_OWNER:
        return order.get("ownerId") == actor.get("id")
    if role in (ROLE_WAREHOUSE_KEEPER, ROLE_WAREHOUSE_SUPERVISOR):
        return order.get("warehouseId") == actor.get("warehouseId")
    return False


def _can_view_batch(batch: dict, actor: dict) -> bool:
    role = actor.get("role")
    if role == ROLE_PLATFORM_ADMIN:
        return True
    if role == ROLE_OWNER:
        return batch.get("ownerId") == actor.get("id")
    if role in (ROLE_WAREHOUSE_KEEPER, ROLE_WAREHOUSE_SUPERVISOR):
        return batch.get("warehouseId") == actor.get("warehouseId")
    return False


def _find_order(db: dict[str, Any], order_id: str) -> Optional[dict]:
    for order in db["outboundOrders"]:
        if isinstance(order, dict) and order.get("id") == order_id:
            return order
    return None


def _find_batch(db: dict[str, Any], batch_id: str) -> Optional[dict]:
    for batch in db["batches"]:
        if isinstance(batch, dict) and batch.get("id") == batch_id:
            return batch
    return None


def _visible_order(db: dict[str, Any], order_id: str, actor: dict) -> dict:
    order = _find_order(db, order_id)
    if order is None or not _can_view_order(order, actor):
        raise ServiceError(404, _CODE_NOT_FOUND, f"出库单不存在: {order_id}")
    return order


def _require_keeper_for_order(order: dict, actor: dict) -> None:
    role = actor.get("role")
    if role != ROLE_WAREHOUSE_KEEPER:
        raise ServiceError(403, _CODE_FORBIDDEN, "仅本仓仓管员可执行该操作")
    if order.get("warehouseId") != actor.get("warehouseId"):
        raise ServiceError(403, _CODE_FORBIDDEN, "仅本仓仓管员可执行该操作")


def _require_owner_or_admin_for_order(order: dict, actor: dict) -> None:
    role = actor.get("role")
    if role == ROLE_PLATFORM_ADMIN:
        return
    if role == ROLE_OWNER and order.get("ownerId") == actor.get("id"):
        return
    raise ServiceError(403, _CODE_FORBIDDEN, "无权执行该操作")


# ----------------------------------------------------------------------
# 视图构造
# ----------------------------------------------------------------------
def _order_to_view(order: dict) -> OutboundOrderView:
    allocations: list[AllocationView] = []
    for raw in order.get("allocations") or []:
        if not isinstance(raw, dict):
            continue
        allocations.append(
            AllocationView(
                id=str(raw.get("id", "")),
                orderId=str(raw.get("orderId", order.get("id", ""))),
                batchId=str(raw.get("batchId", "")),
                quantity=int(raw.get("quantity", 0)),
                released=bool(raw.get("released", False)),
                createdAt=raw.get("createdAt"),
            )
        )
    return OutboundOrderView(
        id=str(order.get("id", "")),
        warehouseId=str(order.get("warehouseId", "")),
        ownerId=str(order.get("ownerId", "")),
        skuId=str(order.get("skuId", "")),
        quantity=int(order.get("quantity", 0)),
        allocatedQuantity=int(order.get("allocatedQuantity", 0)),
        status=str(order.get("status", ORDER_STATUS_CREATED)),
        allocations=allocations,
        createdAt=order.get("createdAt"),
        updatedAt=order.get("updatedAt"),
    )


def _batch_to_view(batch: dict) -> BatchView:
    return BatchView(
        id=str(batch.get("id", "")),
        warehouseId=str(batch.get("warehouseId", "")),
        ownerId=str(batch.get("ownerId", "")),
        skuId=str(batch.get("skuId", "")),
        quantity=int(batch.get("quantity", 0)),
        reserved=int(batch.get("reserved", 0)),
        expiryDate=str(batch.get("expiryDate", "")),
        frozen=bool(batch.get("frozen", False)),
    )


def _ledger_to_view(entry: dict) -> StockLedgerEntry:
    return StockLedgerEntry(
        id=str(entry.get("id", "")),
        batchId=str(entry.get("batchId", "")),
        delta=int(entry.get("delta", 0)),
        refType=str(entry.get("refType", "")),
        refId=str(entry.get("refId", "")),
        occurredAt=str(entry.get("occurredAt", "")),
    )


def _append_audit(
    db: dict[str, Any],
    actor: dict,
    action: str,
    object_type: str,
    object_id: str,
    occurred_at: str,
    detail: Optional[dict[str, Any]] = None,
) -> None:
    entry = AuditLogEntry(
        id=f"aud-{uuid.uuid4().hex[:12]}",
        actorId=str(actor.get("id", "")),
        actorRole=str(actor.get("role", "")),
        action=action,
        objectType=object_type,
        objectId=object_id,
        occurredAt=occurred_at,
        detail=detail,
    )
    db["auditLogs"].append(entry.to_dict())


def _unreleased_allocations(order: dict) -> list[dict]:
    result: list[dict] = []
    for raw in order.get("allocations") or []:
        if isinstance(raw, dict) and not bool(raw.get("released", False)):
            result.append(raw)
    return result


def _recompute_allocated_quantity(order: dict) -> int:
    total = 0
    for raw in order.get("allocations") or []:
        if isinstance(raw, dict) and not bool(raw.get("released", False)):
            total += int(raw.get("quantity", 0))
    return total


# ----------------------------------------------------------------------
# 状态迁移公共实现
# ----------------------------------------------------------------------
def _transition_order(
    order_id: str,
    actor: Optional[dict],
    data_dir: Optional[str],
    now: Optional[str],
    *,
    action: str,
    required_status: str,
    target_status: str,
    permission_check: Callable[[dict, dict], None],
) -> OutboundOrderView:
    actor = _require_actor(actor)
    store_path = _resolve_store_path(data_dir)
    occurred_at = _resolve_now(now)
    lock = _order_lock(store_path, order_id)
    with lock:
        db = _load_db(store_path)
        order = _visible_order(db, order_id, actor)
        permission_check(order, actor)
        current = str(order.get("status", ""))
        if current != required_status:
            raise ServiceError(
                409,
                _CODE_INVALID_STATE,
                f"当前状态 {current} 不允许执行 {action}",
            )
        order["status"] = target_status
        order["updatedAt"] = occurred_at
        _append_audit(
            db,
            actor,
            action,
            OBJECT_TYPE_OUTBOUND_ORDER,
            order_id,
            occurred_at,
            {"fromStatus": current, "toStatus": target_status},
        )
        _save_db(store_path, db)
        return _order_to_view(order)


# ----------------------------------------------------------------------
# 公开服务接口
# ----------------------------------------------------------------------
def allocate_outbound_order(
    order_id: str,
    actor: dict,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> OutboundOrderView:
    actor = _require_actor(actor)
    store_path = _resolve_store_path(data_dir)
    occurred_at = _resolve_now(now)
    lock = _order_lock(store_path, order_id)
    with lock:
        db = _load_db(store_path)
        order = _visible_order(db, order_id, actor)
        _require_owner_or_admin_for_order(order, actor)
        current = str(order.get("status", ""))
        if current not in ALLOCATABLE_STATUSES:
            raise ServiceError(
                409,
                _CODE_INVALID_STATE,
                f"当前状态 {current} 不允许分配",
            )
        remaining = int(order.get("quantity", 0)) - _recompute_allocated_quantity(order)
        if remaining < 0:
            remaining = 0

        candidates: list[dict] = []
        for batch in db["batches"]:
            if not isinstance(batch, dict):
                continue
            if batch.get("warehouseId") != order.get("warehouseId"):
                continue
            if batch.get("ownerId") != order.get("ownerId"):
                continue
            if batch.get("skuId") != order.get("skuId"):
                continue
            if bool(batch.get("frozen", False)):
                continue
            expiry = str(batch.get("expiryDate", ""))
            if expiry and occurred_at > expiry:
                continue
            available = int(batch.get("quantity", 0)) - int(batch.get("reserved", 0))
            if available <= 0:
                continue
            candidates.append(batch)

        candidates.sort(key=lambda b: (str(b.get("expiryDate", "")), str(b.get("id", ""))))

        allocations = order.setdefault("allocations", [])
        for batch in candidates:
            if remaining <= 0:
                break
            available = int(batch.get("quantity", 0)) - int(batch.get("reserved", 0))
            if available <= 0:
                continue
            take = min(available, remaining)
            if take <= 0:
                continue
            batch["reserved"] = int(batch.get("reserved", 0)) + take
            allocations.append(
                {
                    "id": f"alloc-{uuid.uuid4().hex[:12]}",
                    "orderId": order_id,
                    "batchId": str(batch.get("id", "")),
                    "quantity": take,
                    "released": False,
                    "createdAt": occurred_at,
                }
            )
            remaining -= take

        allocated_quantity = _recompute_allocated_quantity(order)
        order["allocatedQuantity"] = allocated_quantity
        total_quantity = int(order.get("quantity", 0))
        if allocated_quantity <= 0:
            order["status"] = ORDER_STATUS_CREATED
        elif allocated_quantity < total_quantity:
            order["status"] = ORDER_STATUS_PARTIALLY_ALLOCATED
        else:
            order["status"] = ORDER_STATUS_ALLOCATED
        order["updatedAt"] = occurred_at
        _append_audit(
            db,
            actor,
            "allocate",
            OBJECT_TYPE_OUTBOUND_ORDER,
            order_id,
            occurred_at,
            {
                "fromStatus": current,
                "toStatus": order["status"],
                "allocatedQuantity": allocated_quantity,
            },
        )
        _save_db(store_path, db)
        return _order_to_view(order)


def pick_outbound_order(
    order_id: str,
    actor: dict,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> OutboundOrderView:
    return _transition_order(
        order_id,
        actor,
        data_dir,
        now,
        action="pick",
        required_status=ORDER_STATUS_ALLOCATED,
        target_status=ORDER_STATUS_PICKED,
        permission_check=_require_keeper_for_order,
    )


def pack_outbound_order(
    order_id: str,
    actor: dict,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> OutboundOrderView:
    return _transition_order(
        order_id,
        actor,
        data_dir,
        now,
        action="pack",
        required_status=ORDER_STATUS_PICKED,
        target_status=ORDER_STATUS_PACKED,
        permission_check=_require_keeper_for_order,
    )


def ship_outbound_order(
    order_id: str,
    actor: dict,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> OutboundOrderView:
    actor = _require_actor(actor)
    store_path = _resolve_store_path(data_dir)
    occurred_at = _resolve_now(now)
    lock = _order_lock(store_path, order_id)
    with lock:
        db = _load_db(store_path)
        order = _visible_order(db, order_id, actor)
        _require_keeper_for_order(order, actor)
        current = str(order.get("status", ""))
        if current != ORDER_STATUS_PACKED:
            raise ServiceError(
                409,
                _CODE_INVALID_STATE,
                f"当前状态 {current} 不允许发货",
            )

        unreleased = _unreleased_allocations(order)
        allocated_quantity = int(order.get("allocatedQuantity", 0))
        total_unreleased = sum(int(a.get("quantity", 0)) for a in unreleased)
        if total_unreleased != allocated_quantity:
            raise ServiceError(
                409,
                _CODE_INVALID_STATE,
                "订单锁定数量与分配记录不一致",
            )

        # 先校验所有批次，确保不破坏不变量后再落盘
        batch_updates: list[tuple[dict, int]] = []
        for alloc in unreleased:
            batch_id = str(alloc.get("batchId", ""))
            batch = _find_batch(db, batch_id)
            if batch is None:
                raise ServiceError(
                    409,
                    _CODE_INVALID_STATE,
                    f"批次不存在: {batch_id}",
                )
            qty = int(alloc.get("quantity", 0))
            new_quantity = int(batch.get("quantity", 0)) - qty
            new_reserved = int(batch.get("reserved", 0)) - qty
            if new_quantity < 0 or new_reserved < 0 or new_quantity < new_reserved:
                raise ServiceError(
                    409,
                    _CODE_INVALID_STATE,
                    f"批次 {batch_id} 库存不足或锁定异常",
                )
            batch_updates.append((batch, qty))

        for batch, qty in batch_updates:
            batch["quantity"] = int(batch.get("quantity", 0)) - qty
            batch["reserved"] = int(batch.get("reserved", 0)) - qty

        for alloc in unreleased:
            alloc["released"] = True

        for alloc in unreleased:
            qty = int(alloc.get("quantity", 0))
            entry = StockLedgerEntry(
                id=f"led-{uuid.uuid4().hex[:12]}",
                batchId=str(alloc.get("batchId", "")),
                delta=-qty,
                refType=REF_TYPE_OUTBOUND_ORDER,
                refId=order_id,
                occurredAt=occurred_at,
            )
            db["stockLedger"].append(entry.to_dict())

        order["status"] = ORDER_STATUS_SHIPPED
        order["updatedAt"] = occurred_at
        _append_audit(
            db,
            actor,
            "ship",
            OBJECT_TYPE_OUTBOUND_ORDER,
            order_id,
            occurred_at,
            {"fromStatus": current, "toStatus": ORDER_STATUS_SHIPPED},
        )
        _save_db(store_path, db)
        return _order_to_view(order)


def cancel_outbound_order(
    order_id: str,
    actor: dict,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> OutboundOrderView:
    actor = _require_actor(actor)
    store_path = _resolve_store_path(data_dir)
    occurred_at = _resolve_now(now)
    lock = _order_lock(store_path, order_id)
    with lock:
        db = _load_db(store_path)
        order = _visible_order(db, order_id, actor)
        _require_owner_or_admin_for_order(order, actor)
        current = str(order.get("status", ""))
        if current not in CANCELLABLE_STATUSES:
            raise ServiceError(
                409,
                _CODE_INVALID_STATE,
                f"当前状态 {current} 不允许取消",
            )

        unreleased = _unreleased_allocations(order)
        for alloc in unreleased:
            batch_id = str(alloc.get("batchId", ""))
            batch = _find_batch(db, batch_id)
            if batch is None:
                raise ServiceError(
                    409,
                    _CODE_INVALID_STATE,
                    f"批次不存在: {batch_id}",
                )
            qty = int(alloc.get("quantity", 0))
            new_reserved = int(batch.get("reserved", 0)) - qty
            if new_reserved < 0:
                raise ServiceError(
                    409,
                    _CODE_INVALID_STATE,
                    f"批次 {batch_id} 锁定数量异常",
                )
            batch["reserved"] = new_reserved

        for alloc in unreleased:
            alloc["released"] = True

        order["status"] = ORDER_STATUS_CANCELLED
        order["updatedAt"] = occurred_at
        _append_audit(
            db,
            actor,
            "cancel",
            OBJECT_TYPE_OUTBOUND_ORDER,
            order_id,
            occurred_at,
            {"fromStatus": current, "toStatus": ORDER_STATUS_CANCELLED},
        )
        _save_db(store_path, db)
        return _order_to_view(order)


def get_outbound_order(
    order_id: str,
    actor: dict,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> OutboundOrderView:
    actor = _require_actor(actor)
    store_path = _resolve_store_path(data_dir)
    db = _load_db(store_path)
    order = _visible_order(db, order_id, actor)
    return _order_to_view(order)


def get_batch_view(
    batch_id: str,
    actor: dict,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> BatchView:
    actor = _require_actor(actor)
    store_path = _resolve_store_path(data_dir)
    db = _load_db(store_path)
    batch = _find_batch(db, batch_id)
    if batch is None or not _can_view_batch(batch, actor):
        raise ServiceError(404, _CODE_NOT_FOUND, f"批次不存在: {batch_id}")
    return _batch_to_view(batch)


def list_ledger_entries(
    batch_id: str,
    actor: dict,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> list[StockLedgerEntry]:
    actor = _require_actor(actor)
    store_path = _resolve_store_path(data_dir)
    db = _load_db(store_path)
    batch = _find_batch(db, batch_id)
    if batch is None or not _can_view_batch(batch, actor):
        raise ServiceError(404, _CODE_NOT_FOUND, f"批次不存在: {batch_id}")
    entries: list[StockLedgerEntry] = []
    for raw in db["stockLedger"]:
        if isinstance(raw, dict) and raw.get("batchId") == batch_id:
            entries.append(_ledger_to_view(raw))
    return entries