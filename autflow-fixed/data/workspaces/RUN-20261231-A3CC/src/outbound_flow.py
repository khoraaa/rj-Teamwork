"""Outbound-order adapter that keeps the M2 stock and ledger files canonical.

The generated M4/FEFO modules each maintain their own demo store.  The
application exposes one API over M1 identities, M2 batches and the ledger, so
this adapter performs the small end-to-end outbound lifecycle on those files.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import uuid
from datetime import date, datetime
from typing import Any, Optional

_LOCK = threading.RLock()


class FlowError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _fail(status: int, code: str, message: str):
    raise FlowError(status, code, message)


def _path(data_dir: str, name: str) -> str:
    return os.path.join(data_dir, name)


def _read(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return copy.deepcopy(default)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return copy.deepcopy(default)


def _write(path: str, value: Any) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _today(now: Optional[str]) -> str:
    raw = str(now or os.environ.get("APP_NOW") or datetime.now().isoformat())
    return raw[:10]


def _actor(actor: Optional[dict]) -> dict:
    if not isinstance(actor, dict) or not actor.get("id") or not actor.get("role"):
        _fail(401, "UNAUTHORIZED", "未登录或缺少身份信息")
    return actor


def _role(actor: dict) -> str:
    return str(actor.get("role") or "")


def _owner_of(actor: dict) -> str:
    return str(actor.get("ownerId") or actor.get("id") or "")


def _is_keeper(actor: dict) -> bool:
    return _role(actor) == "keeper"


def _load_orders(data_dir: str) -> list[dict]:
    value = _read(_path(data_dir, "outbound_orders.json"), [])
    return value if isinstance(value, list) else []


def _save_orders(data_dir: str, items: list[dict]) -> None:
    _write(_path(data_dir, "outbound_orders.json"), items)


def _load_batches(data_dir: str) -> list[dict]:
    value = _read(_path(data_dir, "batches.json"), [])
    return value if isinstance(value, list) else []


def _save_batches(data_dir: str, items: list[dict]) -> None:
    _write(_path(data_dir, "batches.json"), items)


def _load_ledger(data_dir: str) -> list[dict]:
    value = _read(_path(data_dir, "stock_ledger.json"), [])
    return value if isinstance(value, list) else []


def _save_ledger(data_dir: str, items: list[dict]) -> None:
    _write(_path(data_dir, "stock_ledger.json"), items)


def _audit(data_dir: str, actor: dict, action: str, object_id: str, now: str) -> None:
    path = _path(data_dir, "audit_logs.json")
    value = _read(path, [])
    if not isinstance(value, list):
        value = []
    value.append(
        {
            "id": uuid.uuid4().hex,
            "actorId": str(actor.get("id") or ""),
            "action": action,
            "objectType": "outbound_order",
            "objectId": str(object_id),
            "occurredAt": now,
            "detail": {},
        }
    )
    _write(path, value)


def _visible(order: dict, actor: dict) -> bool:
    role = _role(actor)
    if role == "admin":
        return True
    if role == "owner":
        return str(order.get("ownerId")) == _owner_of(actor)
    if role in ("keeper", "supervisor"):
        return str(order.get("warehouseId")) == str(actor.get("warehouseId") or "")
    return False


def _public_order(order: dict) -> dict:
    return copy.deepcopy(order)


def _now_iso(now: str) -> str:
    return str(now)


def _expired(batch: dict, today: str) -> bool:
    raw = str(batch.get("expiryDate") or "")
    if not raw:
        return False
    try:
        return date.fromisoformat(raw[:10]) < date.fromisoformat(today[:10])
    except ValueError:
        return False


def _ordered_query(items: list[dict], query: dict[str, str], now: str) -> list[dict]:
    # Filters used by the integration ACs (page/pageSize/status/warehouseId/skuId).
    result = list(items)
    if query.get("status"):
        result = [x for x in result if str(x.get("status")) == query["status"]]
    if query.get("warehouseId"):
        result = [x for x in result if str(x.get("warehouseId")) == query["warehouseId"]]
    if query.get("skuId"):
        result = [x for x in result if str(x.get("skuId")) == query["skuId"]]
    return result


def _paged(items: list[dict], query: dict[str, str]) -> dict:
    try:
        page = max(1, int(query.get("page", "1")))
    except ValueError:
        page = 1
    try:
        page_size = max(1, int(query.get("pageSize", query.get("page_size", "20"))))
    except ValueError:
        page_size = 20
    start = (page - 1) * page_size
    return {
        "items": items[start : start + page_size],
        "page": page,
        "pageSize": page_size,
        "total": len(items),
    }


def _create(actor: dict, body: dict, data_dir: str, now: str) -> tuple[int, dict]:
    actor = _actor(actor)
    if _role(actor) != "owner":
        _fail(403, "FORBIDDEN", "仅货主可创建出库单")
    if not isinstance(body, dict):
        _fail(400, "VALIDATION_ERROR", "请求体必须是对象")
    warehouse_id = str(body.get("warehouseId") or "")
    sku_id = str(body.get("skuId") or "")
    quantity = body.get("quantity")
    if not warehouse_id or not sku_id:
        _fail(400, "VALIDATION_ERROR", "warehouseId、skuId 必填")
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        _fail(400, "VALIDATION_ERROR", "quantity 必须是正整数")
    orders = _load_orders(data_dir)
    order = {
        "id": uuid.uuid4().hex,
        "ownerId": _owner_of(actor),
        "warehouseId": warehouse_id,
        "skuId": sku_id,
        "quantity": quantity,
        "allocatedQuantity": 0,
        "status": "created",
        "allocations": [],
        "createdAt": _now_iso(now),
        "updatedAt": _now_iso(now),
    }
    orders.append(order)
    _save_orders(data_dir, orders)
    _audit(data_dir, actor, "outbound_order.create", order["id"], _now_iso(now))
    return 201, _public_order(order)


def _allocate(actor: dict, order: dict, data_dir: str, now: str) -> dict:
    if _role(actor) != "owner":
        _fail(403, "FORBIDDEN", "仅货主可分配库存")
    if str(order.get("status")) != "created":
        _fail(409, "INVALID_STATE", "当前状态不允许分配")
    need = int(order.get("quantity") or 0)
    today = _today(now)
    batches = _load_batches(data_dir)
    candidates = []
    for b in batches:
        if str(b.get("ownerId")) != str(order.get("ownerId")):
            continue
        if str(b.get("warehouseId")) != str(order.get("warehouseId")):
            continue
        if str(b.get("skuId")) != str(order.get("skuId")):
            continue
        if _expired(b, today) or bool(b.get("frozen")):
            continue
        available = int(b.get("quantity") or 0) - int(b.get("reserved") or 0)
        if available <= 0:
            continue
        candidates.append((str(b.get("expiryDate") or "9999-12-31"), available, b))
    candidates.sort(key=lambda row: row[0])
    allocations: list[dict] = []
    remaining = need
    for _, available, b in candidates:
        if remaining <= 0:
            break
        take = min(available, remaining)
        if take <= 0:
            continue
        b["reserved"] = int(b.get("reserved") or 0) + take
        b["availableQuantity"] = int(b.get("quantity") or 0) - int(b.get("reserved") or 0)
        b["updatedAt"] = _now_iso(now)
        allocations.append(
            {
                "batchId": str(b.get("id")),
                "quantity": take,
                "expiryDate": b.get("expiryDate"),
                "warehouseId": b.get("warehouseId"),
            }
        )
        remaining -= take
    if remaining > 0:
        _fail(409, "INSUFFICIENT_STOCK", "可用库存不足")
    order["allocations"] = allocations
    order["allocatedQuantity"] = need - remaining
    order["status"] = "allocated"
    order["updatedAt"] = _now_iso(now)
    _save_batches(data_dir, batches)
    _save_orders(data_dir, _replace_order(data_dir, order))
    _audit(data_dir, actor, "outbound_order.allocate", order["id"], _now_iso(now))
    return _public_order(order)


def _replace_order(data_dir: str, order: dict) -> list[dict]:
    orders = _load_orders(data_dir)
    for index, item in enumerate(orders):
        if str(item.get("id")) == str(order.get("id")):
            orders[index] = order
            break
    return orders


def _transition(actor: dict, order: dict, action: str, data_dir: str, now: str) -> dict:
    if not _is_keeper(actor):
        _fail(403, "FORBIDDEN", "仅仓管员可执行出库流转")
    expected = {"pick": "allocated", "pack": "picked", "ship": "packed"}
    target = {"pick": "picked", "pack": "packed", "ship": "shipped"}[action]
    if str(order.get("status")) != expected[action]:
        _fail(409, "INVALID_STATE", "当前状态不允许该操作")
    if action == "ship":
        batches = _load_batches(data_dir)
        ledger = _load_ledger(data_dir)
        allocations = order.get("allocations") or []
        for allocation in allocations:
            bid = str(allocation.get("batchId"))
            b = next((x for x in batches if str(x.get("id")) == bid), None)
            if b is None:
                _fail(409, "INVALID_STATE", "分配批次不存在")
            take = int(allocation.get("quantity") or 0)
            b["quantity"] = int(b.get("quantity") or 0) - take
            b["reserved"] = max(0, int(b.get("reserved") or 0) - take)
            b["availableQuantity"] = int(b.get("quantity") or 0) - int(b.get("reserved") or 0)
            b["updatedAt"] = _now_iso(now)
            ledger.append(
                {
                    "id": uuid.uuid4().hex,
                    "batchId": bid,
                    "warehouseId": str(b.get("warehouseId") or ""),
                    "skuId": str(b.get("skuId") or ""),
                    "ownerId": str(b.get("ownerId") or ""),
                    "delta": -take,
                    "type": "outbound",
                    "referenceType": "outbound_order",
                    "referenceId": str(order.get("id")),
                    "occurredAt": _now_iso(now),
                    "quantityAfter": int(b.get("quantity") or 0),
                }
            )
        _save_batches(data_dir, batches)
        _save_ledger(data_dir, ledger)
    order["status"] = target
    order["updatedAt"] = _now_iso(now)
    _save_orders(data_dir, _replace_order(data_dir, order))
    _audit(data_dir, actor, f"outbound_order.{action}", order["id"], _now_iso(now))
    return _public_order(order)


def _cancel(actor: dict, order: dict, data_dir: str, now: str) -> dict:
    if _role(actor) not in ("owner", "keeper"):
        _fail(403, "FORBIDDEN", "无权取消出库单")
    if str(order.get("status")) not in ("created", "allocated"):
        _fail(409, "INVALID_STATE", "当前状态不允许取消")
    if str(order.get("status")) == "allocated":
        batches = _load_batches(data_dir)
        for allocation in order.get("allocations") or []:
            bid = str(allocation.get("batchId"))
            b = next((x for x in batches if str(x.get("id")) == bid), None)
            if b is not None:
                b["reserved"] = max(0, int(b.get("reserved") or 0) - int(allocation.get("quantity") or 0))
                b["availableQuantity"] = int(b.get("quantity") or 0) - int(b.get("reserved") or 0)
        _save_batches(data_dir, batches)
    order["status"] = "cancelled"
    order["updatedAt"] = _now_iso(now)
    _save_orders(data_dir, _replace_order(data_dir, order))
    _audit(data_dir, actor, "outbound_order.cancel", order["id"], _now_iso(now))
    return _public_order(order)


def handle(
    method: str,
    path: str,
    query: dict[str, str],
    body: Optional[dict],
    actor: Optional[dict],
    data_dir: str,
    now: str,
) -> tuple[int, dict]:
    verb = str(method or "").upper()
    try:
        actor = _actor(actor)
        segs = [s for s in path.split("/") if s]
        if len(segs) < 2 or segs[0] != "api" or segs[1] != "outbound-orders":
            _fail(404, "NOT_FOUND", "接口不存在")
        with _LOCK:
            if len(segs) == 2:
                if verb == "POST":
                    return _create(actor, body or {}, data_dir, now)
                if verb == "GET":
                    items = [x for x in _load_orders(data_dir) if _visible(x, actor)]
                    return 200, _paged(_ordered_query(items, query, now), query)
                _fail(404, "NOT_FOUND", "接口不存在")
            order_id = segs[2]
            orders = _load_orders(data_dir)
            order = next((x for x in orders if str(x.get("id")) == order_id), None)
            if order is None or not _visible(order, actor):
                _fail(404, "NOT_FOUND", "出库单不存在")
            if len(segs) == 3 and verb == "GET":
                return 200, _public_order(order)
            if len(segs) == 4 and verb == "POST" and segs[3] in ("allocate", "pick", "pack", "ship", "cancel"):
                action = segs[3]
                if action == "allocate":
                    return 200, _allocate(actor, order, data_dir, now)
                if action == "cancel":
                    return 200, _cancel(actor, order, data_dir, now)
                return 200, _transition(actor, order, action, data_dir, now)
            _fail(404, "NOT_FOUND", "接口不存在")
    except FlowError as exc:
        return exc.status, {"code": exc.code, "message": exc.message}


def list_audit_logs(data_dir: str, query: dict[str, str], actor: Optional[dict]) -> tuple[int, dict]:
    actor = _actor(actor)
    if _role(actor) not in ("admin", "supervisor"):
        _fail(403, "FORBIDDEN", "仅管理员或主管可查看审计日志")
    logs = _read(_path(data_dir, "audit_logs.json"), [])
    if not isinstance(logs, list):
        logs = []
    store = _read(_path(data_dir, "store.json"), {})
    if isinstance(store, dict) and isinstance(store.get("auditLogs"), list):
        logs = list(logs) + list(store["auditLogs"])
    # Newest first is what the UI expects; timestamps are ISO-like strings.
    logs = sorted(logs, key=lambda x: str(x.get("occurredAt") or x.get("createdAt") or ""), reverse=True)
    return 200, _paged(logs, query)
