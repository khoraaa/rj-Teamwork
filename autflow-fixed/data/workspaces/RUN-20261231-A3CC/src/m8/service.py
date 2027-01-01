from __future__ import annotations


import json
import os
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from typing import Any

from src.fefo.models import (
    ALLOCATABLE_STATUSES,
    Allocation,
    Batch,
    FefoError,
    ORDER_STATUS_ALLOCATED,
    ORDER_STATUS_CREATED,
    ORDER_STATUS_PARTIALLY_ALLOCATED,
    OutboundAllocationRecord,
    OutboundOrder,
    ROLE_ADMIN,
    ROLE_CLERK,
    ROLE_OWNER,
    ROLE_SUPERVISOR,
    compute_order_status,
    forbidden_error,
    invalid_state_error,
    not_found_error,
    unauthorized_error,
    validation_error,
)
from src.fefo.service import (
    allocate_outbound_order,
    create_outbound_order,
    get_outbound_order,
    is_batch_allocatable,
    list_outbound_orders,
    sort_batches_fefo,
)

_LOCK = threading.RLock()

_DEFAULT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "data",
)

_AUDIT_FILE = "audit_log.json"
_PAGE_DEFAULT = 1
_PAGE_SIZE_DEFAULT = 20
_PAGE_SIZE_MAX = 200

_ERROR_CODES = {
    "VALIDATION_ERROR": "VALIDATION_ERROR",
    "UNAUTHORIZED": "UNAUTHORIZED",
    "FORBIDDEN": "FORBIDDEN",
    "NOT_FOUND": "NOT_FOUND",
    "INVALID_STATE": "INVALID_STATE",
    "OVER_RECEIVE": "OVER_RECEIVE",
    "CANNOT_CANCEL": "CANNOT_CANCEL",
    "BATCH_LOCKED": "BATCH_LOCKED",
    "CONFLICT": "CONFLICT",
    "INTERNAL_ERROR": "INTERNAL_ERROR",
}

_AUDIT_ACTION_RECEIVE = "RECEIVE"
_AUDIT_ACTION_CANCEL_INBOUND = "CANCEL_INBOUND"
_AUDIT_ACTION_ALLOCATE = "ALLOCATE"
_AUDIT_ACTION_CANCEL_OUTBOUND = "CANCEL_OUTBOUND"
_AUDIT_ACTION_PICK = "PICK"
_AUDIT_ACTION_PACK = "PACK"
_AUDIT_ACTION_SHIP = "SHIP"
_AUDIT_ACTION_COUNT_CREATE = "COUNT_CREATE"
_AUDIT_ACTION_COUNT_SUBMIT = "COUNT_SUBMIT"
_AUDIT_ACTION_COUNT_APPROVE = "COUNT_APPROVE"
_AUDIT_ACTION_COUNT_REJECT = "COUNT_REJECT"
_AUDIT_ACTION_EXPIRE_MARK = "EXPIRE_MARK"

_OBJECT_TYPE_BATCH = "BATCH"
_OBJECT_TYPE_INBOUND_ORDER = "INBOUND_ORDER"
_OBJECT_TYPE_OUTBOUND_ORDER = "OUTBOUND_ORDER"
_OBJECT_TYPE_COUNT_TASK = "COUNT_TASK"
_OBJECT_TYPE_WAREHOUSE = "WAREHOUSE"


def _now_iso(now: str | None = None) -> str:
    if now:
        return now
    return datetime.now(timezone.utc).isoformat()


def _resolve_data_dir(data_dir: str | None = None) -> str:
    path = data_dir or _DEFAULT_DATA_DIR
    os.makedirs(path, exist_ok=True)
    return path


def _audit_path(data_dir: str) -> str:
    return os.path.join(data_dir, _AUDIT_FILE)


def _read_json(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def _write_json_atomic(path: str, payload: Any) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _load_audit_entries(data_dir: str) -> list[dict]:
    raw = _read_json(_audit_path(data_dir), [])
    if isinstance(raw, dict):
        raw = raw.get("entries", [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _save_audit_entries(data_dir: str, entries: list[dict]) -> None:
    _write_json_atomic(_audit_path(data_dir), entries)


def _append_audit_entry(
    data_dir: str,
    *,
    actor: dict | None,
    action: str,
    object_type: str,
    object_id: str | None,
    detail: dict | None = None,
    now: str | None = None,
) -> dict:
    entry = {
        "audit_id": f"aud_{int(time.time() * 1000)}_{os.getpid()}",
        "action": action,
        "object_type": object_type,
        "object_id": object_id,
        "actor_id": (actor or {}).get("user_id") or (actor or {}).get("id"),
        "actor_role": (actor or {}).get("role"),
        "detail": detail or {},
        "created_at": _now_iso(now),
    }
    with _LOCK:
        entries = _load_audit_entries(data_dir)
        entries.append(entry)
        _save_audit_entries(data_dir, entries)
    return entry


def _normalize_page(page: int | None, page_size: int | None) -> tuple[int, int]:
    try:
        p = int(page) if page is not None else _PAGE_DEFAULT
    except (TypeError, ValueError):
        p = _PAGE_DEFAULT
    try:
        ps = int(page_size) if page_size is not None else _PAGE_SIZE_DEFAULT
    except (TypeError, ValueError):
        ps = _PAGE_SIZE_DEFAULT
    if p < 1:
        p = _PAGE_DEFAULT
    if ps < 1:
        ps = _PAGE_SIZE_DEFAULT
    if ps > _PAGE_SIZE_MAX:
        ps = _PAGE_SIZE_MAX
    return p, ps


def _paginate(items: list[Any], page: int, page_size: int) -> dict:
    total = len(items)
    total_pages = (total + page_size - 1) // page_size if total else 0
    start = (page - 1) * page_size
    end = start + page_size
    page_items = items[start:end] if start < total else []
    return {
        "items": page_items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "total_pages": total_pages,
        "has_next": page < total_pages,
        "has_prev": page > 1 and total_pages > 0,
    }


def _error_response(error: Exception) -> dict:
    if isinstance(error, FefoError):
        try:
            return error.to_response()
        except Exception:
            pass
    code = _ERROR_CODES.get(type(error).__name__.upper(), "INTERNAL_ERROR")
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": str(error) or "内部错误",
        },
    }


def _require_actor(actor: dict | None) -> dict:
    if not isinstance(actor, dict) or not actor:
        raise unauthorized_error("未授权")
    if not actor.get("role"):
        raise unauthorized_error("未授权")
    return actor


def _require_role(actor: dict, allowed: set[str]) -> None:
    if actor.get("role") not in allowed:
        raise forbidden_error("无权限执行该操作")


def _safe_call(func, *args, **kwargs) -> dict:
    try:
        return func(*args, **kwargs)
    except FefoError as exc:
        return _error_response(exc)
    except Exception as exc:  # noqa: BLE001
        return _error_response(exc)


def _extract_items(result: Any) -> list[dict]:
    if isinstance(result, dict):
        for key in ("items", "orders", "data", "records"):
            value = result.get(key)
            if isinstance(value, list):
                return value
        if result.get("order") is not None:
            return [result["order"]]
    if isinstance(result, list):
        return result
    return []


def _extract_total(result: Any, fallback: int) -> int:
    if isinstance(result, dict):
        for key in ("total", "count"):
            value = result.get(key)
            if isinstance(value, int):
                return value
    return fallback


def _order_matches_filters(
    order: dict,
    *,
    status: str | None,
    warehouse_id: str | None,
    sku_id: str | None,
) -> bool:
    if status is not None and order.get("status") != status:
        return False
    if warehouse_id is not None and order.get("warehouse_id") != warehouse_id:
        return False
    if sku_id is not None and order.get("sku_id") != sku_id:
        return False
    return True


def _normalize_order(order: Any) -> dict:
    if isinstance(order, dict):
        return order
    if hasattr(order, "to_dict"):
        return order.to_dict()
    return {}


def _normalize_audit_entry(entry: Any) -> dict:
    if isinstance(entry, dict):
        return entry
    if hasattr(entry, "to_dict"):
        return entry.to_dict()
    return {}


def _audit_matches_filters(
    entry: dict,
    *,
    action: str | None,
    object_type: str | None,
    object_id: str | None,
    actor_id: str | None,
) -> bool:
    if action is not None and entry.get("action") != action:
        return False
    if object_type is not None and entry.get("object_type") != object_type:
        return False
    if object_id is not None and entry.get("object_id") != object_id:
        return False
    if actor_id is not None and entry.get("actor_id") != actor_id:
        return False
    return True


def _sort_audit_entries(entries: list[dict]) -> list[dict]:
    def _key(item: dict) -> tuple[str, str]:
        return (
            str(item.get("created_at") or ""),
            str(item.get("audit_id") or ""),
        )

    return sorted(entries, key=_key, reverse=True)


def _sort_orders(orders: list[dict]) -> list[dict]:
    def _key(item: dict) -> tuple[str, str]:
        return (
            str(item.get("created_at") or ""),
            str(item.get("order_id") or item.get("id") or ""),
        )

    return sorted(orders, key=_key, reverse=True)


def _build_dashboard_summary(
    orders: list[dict],
    audit_entries: list[dict],
) -> dict:
    status_counts: dict[str, int] = {}
    warehouse_counts: dict[str, int] = {}
    sku_counts: dict[str, int] = {}
    total_quantity = 0
    allocated_quantity = 0

    for order in orders:
        status = str(order.get("status") or "UNKNOWN")
        status_counts[status] = status_counts.get(status, 0) + 1

        warehouse_id = order.get("warehouse_id")
        if warehouse_id:
            warehouse_counts[str(warehouse_id)] = (
                warehouse_counts.get(str(warehouse_id), 0) + 1
            )

        sku_id = order.get("sku_id")
        if sku_id:
            sku_counts[str(sku_id)] = sku_counts.get(str(sku_id), 0) + 1

        try:
            total_quantity += int(order.get("quantity") or 0)
        except (TypeError, ValueError):
            pass

        try:
            allocated_quantity += int(order.get("allocated_quantity") or 0)
        except (TypeError, ValueError):
            pass

    action_counts: dict[str, int] = {}
    for entry in audit_entries:
        action = str(entry.get("action") or "UNKNOWN")
        action_counts[action] = action_counts.get(action, 0) + 1

    return {
        "order_total": len(orders),
        "order_status_counts": status_counts,
        "warehouse_counts": warehouse_counts,
        "sku_counts": sku_counts,
        "total_quantity": total_quantity,
        "allocated_quantity": allocated_quantity,
        "audit_total": len(audit_entries),
        "audit_action_counts": action_counts,
    }


def get_dashboard_summary(
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
    warehouse_id: str | None = None,
    sku_id: str | None = None,
    status: str | None = None,
) -> dict:
    actor = _require_actor(actor)
    _require_role(
        actor,
        {ROLE_OWNER, ROLE_SUPERVISOR, ROLE_CLERK, ROLE_ADMIN},
    )
    resolved_dir = _resolve_data_dir(data_dir)

    orders_result = list_outbound_orders(
        actor,
        data_dir=resolved_dir,
        now=now,
        page=1,
        page_size=_PAGE_SIZE_MAX,
        status=status,
        warehouse_id=warehouse_id,
        sku_id=sku_id,
    )
    orders = [
        _normalize_order(item)
        for item in _extract_items(orders_result)
        if _order_matches_filters(
            _normalize_order(item),
            status=status,
            warehouse_id=warehouse_id,
            sku_id=sku_id,
        )
    ]
    orders = _sort_orders(orders)

    audit_entries = _load_audit_entries(resolved_dir)
    summary = _build_dashboard_summary(orders, audit_entries)

    return {
        "ok": True,
        "data": {
            "summary": summary,
            "generated_at": _now_iso(now),
            "filters": {
                "warehouse_id": warehouse_id,
                "sku_id": sku_id,
                "status": status,
            },
        },
    }


def list_audit_logs(
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
    page: int = 1,
    page_size: int = 20,
    action: str | None = None,
    object_type: str | None = None,
    object_id: str | None = None,
    actor_id: str | None = None,
) -> dict:
    actor = _require_actor(actor)
    _require_role(actor, {ROLE_OWNER, ROLE_SUPERVISOR, ROLE_CLERK, ROLE_ADMIN})
    resolved_dir = _resolve_data_dir(data_dir)
    p, ps = _normalize_page(page, page_size)

    entries = [
        _normalize_audit_entry(item)
        for item in _load_audit_entries(resolved_dir)
    ]
    entries = [
        entry
        for entry in entries
        if _audit_matches_filters(
            entry,
            action=action,
            object_type=object_type,
            object_id=object_id,
            actor_id=actor_id,
        )
    ]
    entries = _sort_audit_entries(entries)
    paged = _paginate(entries, p, ps)

    # 公开契约是 AuditLogPage：分页字段位于返回值顶层，调用方直接读取 items/page/total。
    # 不再套一层 {"ok": True, "data": ...}，否则审计页拿不到列表。
    return {
        "ok": True,
        "items": paged["items"],
        "page": paged["page"],
        "page_size": paged["page_size"],
        "total": paged["total"],
        "total_pages": paged["total_pages"],
        "has_next": paged["has_next"],
        "has_prev": paged["has_prev"],
        "generated_at": _now_iso(now),
    }


def record_audit(
    actor: dict | None,
    *,
    action: str,
    object_type: str,
    object_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    resolved_dir = _resolve_data_dir(data_dir)
    entry = _append_audit_entry(
        resolved_dir,
        actor=actor,
        action=action,
        object_type=object_type,
        object_id=object_id,
        detail=detail,
        now=now,
    )
    return {
        "ok": True,
        "data": {"audit": entry},
    }


def record_receive_audit(
    actor: dict | None,
    *,
    order_id: str | None = None,
    batch_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_RECEIVE,
        object_type=_OBJECT_TYPE_INBOUND_ORDER,
        object_id=order_id,
        detail={"batch_id": batch_id, **(detail or {})},
        data_dir=data_dir,
        now=now,
    )


def record_cancel_inbound_audit(
    actor: dict | None,
    *,
    order_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_CANCEL_INBOUND,
        object_type=_OBJECT_TYPE_INBOUND_ORDER,
        object_id=order_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_allocate_audit(
    actor: dict | None,
    *,
    order_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_ALLOCATE,
        object_type=_OBJECT_TYPE_OUTBOUND_ORDER,
        object_id=order_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_cancel_outbound_audit(
    actor: dict | None,
    *,
    order_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_CANCEL_OUTBOUND,
        object_type=_OBJECT_TYPE_OUTBOUND_ORDER,
        object_id=order_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_pick_audit(
    actor: dict | None,
    *,
    order_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_PICK,
        object_type=_OBJECT_TYPE_OUTBOUND_ORDER,
        object_id=order_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_pack_audit(
    actor: dict | None,
    *,
    order_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_PACK,
        object_type=_OBJECT_TYPE_OUTBOUND_ORDER,
        object_id=order_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_ship_audit(
    actor: dict | None,
    *,
    order_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_SHIP,
        object_type=_OBJECT_TYPE_OUTBOUND_ORDER,
        object_id=order_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_count_create_audit(
    actor: dict | None,
    *,
    task_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_COUNT_CREATE,
        object_type=_OBJECT_TYPE_COUNT_TASK,
        object_id=task_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_count_submit_audit(
    actor: dict | None,
    *,
    task_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_COUNT_SUBMIT,
        object_type=_OBJECT_TYPE_COUNT_TASK,
        object_id=task_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_count_approve_audit(
    actor: dict | None,
    *,
    task_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_COUNT_APPROVE,
        object_type=_OBJECT_TYPE_COUNT_TASK,
        object_id=task_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_count_reject_audit(
    actor: dict | None,
    *,
    task_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_COUNT_REJECT,
        object_type=_OBJECT_TYPE_COUNT_TASK,
        object_id=task_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def record_expire_mark_audit(
    actor: dict | None,
    *,
    batch_id: str | None = None,
    detail: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    return record_audit(
        actor,
        action=_AUDIT_ACTION_EXPIRE_MARK,
        object_type=_OBJECT_TYPE_BATCH,
        object_id=batch_id,
        detail=detail,
        data_dir=data_dir,
        now=now,
    )


def _parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed_date = date.fromisoformat(text)
        except ValueError:
            return None
        parsed = datetime(
            parsed_date.year,
            parsed_date.month,
            parsed_date.day,
            tzinfo=timezone.utc,
        )
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _audit_in_time_range(
    entry: dict,
    *,
    from_time: str | None,
    to_time: str | None,
) -> bool:
    if not from_time and not to_time:
        return True
    occurred = _parse_iso_datetime(
        entry.get("created_at")
        or entry.get("occurred_at")
        or entry.get("occurredAt")
    )
    if occurred is None:
        return False
    if from_time:
        start = _parse_iso_datetime(from_time)
        if start is not None and occurred < start:
            return False
    if to_time:
        end = _parse_iso_datetime(to_time)
        if end is not None and occurred > end:
            return False
    return True


def query_audit_logs(
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
    page: int = 1,
    page_size: int = 20,
    action: str | None = None,
    object_type: str | None = None,
    object_id: str | None = None,
    operator_id: str | None = None,
    actor_id: str | None = None,
    from_time: str | None = None,
    to_time: str | None = None,
) -> dict:
    actor = _require_actor(actor)
    _require_role(actor, {ROLE_OWNER, ROLE_SUPERVISOR, ROLE_CLERK, ROLE_ADMIN})
    resolved_dir = _resolve_data_dir(data_dir)
    p, ps = _normalize_page(page, page_size)

    effective_operator = operator_id if operator_id is not None else actor_id

    entries = [
        _normalize_audit_entry(item)
        for item in _load_audit_entries(resolved_dir)
    ]
    filtered: list[dict] = []
    for entry in entries:
        if not _audit_matches_filters(
            entry,
            action=action,
            object_type=object_type,
            object_id=object_id,
            actor_id=effective_operator,
        ):
            continue
        if not _audit_in_time_range(entry, from_time=from_time, to_time=to_time):
            continue
        filtered.append(entry)

    filtered = _sort_audit_entries(filtered)
    paged = _paginate(filtered, p, ps)

    return {
        "ok": True,
        "data": {
            "items": paged["items"],
            "page": paged["page"],
            "page_size": paged["page_size"],
            "total": paged["total"],
            "total_pages": paged["total_pages"],
            "has_next": paged["has_next"],
            "has_prev": paged["has_prev"],
            "generated_at": _now_iso(now),
        },
    }


def list_inbound_orders(
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    warehouse_id: str | None = None,
) -> dict:
    actor = _require_actor(actor)
    _require_role(actor, {ROLE_OWNER, ROLE_SUPERVISOR, ROLE_CLERK, ROLE_ADMIN})
    resolved_dir = _resolve_data_dir(data_dir)
    p, ps = _normalize_page(page, page_size)

    raw = _read_json(os.path.join(resolved_dir, "inbound_orders.json"), [])
    if isinstance(raw, dict):
        raw = raw.get("orders", raw.get("items", []))
    if not isinstance(raw, list):
        raw = []

    orders: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if status is not None and item.get("status") != status:
            continue
        if warehouse_id is not None and item.get("warehouse_id") != warehouse_id:
            continue
        orders.append(item)

    orders = _sort_orders(orders)
    paged = _paginate(orders, p, ps)

    return {
        "ok": True,
        "data": {
            "items": paged["items"],
            "page": paged["page"],
            "page_size": paged["page_size"],
            "total": paged["total"],
            "total_pages": paged["total_pages"],
            "has_next": paged["has_next"],
            "has_prev": paged["has_prev"],
            "generated_at": _now_iso(now),
        },
    }


def list_outbound_orders_paged(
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
    _require_role(actor, {ROLE_OWNER, ROLE_SUPERVISOR, ROLE_CLERK, ROLE_ADMIN})
    resolved_dir = _resolve_data_dir(data_dir)
    p, ps = _normalize_page(page, page_size)

    result = list_outbound_orders(
        actor,
        data_dir=resolved_dir,
        now=now,
        page=1,
        page_size=_PAGE_SIZE_MAX,
        status=status,
        warehouse_id=warehouse_id,
        sku_id=sku_id,
    )
    orders = [
        _normalize_order(item)
        for item in _extract_items(result)
        if _order_matches_filters(
            _normalize_order(item),
            status=status,
            warehouse_id=warehouse_id,
            sku_id=sku_id,
        )
    ]
    orders = _sort_orders(orders)
    paged = _paginate(orders, p, ps)

    return {
        "ok": True,
        "data": {
            "items": paged["items"],
            "page": paged["page"],
            "page_size": paged["page_size"],
            "total": paged["total"],
            "total_pages": paged["total_pages"],
            "has_next": paged["has_next"],
            "has_prev": paged["has_prev"],
            "generated_at": _now_iso(now),
        },
    }


def _load_batches(data_dir: str) -> list[dict]:
    raw = _read_json(os.path.join(data_dir, "batches.json"), [])
    if isinstance(raw, dict):
        raw = raw.get("batches", raw.get("items", []))
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _load_warehouses(data_dir: str) -> list[dict]:
    raw = _read_json(os.path.join(data_dir, "warehouses.json"), [])
    if isinstance(raw, dict):
        raw = raw.get("warehouses", raw.get("items", []))
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _load_count_tasks(data_dir: str) -> list[dict]:
    raw = _read_json(os.path.join(data_dir, "count_tasks.json"), [])
    if isinstance(raw, dict):
        raw = raw.get("tasks", raw.get("items", []))
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _is_expired_batch(batch: dict, now: str | None) -> bool:
    status = str(batch.get("status") or "").upper()
    if status == "EXPIRED":
        return True
    expiry = batch.get("expiry_date") or batch.get("expiryDate")
    if not expiry:
        return False
    expiry_dt = _parse_iso_datetime(str(expiry))
    if expiry_dt is None:
        return False
    current = _parse_iso_datetime(now) or datetime.now(timezone.utc)
    return expiry_dt < current


def _batch_warehouse_id(batch: dict) -> str | None:
    value = batch.get("warehouse_id") or batch.get("warehouseId")
    return str(value) if value else None


def _batch_quantity(batch: dict) -> int:
    return _to_int(batch.get("quantity"))


def _batch_reserved(batch: dict) -> int:
    return _to_int(batch.get("reserved_quantity") or batch.get("reservedQuantity"))


def _batch_available(batch: dict) -> int:
    if batch.get("available_quantity") is not None:
        return _to_int(batch.get("available_quantity"))
    if batch.get("availableQuantity") is not None:
        return _to_int(batch.get("availableQuantity"))
    return max(_batch_quantity(batch) - _batch_reserved(batch), 0)


def _order_warehouse_id(order: dict) -> str | None:
    value = order.get("warehouse_id") or order.get("warehouseId")
    return str(value) if value else None


def _order_status(order: dict) -> str:
    return str(order.get("status") or "").upper()


def _is_pending_outbound(order: dict) -> bool:
    status = _order_status(order)
    return status in {
        ORDER_STATUS_CREATED,
        ORDER_STATUS_PARTIALLY_ALLOCATED,
        ORDER_STATUS_ALLOCATED,
    }


def _is_pending_count_task(task: dict) -> bool:
    status = str(task.get("status") or "").upper()
    return status in {"CREATED", "PENDING", "SUBMITTED", "IN_PROGRESS"}


def _load_outbound_orders_raw(data_dir: str) -> list[dict]:
    raw = _read_json(os.path.join(data_dir, "outbound_orders.json"), [])
    if isinstance(raw, dict):
        raw = raw.get("orders", raw.get("items", []))
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _resolve_scope_warehouse(actor: dict, warehouse_id: str | None) -> str | None:
    role = actor.get("role")
    if role == ROLE_ADMIN:
        return warehouse_id
    if role == ROLE_SUPERVISOR:
        own = actor.get("warehouse_id") or actor.get("warehouseId")
        if own:
            return str(own)
        return warehouse_id
    return warehouse_id


def get_dashboard_summary_v2(
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
    warehouse_id: str | None = None,
) -> dict:
    actor = _require_actor(actor)
    _require_role(actor, {ROLE_ADMIN, ROLE_SUPERVISOR})
    resolved_dir = _resolve_data_dir(data_dir)

    scope_warehouse = _resolve_scope_warehouse(actor, warehouse_id)

    warehouses = _load_warehouses(resolved_dir)
    batches = _load_batches(resolved_dir)
    outbound_orders = _load_outbound_orders_raw(resolved_dir)
    count_tasks = _load_count_tasks(resolved_dir)

    if scope_warehouse is not None:
        warehouses = [
            w
            for w in warehouses
            if str(w.get("warehouse_id") or w.get("id") or "") == scope_warehouse
        ]
        batches = [
            b for b in batches if _batch_warehouse_id(b) == scope_warehouse
        ]
        outbound_orders = [
            o for o in outbound_orders if _order_warehouse_id(o) == scope_warehouse
        ]
        count_tasks = [
            t
            for t in count_tasks
            if str(t.get("warehouse_id") or t.get("warehouseId") or "")
            == scope_warehouse
        ]

    warehouse_count = len(warehouses)
    if warehouse_count == 0 and scope_warehouse is None:
        seen: set[str] = set()
        for batch in batches:
            wid = _batch_warehouse_id(batch)
            if wid:
                seen.add(wid)
        for order in outbound_orders:
            wid = _order_warehouse_id(order)
            if wid:
                seen.add(wid)
        warehouse_count = len(seen)

    on_hand = 0
    reserved = 0
    available = 0
    expired_batch_count = 0

    for batch in batches:
        on_hand += _batch_quantity(batch)
        reserved += _batch_reserved(batch)
        available += _batch_available(batch)
        if _is_expired_batch(batch, now):
            expired_batch_count += 1

    pending_outbound = sum(
        1 for order in outbound_orders if _is_pending_outbound(order)
    )
    pending_count = sum(
        1 for task in count_tasks if _is_pending_count_task(task)
    )

    summary = {
        "warehouseCount": int(warehouse_count),
        "onHandQuantity": int(on_hand),
        "reservedQuantity": int(reserved),
        "availableQuantity": int(available),
        "expiredBatchCount": int(expired_batch_count),
        "pendingOutboundOrderCount": int(pending_outbound),
        "pendingCountTaskCount": int(pending_count),
    }

    return {
        "ok": True,
        "data": {
            "summary": summary,
            "generated_at": _now_iso(now),
            "filters": {"warehouse_id": scope_warehouse},
        },
    }


def get_dashboard_summary_legacy(
    actor: dict,
    *,
    data_dir: str | None = None,
    now: str | None = None,
    warehouse_id: str | None = None,
    sku_id: str | None = None,
    status: str | None = None,
) -> dict:
    actor = _require_actor(actor)
    _require_role(
        actor,
        {ROLE_OWNER, ROLE_SUPERVISOR, ROLE_CLERK, ROLE_ADMIN},
    )
    resolved_dir = _resolve_data_dir(data_dir)

    orders_result = list_outbound_orders(
        actor,
        data_dir=resolved_dir,
        now=now,
        page=1,
        page_size=_PAGE_SIZE_MAX,
        status=status,
        warehouse_id=warehouse_id,
        sku_id=sku_id,
    )
    orders = [
        _normalize_order(item)
        for item in _extract_items(orders_result)
        if _order_matches_filters(
            _normalize_order(item),
            status=status,
            warehouse_id=warehouse_id,
            sku_id=sku_id,
        )
    ]
    orders = _sort_orders(orders)

    audit_entries = _load_audit_entries(resolved_dir)
    summary = _build_dashboard_summary(orders, audit_entries)

    return {
        "ok": True,
        "data": {
            "summary": summary,
            "generated_at": _now_iso(now),
            "filters": {
                "warehouse_id": warehouse_id,
                "sku_id": sku_id,
                "status": status,
            },
        },
    }


def handle_request(
    method: str,
    path: str,
    *,
    headers: dict | None = None,
    query: dict | None = None,
    body: dict | None = None,
    actor: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    method = str(method or "GET").upper()
    raw_path = str(path or "")
    if "?" in raw_path:
        raw_path, _, raw_query = raw_path.partition("?")
        if query is None:
            query = {}
            for pair in raw_query.split("&"):
                if not pair:
                    continue
                key, _, value = pair.partition("=")
                query[key] = value
    query = query or {}
    body = body or {}

    def _ok(data: dict) -> tuple[int, dict]:
        return 200, {"ok": True, "data": data}

    def _err(exc: Exception) -> tuple[int, dict]:
        if isinstance(exc, FefoError):
            status = getattr(exc, "status", 400) or 400
            payload = exc.to_dict() if hasattr(exc, "to_dict") else {
                "code": getattr(exc, "code", "INTERNAL_ERROR"),
                "message": str(exc) or "内部错误",
            }
            return int(status), payload
        return 500, {
            "code": "INTERNAL_ERROR",
            "message": str(exc) or "内部错误",
        }

    try:
        if raw_path == "/api/dashboard/summary" and method == "GET":
            result = get_dashboard_summary_v2(
                actor,
                data_dir=data_dir,
                now=now,
                warehouse_id=query.get("warehouseId") or query.get("warehouse_id"),
            )
            return _ok(result["data"])

        if raw_path == "/api/audit-logs" and method == "GET":
            result = query_audit_logs(
                actor,
                data_dir=data_dir,
                now=now,
                page=query.get("page", 1),
                page_size=query.get("pageSize", query.get("page_size", 20)),
                action=query.get("action"),
                object_type=query.get("objectType") or query.get("object_type"),
                object_id=query.get("objectId") or query.get("object_id"),
                operator_id=query.get("operatorId") or query.get("operator_id"),
                from_time=query.get("from") or query.get("from_time"),
                to_time=query.get("to") or query.get("to_time"),
            )
            return _ok(result["data"])

        if raw_path == "/api/inbound-orders" and method == "GET":
            result = list_inbound_orders(
                actor,
                data_dir=data_dir,
                now=now,
                page=query.get("page", 1),
                page_size=query.get("pageSize", query.get("page_size", 20)),
                status=query.get("status"),
                warehouse_id=query.get("warehouseId") or query.get("warehouse_id"),
            )
            return _ok(result["data"])

        if raw_path == "/api/outbound-orders" and method == "GET":
            result = list_outbound_orders_paged(
                actor,
                data_dir=data_dir,
                now=now,
                page=query.get("page", 1),
                page_size=query.get("pageSize", query.get("page_size", 20)),
                status=query.get("status"),
                warehouse_id=query.get("warehouseId") or query.get("warehouse_id"),
                sku_id=query.get("skuId") or query.get("sku_id"),
            )
            return _ok(result["data"])

        raise not_found_error("接口不存在")
    except FefoError as exc:
        return _err(exc)
    except Exception as exc:  # noqa: BLE001
        return _err(exc)
