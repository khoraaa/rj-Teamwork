"""M2 入库计划与多次收货上架服务。

实现入库计划创建、查询、列表、多次收货、取消，以及批次与库存流水查询。
所有持久化数据写入 data_dir 下的 JSON 文件，写操作在单进程 RLock 内完成，
并使用临时文件 + os.replace 原子写入。
"""
from __future__ import annotations


import json
import os
import tempfile
import threading
import uuid
from datetime import date, datetime, timezone
from typing import Any, Optional

from src.m2.models import (
    INBOUND_STATUS_CANCELLED,
    INBOUND_STATUS_PARTIALLY_RECEIVED,
    INBOUND_STATUS_PLANNED,
    INBOUND_STATUS_RECEIVED,
    INBOUND_STATUSES,
    LEDGER_REFERENCE_TYPE_INBOUND_ORDER,
    LEDGER_TYPE_INBOUND,
    ROLE_ADMIN,
    ROLE_OWNER,
    ROLE_WAREHOUSE_CLERK,
    AuditLogEntry,
    Batch,
    DomainError,
    InboundOrder,
    StockLedgerEntry,
    cannot_cancel_error,
    forbidden_error,
    invalid_state_error,
    not_found_error,
    over_receive_error,
    unauthorized_error,
    validation_error,
)


# ---------------------------------------------------------------------------
# 常量与锁
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()

_INBOUND_ORDERS_FILE = "inbound_orders.json"
_BATCHES_FILE = "batches.json"
_STOCK_LEDGER_FILE = "stock_ledger.json"
_AUDIT_LOGS_FILE = "audit_logs.json"

_DEFAULT_DATA_DIR = os.path.join(os.getcwd(), "data")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _resolve_data_dir(data_dir: Optional[str]) -> str:
    if data_dir:
        return data_dir
    env_dir = os.environ.get("M2_DATA_DIR")
    if env_dir:
        return env_dir
    return _DEFAULT_DATA_DIR


def _resolve_now(now: Optional[str]) -> str:
    """返回当前业务时间字符串（ISO 格式）。

    优先级：显式 now > 环境变量 APP_NOW > 服务器当前时间。
    """
    if now:
        return str(now)
    env_now = os.environ.get("APP_NOW")
    if env_now:
        return str(env_now)
    return datetime.now(timezone.utc).isoformat()


def _business_date(now_str: str) -> str:
    """从业务时间字符串中提取日期部分 YYYY-MM-DD。"""
    text = str(now_str).strip()
    if not text:
        return date.today().isoformat()
    candidate = text.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(candidate)
        return dt.date().isoformat()
    except ValueError:
        pass
    try:
        return date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return date.today().isoformat()


def _parse_date(value: Any, field_name: str) -> date:
    """解析 YYYY-MM-DD 日期，失败抛出 VALIDATION_ERROR。"""
    if not isinstance(value, str) or not value.strip():
        raise validation_error(f"{field_name} 必填且格式为 YYYY-MM-DD")
    text = value.strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise validation_error(f"{field_name} 日期格式非法: {value}")


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _read_json(path: str) -> list[dict[str, Any]]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        items = data.get("items")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
    return []


def _write_json(path: str, data: list[dict[str, Any]]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _file_path(data_dir: str, filename: str) -> str:
    return os.path.join(data_dir, filename)


# ---------------------------------------------------------------------------
# 鉴权辅助
# ---------------------------------------------------------------------------

def _require_actor(actor: Optional[dict]) -> dict:
    if not isinstance(actor, dict) or not actor.get("userId"):
        raise unauthorized_error("未登录或缺少身份信息")
    return actor


def _actor_role(actor: dict) -> str:
    return str(actor.get("role", ""))


def _actor_owner_id(actor: dict) -> str:
    return str(actor.get("ownerId", "") or "")


def _actor_warehouse_id(actor: dict) -> str:
    return str(actor.get("warehouseId", "") or "")


def _actor_id(actor: dict) -> str:
    return str(actor.get("userId", "") or "")


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------

def _append_audit(
    data_dir: str,
    actor: dict,
    action: str,
    object_type: str,
    object_id: str,
    occurred_at: str,
    detail: dict[str, Any],
) -> None:
    path = _file_path(data_dir, _AUDIT_LOGS_FILE)
    logs = _read_json(path)
    entry = AuditLogEntry(
        id=uuid.uuid4().hex,
        actorId=_actor_id(actor),
        action=action,
        objectType=object_type,
        objectId=object_id,
        occurredAt=occurred_at,
        detail=detail,
    )
    logs.append(entry.to_dict())
    _write_json(path, logs)


# ---------------------------------------------------------------------------
# 数据访问辅助
# ---------------------------------------------------------------------------

def _load_orders(data_dir: str) -> list[InboundOrder]:
    raw = _read_json(_file_path(data_dir, _INBOUND_ORDERS_FILE))
    return [InboundOrder.from_dict(item) for item in raw]


def _save_orders(data_dir: str, orders: list[InboundOrder]) -> None:
    _write_json(
        _file_path(data_dir, _INBOUND_ORDERS_FILE),
        [order.to_dict() for order in orders],
    )


def _load_batches(data_dir: str) -> list[Batch]:
    raw = _read_json(_file_path(data_dir, _BATCHES_FILE))
    return [Batch.from_dict(item) for item in raw]


def _save_batches(data_dir: str, batches: list[Batch]) -> None:
    _write_json(
        _file_path(data_dir, _BATCHES_FILE),
        [batch.to_dict() for batch in batches],
    )


def _load_ledger(data_dir: str) -> list[StockLedgerEntry]:
    raw = _read_json(_file_path(data_dir, _STOCK_LEDGER_FILE))
    return [StockLedgerEntry.from_dict(item) for item in raw]


def _save_ledger(data_dir: str, entries: list[StockLedgerEntry]) -> None:
    _write_json(
        _file_path(data_dir, _STOCK_LEDGER_FILE),
        [entry.to_dict() for entry in entries],
    )


def _find_order(orders: list[InboundOrder], order_id: str) -> Optional[InboundOrder]:
    for order in orders:
        if order.id == order_id:
            return order
    return None


# ---------------------------------------------------------------------------
# 可见性 / 权限
# ---------------------------------------------------------------------------

def _can_view_order(actor: dict, order: InboundOrder) -> bool:
    role = _actor_role(actor)
    if role == ROLE_ADMIN:
        return True
    if role == ROLE_OWNER:
        return order.ownerId == _actor_owner_id(actor)
    if role == ROLE_WAREHOUSE_CLERK:
        return order.warehouseId == _actor_warehouse_id(actor)
    if role == "supervisor":
        return order.warehouseId == _actor_warehouse_id(actor)
    return False


def _can_view_batch(actor: dict, batch: Batch) -> bool:
    role = _actor_role(actor)
    if role == ROLE_ADMIN:
        return True
    if role == ROLE_OWNER:
        return batch.ownerId == _actor_owner_id(actor)
    if role == ROLE_WAREHOUSE_CLERK:
        return batch.warehouseId == _actor_warehouse_id(actor)
    if role == "supervisor":
        return batch.warehouseId == _actor_warehouse_id(actor)
    return False


def _can_view_ledger(actor: dict, entry: StockLedgerEntry) -> bool:
    role = _actor_role(actor)
    if role == ROLE_ADMIN:
        return True
    if role == ROLE_OWNER:
        return entry.ownerId == _actor_owner_id(actor)
    if role == ROLE_WAREHOUSE_CLERK:
        return entry.warehouseId == _actor_warehouse_id(actor)
    if role == "supervisor":
        return entry.warehouseId == _actor_warehouse_id(actor)
    return False


# ---------------------------------------------------------------------------
# 批次过期计算
# ---------------------------------------------------------------------------

def _is_expired(expiry_date: str, business_date: str) -> bool:
    """expiryDate 当天仍为 false，业务日期晚于 expiryDate 才为 true。"""
    if not expiry_date:
        return False
    try:
        exp = date.fromisoformat(expiry_date[:10])
        cur = date.fromisoformat(business_date[:10])
    except ValueError:
        return False
    return cur > exp


def _batch_to_dict(batch: Batch, business_date: str) -> dict[str, Any]:
    data = batch.to_dict()
    data["expired"] = _is_expired(batch.expiryDate, business_date)
    return data


# ---------------------------------------------------------------------------
# 分页辅助
# ---------------------------------------------------------------------------

def _normalize_pagination(page: Any, page_size: Any) -> tuple[int, int]:
    try:
        p = int(page)
    except (TypeError, ValueError):
        p = 1
    try:
        ps = int(page_size)
    except (TypeError, ValueError):
        ps = 20
    if p < 1:
        p = 1
    if ps < 1:
        ps = 20
    return p, ps


def _paginate(items: list[Any], page: int, page_size: int) -> list[Any]:
    start = (page - 1) * page_size
    end = start + page_size
    return items[start:end]


# ---------------------------------------------------------------------------
# 公开服务函数
# ---------------------------------------------------------------------------

def create_inbound_order(
    actor: dict,
    warehouse_id: str,
    sku_id: str,
    planned_quantity: int,
    expected_arrival_date: str,
    *,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """创建入库计划。仅允许 role=owner。"""
    actor = _require_actor(actor)
    if _actor_role(actor) != ROLE_OWNER:
        raise forbidden_error("仅货主可创建入库计划")

    owner_id = _actor_owner_id(actor)
    if not owner_id:
        raise validation_error("货主身份缺少 ownerId")

    if not isinstance(warehouse_id, str) or not warehouse_id.strip():
        raise validation_error("warehouseId 必填")
    if not isinstance(sku_id, str) or not sku_id.strip():
        raise validation_error("skuId 必填")
    if not _is_positive_int(planned_quantity):
        raise validation_error("plannedQuantity 必须为正整数")
    _parse_date(expected_arrival_date, "expectedArrivalDate")

    resolved_dir = _resolve_data_dir(data_dir)
    now_str = _resolve_now(now)
    business_date = _business_date(now_str)

    with _LOCK:
        orders = _load_orders(resolved_dir)
        order = InboundOrder(
            id=uuid.uuid4().hex,
            warehouseId=warehouse_id.strip(),
            skuId=sku_id.strip(),
            ownerId=owner_id,
            plannedQuantity=int(planned_quantity),
            receivedQuantity=0,
            expectedArrivalDate=expected_arrival_date.strip(),
            status=INBOUND_STATUS_PLANNED,
            createdAt=now_str,
            updatedAt=now_str,
        )
        orders.append(order)
        _save_orders(resolved_dir, orders)
        _append_audit(
            resolved_dir,
            actor,
            "inbound_order.create",
            "inbound_order",
            order.id,
            now_str,
            {
                "warehouseId": order.warehouseId,
                "skuId": order.skuId,
                "plannedQuantity": order.plannedQuantity,
                "expectedArrivalDate": order.expectedArrivalDate,
                "businessDate": business_date,
            },
        )
        return order.to_dict()


def list_inbound_orders(
    actor: dict,
    *,
    page: int = 1,
    page_size: int = 20,
    warehouse_id: Optional[str] = None,
    sku_id: Optional[str] = None,
    status: Optional[str] = None,
    owner_id: Optional[str] = None,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """分页列出当前角色可见的入库计划。"""
    actor = _require_actor(actor)
    resolved_dir = _resolve_data_dir(data_dir)
    p, ps = _normalize_pagination(page, page_size)

    with _LOCK:
        orders = _load_orders(resolved_dir)

    visible = [order for order in orders if _can_view_order(actor, order)]
    if warehouse_id:
        visible = [o for o in visible if o.warehouseId == warehouse_id]
    if sku_id:
        visible = [o for o in visible if o.skuId == sku_id]
    if status:
        visible = [o for o in visible if o.status == status]
    if owner_id:
        visible = [o for o in visible if o.ownerId == owner_id]

    total = len(visible)
    page_items = _paginate(visible, p, ps)
    return {
        "items": [order.to_dict() for order in page_items],
        "page": p,
        "pageSize": ps,
        "total": total,
    }


def get_inbound_order(
    actor: dict,
    inbound_order_id: str,
    *,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """读取单个入库计划。"""
    actor = _require_actor(actor)
    resolved_dir = _resolve_data_dir(data_dir)

    with _LOCK:
        orders = _load_orders(resolved_dir)
        order = _find_order(orders, inbound_order_id)

    if order is None:
        raise not_found_error("入库计划不存在")
    if not _can_view_order(actor, order):
        raise not_found_error("入库计划不存在")
    return order.to_dict()


def receive_inbound_order(
    actor: dict,
    inbound_order_id: str,
    received_quantity: int,
    production_date: str,
    expiry_date: str,
    location: str,
    *,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """仓管员对入库计划执行一次收货，生成独立批次与正库存流水。"""
    actor = _require_actor(actor)
    if _actor_role(actor) != ROLE_WAREHOUSE_CLERK:
        raise forbidden_error("仅仓管员可执行收货")

    if not _is_positive_int(received_quantity):
        raise validation_error("receivedQuantity 必须为正整数")
    if not isinstance(location, str) or not location.strip():
        raise validation_error("location 必填")

    prod_date = _parse_date(production_date, "productionDate")
    exp_date = _parse_date(expiry_date, "expiryDate")

    resolved_dir = _resolve_data_dir(data_dir)
    now_str = _resolve_now(now)
    business_date = _business_date(now_str)
    business_day = date.fromisoformat(business_date)

    if prod_date > business_day:
        raise validation_error("productionDate 不得晚于当前业务日期")
    if exp_date < prod_date:
        raise validation_error("expiryDate 不得早于 productionDate")

    with _LOCK:
        orders = _load_orders(resolved_dir)
        order = _find_order(orders, inbound_order_id)
        if order is None:
            raise not_found_error("入库计划不存在")

        if order.warehouseId != _actor_warehouse_id(actor):
            raise forbidden_error("仅本仓仓管员可执行收货")

        if order.status not in (
            INBOUND_STATUS_PLANNED,
            INBOUND_STATUS_PARTIALLY_RECEIVED,
        ):
            raise invalid_state_error("当前入库计划状态不允许收货")

        new_received = order.receivedQuantity + int(received_quantity)
        if new_received > order.plannedQuantity:
            raise over_receive_error("累计实收数量超过计划数量")

        batches = _load_batches(resolved_dir)
        ledger = _load_ledger(resolved_dir)

        existing_batch_nos = {b.batchNo for b in batches}
        batch_no = _generate_batch_no(existing_batch_nos, business_date)

        batch = Batch(
            id=uuid.uuid4().hex,
            batchNo=batch_no,
            inboundOrderId=order.id,
            warehouseId=order.warehouseId,
            skuId=order.skuId,
            ownerId=order.ownerId,
            quantity=int(received_quantity),
            reserved=0,
            availableQuantity=int(received_quantity),
            productionDate=prod_date.isoformat(),
            expiryDate=exp_date.isoformat(),
            location=location.strip(),
            expired=_is_expired(exp_date.isoformat(), business_date),
            createdAt=now_str,
        )
        batches.append(batch)

        ledger_entry = StockLedgerEntry(
            id=uuid.uuid4().hex,
            batchId=batch.id,
            warehouseId=order.warehouseId,
            skuId=order.skuId,
            ownerId=order.ownerId,
            delta=int(received_quantity),
            type=LEDGER_TYPE_INBOUND,
            referenceType=LEDGER_REFERENCE_TYPE_INBOUND_ORDER,
            referenceId=order.id,
            occurredAt=now_str,
            quantityAfter=int(received_quantity),
        )
        ledger.append(ledger_entry)

        order.receivedQuantity = new_received
        if new_received == order.plannedQuantity:
            order.status = INBOUND_STATUS_RECEIVED
        else:
            order.status = INBOUND_STATUS_PARTIALLY_RECEIVED
        order.updatedAt = now_str

        _save_orders(resolved_dir, orders)
        _save_batches(resolved_dir, batches)
        _save_ledger(resolved_dir, ledger)
        _append_audit(
            resolved_dir,
            actor,
            "inbound_order.receive",
            "inbound_order",
            order.id,
            now_str,
            {
                "batchId": batch.id,
                "batchNo": batch.batchNo,
                "receivedQuantity": int(received_quantity),
                "receivedTotal": order.receivedQuantity,
                "status": order.status,
                "location": batch.location,
            },
        )

        return {
            "order": order.to_dict(),
            "batch": _batch_to_dict(batch, business_date),
            "ledgerEntry": ledger_entry.to_dict(),
            "status": order.status,
        }


def _generate_batch_no(existing: set[str], business_date: str) -> str:
    """生成唯一批次号。"""
    compact_date = business_date.replace("-", "")
    for _ in range(1000):
        candidate = f"B{compact_date}{uuid.uuid4().hex[:8].upper()}"
        if candidate not in existing:
            return candidate
    return f"B{compact_date}{uuid.uuid4().hex.upper()}"


def cancel_inbound_order(
    actor: dict,
    inbound_order_id: str,
    *,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """取消入库计划。仅计划所属货主可取消，且仅 planned 可取消。"""
    actor = _require_actor(actor)
    resolved_dir = _resolve_data_dir(data_dir)
    now_str = _resolve_now(now)

    with _LOCK:
        orders = _load_orders(resolved_dir)
        order = _find_order(orders, inbound_order_id)
        if order is None:
            raise not_found_error("入库计划不存在")

        role = _actor_role(actor)
        if role != ROLE_OWNER:
            raise forbidden_error("仅货主可取消入库计划")
        if order.ownerId != _actor_owner_id(actor):
            raise not_found_error("入库计划不存在")

        if order.status != INBOUND_STATUS_PLANNED:
            raise cannot_cancel_error("仅 planned 状态的入库计划可取消")

        order.status = INBOUND_STATUS_CANCELLED
        order.updatedAt = now_str
        _save_orders(resolved_dir, orders)
        _append_audit(
            resolved_dir,
            actor,
            "inbound_order.cancel",
            "inbound_order",
            order.id,
            now_str,
            {"status": order.status},
        )
        return order.to_dict()


def list_batches(
    actor: dict,
    *,
    inbound_order_id: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """分页列出当前角色可见的批次。"""
    actor = _require_actor(actor)
    resolved_dir = _resolve_data_dir(data_dir)
    now_str = _resolve_now(now)
    business_date = _business_date(now_str)
    p, ps = _normalize_pagination(page, page_size)

    with _LOCK:
        batches = _load_batches(resolved_dir)

    visible = [b for b in batches if _can_view_batch(actor, b)]
    if inbound_order_id:
        visible = [b for b in visible if b.inboundOrderId == inbound_order_id]

    total = len(visible)
    page_items = _paginate(visible, p, ps)
    return {
        "items": [_batch_to_dict(b, business_date) for b in page_items],
        "page": p,
        "pageSize": ps,
        "total": total,
    }


def get_batch(
    actor: dict,
    batch_id: str,
    *,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """读取单个批次（角色可见范围与列表一致）。"""
    actor = _require_actor(actor)
    resolved_dir = _resolve_data_dir(data_dir)
    now_str = _resolve_now(now)
    business_date = _business_date(now_str)
    with _LOCK:
        batches = _load_batches(resolved_dir)
    batch = next((b for b in batches if b.id == str(batch_id)), None)
    if batch is None or not _can_view_batch(actor, batch):
        raise not_found_error("批次不存在")
    return _batch_to_dict(batch, business_date)


def list_stock_ledger(
    actor: dict,
    *,
    batch_id: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict:
    """分页列出当前角色可见的库存流水。"""
    actor = _require_actor(actor)
    resolved_dir = _resolve_data_dir(data_dir)
    p, ps = _normalize_pagination(page, page_size)

    with _LOCK:
        entries = _load_ledger(resolved_dir)

    visible = [e for e in entries if _can_view_ledger(actor, e)]
    if batch_id:
        visible = [e for e in visible if e.batchId == batch_id]

    total = len(visible)
    page_items = _paginate(visible, p, ps)
    return {
        "items": [entry.to_dict() for entry in page_items],
        "page": p,
        "pageSize": ps,
        "total": total,
    }
