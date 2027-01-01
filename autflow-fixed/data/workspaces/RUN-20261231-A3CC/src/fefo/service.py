from __future__ import annotations


import json
import os
import tempfile
import threading
from datetime import date, datetime, timezone
from typing import Any

from src.fefo.models import (
    ALLOCATABLE_STATUSES,
    ORDER_STATUS_ALLOCATED,
    ORDER_STATUS_CREATED,
    ORDER_STATUS_PARTIALLY_ALLOCATED,
    ROLE_ADMIN,
    ROLE_CLERK,
    ROLE_OWNER,
    ROLE_SUPERVISOR,
    Allocation,
    Batch,
    FefoError,
    OutboundAllocationRecord,
    OutboundOrder,
    compute_order_status,
    forbidden_error,
    invalid_state_error,
    is_batch_allocatable,
    not_found_error,
    sort_batches_fefo,
    unauthorized_error,
    validation_error,
)

_DEFAULT_DATA_DIR = os.path.join(os.getcwd(), "data")

_LOCKS_GUARD = threading.Lock()
_DATA_LOCKS: dict[str, threading.RLock] = {}
_ORDER_LOCKS_GUARD = threading.Lock()
_ORDER_LOCKS: dict[str, threading.Lock] = {}


def _resolve_data_dir(data_dir: str | None) -> str:
    if data_dir:
        return os.path.abspath(data_dir)
    env_dir = os.environ.get("FEFO_DATA_DIR")
    if env_dir:
        return os.path.abspath(env_dir)
    return os.path.abspath(_DEFAULT_DATA_DIR)


def _get_data_lock(data_dir: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _DATA_LOCKS.get(data_dir)
        if lock is None:
            lock = threading.RLock()
            _DATA_LOCKS[data_dir] = lock
        return lock


def _get_order_lock(data_dir: str, order_id: str) -> threading.Lock:
    key = f"{data_dir}::{order_id}"
    with _ORDER_LOCKS_GUARD:
        lock = _ORDER_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ORDER_LOCKS[key] = lock
        return lock


def _resolve_now(now: str | None) -> str:
    if now:
        return str(now)[:10]
    env_now = os.environ.get("APP_NOW")
    if env_now:
        return str(env_now)[:10]
    return date.today().isoformat()


def _now_timestamp(now: str | None) -> str:
    if now:
        text = str(now)
        if len(text) > 10:
            return text
        return f"{text}T00:00:00Z"
    env_now = os.environ.get("APP_NOW")
    if env_now:
        text = str(env_now)
        if len(text) > 10:
            return text
        return f"{text}T00:00:00Z"
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _state_path(data_dir: str) -> str:
    return os.path.join(data_dir, "fefo_state.json")


def _empty_state() -> dict[str, Any]:
    return {
        "warehouses": [],
        "owners": [],
        "skus": [],
        "batches": [],
        "outboundOrders": [],
        "allocationRecords": [],
        "sequences": {},
    }


def _read_state(data_dir: str) -> dict[str, Any]:
    path = _state_path(data_dir)
    if not os.path.exists(path):
        return _empty_state()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return _empty_state()
    if not isinstance(data, dict):
        return _empty_state()
    state = _empty_state()
    for key in state:
        if key in data and isinstance(data[key], type(state[key])):
            state[key] = data[key]
    return state


def _write_state(data_dir: str, state: dict[str, Any]) -> None:
    os.makedirs(data_dir, exist_ok=True)
    path = _state_path(data_dir)
    fd, tmp_path = tempfile.mkstemp(prefix=".fefo_state_", suffix=".tmp", dir=data_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _next_id(state: dict[str, Any], prefix: str) -> str:
    sequences = state.setdefault("sequences", {})
    current = int(sequences.get(prefix, 0)) + 1
    sequences[prefix] = current
    return f"{prefix}-{current:06d}"


def _require_actor(actor: Any) -> dict[str, Any]:
    if not isinstance(actor, dict):
        raise unauthorized_error()
    actor_id = actor.get("id")
    role = actor.get("role")
    if not actor_id or not role:
        raise unauthorized_error()
    return actor


def _actor_owner_id(actor: dict[str, Any]) -> str:
    owner_id = actor.get("ownerId") or actor.get("id")
    return str(owner_id) if owner_id else ""


def _actor_warehouse_id(actor: dict[str, Any]) -> str:
    warehouse_id = actor.get("warehouseId")
    return str(warehouse_id) if warehouse_id else ""


def _find_warehouse(state: dict[str, Any], warehouse_id: str) -> dict[str, Any] | None:
    for item in state.get("warehouses", []):
        if isinstance(item, dict) and str(item.get("id")) == warehouse_id:
            return item
    return None


def _find_owner(state: dict[str, Any], owner_id: str) -> dict[str, Any] | None:
    for item in state.get("owners", []):
        if isinstance(item, dict) and str(item.get("id")) == owner_id:
            return item
    return None


def _find_sku(state: dict[str, Any], sku_id: str) -> dict[str, Any] | None:
    for item in state.get("skus", []):
        if isinstance(item, dict) and str(item.get("id")) == sku_id:
            return item
    return None


def _batch_from_dict(raw: dict[str, Any]) -> Batch:
    return Batch(
        id=str(raw.get("id", "")),
        warehouse_id=str(raw.get("warehouseId", "")),
        sku_id=str(raw.get("skuId", "")),
        quantity=int(raw.get("quantity", 0) or 0),
        reserved=int(raw.get("reserved", 0) or 0),
        expiry_date=str(raw.get("expiryDate", "") or ""),
        status=str(raw.get("status", "available") or "available"),
        frozen=bool(raw.get("frozen", False)),
    )


def _order_from_dict(raw: dict[str, Any]) -> OutboundOrder:
    allocations: list[Allocation] = []
    for item in raw.get("allocations", []) or []:
        if isinstance(item, dict):
            allocations.append(
                Allocation(
                    batch_id=str(item.get("batchId", "")),
                    quantity=int(item.get("quantity", 0) or 0),
                    released=bool(item.get("released", False)),
                )
            )
    return OutboundOrder(
        id=str(raw.get("id", "")),
        owner_id=str(raw.get("ownerId", "")),
        warehouse_id=str(raw.get("warehouseId", "")),
        sku_id=str(raw.get("skuId", "")),
        quantity=int(raw.get("quantity", 0) or 0),
        status=str(raw.get("status", ORDER_STATUS_CREATED) or ORDER_STATUS_CREATED),
        allocated_quantity=int(raw.get("allocatedQuantity", 0) or 0),
        allocations=allocations,
        created_at=str(raw.get("createdAt", "") or ""),
    )


def _record_from_dict(raw: dict[str, Any]) -> OutboundAllocationRecord:
    return OutboundAllocationRecord(
        order_id=str(raw.get("orderId", "")),
        batch_id=str(raw.get("batchId", "")),
        quantity=int(raw.get("quantity", 0) or 0),
        released=bool(raw.get("released", False)),
    )


def _find_order_raw(state: dict[str, Any], order_id: str) -> dict[str, Any] | None:
    for item in state.get("outboundOrders", []):
        if isinstance(item, dict) and str(item.get("id")) == order_id:
            return item
    return None


def _find_batch_raw(state: dict[str, Any], batch_id: str) -> dict[str, Any] | None:
    for item in state.get("batches", []):
        if isinstance(item, dict) and str(item.get("id")) == batch_id:
            return item
    return None


def _order_visible_to_actor(order: OutboundOrder, actor: dict[str, Any]) -> bool:
    role = actor.get("role")
    if role == ROLE_ADMIN:
        return True
    if role == ROLE_OWNER:
        return order.owner_id == _actor_owner_id(actor)
    if role in (ROLE_SUPERVISOR, ROLE_CLERK):
        return order.warehouse_id == _actor_warehouse_id(actor)
    return False


def _build_order_response(
    state: dict[str, Any], order_raw: dict[str, Any]
) -> dict[str, Any]:
    order = _order_from_dict(order_raw)
    order_id = order.id

    records: list[OutboundAllocationRecord] = []
    for item in state.get("allocationRecords", []):
        if not isinstance(item, dict):
            continue
        if str(item.get("orderId")) != order_id:
            continue
        records.append(_record_from_dict(item))

    batch_expiry: dict[str, str] = {}
    for item in state.get("batches", []):
        if isinstance(item, dict):
            batch_expiry[str(item.get("id", ""))] = str(item.get("expiryDate", "") or "")

    records.sort(
        key=lambda r: (batch_expiry.get(r.batch_id, ""), r.batch_id, 1 if r.released else 0)
    )

    allocations = [
        Allocation(batch_id=r.batch_id, quantity=r.quantity, released=r.released)
        for r in records
    ]
    order.allocations = allocations
    order.allocated_quantity = sum(r.quantity for r in records if not r.released)
    return order.to_dict()


def create_outbound_order(
    actor: dict,
    warehouse_id: str,
    sku_id: str,
    quantity: int,
    *,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    actor = _require_actor(actor)
    if actor.get("role") != ROLE_OWNER:
        raise forbidden_error("仅货主可创建出库单")

    if not isinstance(warehouse_id, str) or not warehouse_id.strip():
        raise validation_error("warehouseId 必填")
    if not isinstance(sku_id, str) or not sku_id.strip():
        raise validation_error("skuId 必填")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
        raise validation_error("quantity 必须为正整数")

    resolved_dir = _resolve_data_dir(data_dir)
    created_at = _now_timestamp(now)
    owner_id = _actor_owner_id(actor)

    lock = _get_data_lock(resolved_dir)
    with lock:
        state = _read_state(resolved_dir)

        if _find_warehouse(state, warehouse_id) is None:
            raise validation_error("仓库不存在")
        if _find_sku(state, sku_id) is None:
            raise validation_error("SKU 不存在")
        if _find_owner(state, owner_id) is None:
            raise validation_error("货主不存在")

        order_id = _next_id(state, "OO")
        order_raw = {
            "id": order_id,
            "ownerId": owner_id,
            "warehouseId": warehouse_id,
            "skuId": sku_id,
            "quantity": int(quantity),
            "status": ORDER_STATUS_CREATED,
            "allocatedQuantity": 0,
            "allocations": [],
            "createdAt": created_at,
        }
        state.setdefault("outboundOrders", []).append(order_raw)
        _write_state(resolved_dir, state)

        return _build_order_response(state, order_raw)


def list_outbound_orders(
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    warehouse_id: str | None = None,
    sku_id: str | None = None,
) -> dict:
    actor = _require_actor(actor)

    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise validation_error("page 必须为正整数")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
        raise validation_error("pageSize 必须为正整数")

    resolved_dir = _resolve_data_dir(data_dir)
    lock = _get_data_lock(resolved_dir)
    with lock:
        state = _read_state(resolved_dir)

        orders: list[OutboundOrder] = []
        for item in state.get("outboundOrders", []):
            if not isinstance(item, dict):
                continue
            order = _order_from_dict(item)
            if not _order_visible_to_actor(order, actor):
                continue
            if status and order.status != status:
                continue
            if warehouse_id and order.warehouse_id != warehouse_id:
                continue
            if sku_id and order.sku_id != sku_id:
                continue
            orders.append(order)

        orders.sort(key=lambda o: (o.created_at, o.id))

        total = len(orders)
        start = (page - 1) * page_size
        end = start + page_size
        page_orders = orders[start:end]

        items: list[dict[str, Any]] = []
        for order in page_orders:
            raw = _find_order_raw(state, order.id)
            if raw is not None:
                items.append(_build_order_response(state, raw))

        return {
            "items": items,
            "page": int(page),
            "pageSize": int(page_size),
            "total": int(total),
        }


def get_outbound_order(
    order_id: str,
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    actor = _require_actor(actor)

    if not isinstance(order_id, str) or not order_id.strip():
        raise not_found_error("出库单不存在")

    resolved_dir = _resolve_data_dir(data_dir)
    lock = _get_data_lock(resolved_dir)
    with lock:
        state = _read_state(resolved_dir)
        order_raw = _find_order_raw(state, order_id)
        if order_raw is None:
            raise not_found_error("出库单不存在")

        order = _order_from_dict(order_raw)
        if not _order_visible_to_actor(order, actor):
            raise not_found_error("出库单不存在")

        return _build_order_response(state, order_raw)


def allocate_outbound_order(
    order_id: str,
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    actor = _require_actor(actor)

    if not isinstance(order_id, str) or not order_id.strip():
        raise not_found_error("出库单不存在")

    resolved_dir = _resolve_data_dir(data_dir)
    business_date = _resolve_now(now)

    order_lock = _get_order_lock(resolved_dir, order_id)
    if not order_lock.acquire(blocking=False):
        raise invalid_state_error("出库单正在分配中")

    try:
        data_lock = _get_data_lock(resolved_dir)
        with data_lock:
            state = _read_state(resolved_dir)
            order_raw = _find_order_raw(state, order_id)
            if order_raw is None:
                raise not_found_error("出库单不存在")

            order = _order_from_dict(order_raw)

            if actor.get("role") != ROLE_OWNER:
                raise forbidden_error("仅货主可分配出库单")
            if order.owner_id != _actor_owner_id(actor):
                raise not_found_error("出库单不存在")

            if order.status not in ALLOCATABLE_STATUSES:
                raise invalid_state_error("当前状态不允许分配")

            records: list[dict[str, Any]] = state.setdefault("allocationRecords", [])
            active_records: list[dict[str, Any]] = []
            for item in records:
                if not isinstance(item, dict):
                    continue
                if str(item.get("orderId")) != order_id:
                    continue
                if bool(item.get("released", False)):
                    continue
                active_records.append(item)

            allocated_quantity = sum(int(r.get("quantity", 0) or 0) for r in active_records)
            remaining = int(order.quantity) - allocated_quantity

            if remaining > 0:
                candidate_batches: list[Batch] = []
                for item in state.get("batches", []):
                    if not isinstance(item, dict):
                        continue
                    batch = _batch_from_dict(item)
                    if batch.warehouse_id != order.warehouse_id:
                        continue
                    if batch.sku_id != order.sku_id:
                        continue
                    if not is_batch_allocatable(batch, business_date):
                        continue
                    candidate_batches.append(batch)

                for batch in sort_batches_fefo(candidate_batches):
                    if remaining <= 0:
                        break
                    available = batch.available_quantity
                    if available <= 0:
                        continue
                    take = min(available, remaining)
                    if take <= 0:
                        continue

                    batch_raw = _find_batch_raw(state, batch.id)
                    if batch_raw is None:
                        continue
                    batch_raw["reserved"] = int(batch_raw.get("reserved", 0) or 0) + take

                    existing: dict[str, Any] | None = None
                    for rec in active_records:
                        if str(rec.get("batchId")) == batch.id:
                            existing = rec
                            break
                    if existing is not None:
                        existing["quantity"] = int(existing.get("quantity", 0) or 0) + take
                    else:
                        new_record = {
                            "orderId": order_id,
                            "batchId": batch.id,
                            "quantity": int(take),
                            "released": False,
                        }
                        records.append(new_record)
                        active_records.append(new_record)

                    allocated_quantity += take
                    remaining -= take

            new_status = compute_order_status(allocated_quantity, int(order.quantity))
            order_raw["status"] = new_status
            order_raw["allocatedQuantity"] = int(allocated_quantity)

            _write_state(resolved_dir, state)

            return _build_order_response(state, order_raw)
    finally:
        order_lock.release()