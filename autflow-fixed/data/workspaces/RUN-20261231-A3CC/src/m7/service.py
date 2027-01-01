from __future__ import annotations



import json
import os
import tempfile
import threading
from datetime import date, datetime, timezone
from typing import Any

from src.m7.models import (
    CODE_INTERNAL_ERROR,
    CODE_INVALID_STATE,
    CODE_NOT_FOUND,
    CODE_UNAUTHORIZED,
    CODE_VALIDATION_ERROR,
    REF_TYPES,
    ROLE_ADMIN,
    ROLE_KEEPER,
    ROLE_OWNER,
    ROLE_SUPERVISOR,
    ROLES,
    STATUS_BY_CODE,
    Batch,
    StockLedgerEntry,
    StockLedgerError,
    internal_error,
    invalid_state_error,
    not_found_error,
    unauthorized_error,
    validation_error,
)

_LOCK = threading.RLock()

_DATE_FORMAT = "%Y-%m-%d"


def _data_dir(data_dir: str | None = None) -> str:
    if data_dir:
        return data_dir
    return os.environ.get("M7_DATA_DIR") or os.path.join(os.getcwd(), "data")


def _store_path(data_dir: str | None = None) -> str:
    return os.path.join(_data_dir(data_dir), "store.json")


def _load_store(data_dir: str | None = None) -> dict:
    path = _store_path(data_dir)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        raise internal_error("读取数据失败") from exc
    if not isinstance(data, dict):
        raise internal_error("读取数据失败")
    return data


def _save_store(store: dict, data_dir: str | None = None) -> None:
    path = _store_path(data_dir)
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=directory or ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(store, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _parse_date(value: str) -> date:
    if not isinstance(value, str) or len(value) != 10:
        raise validation_error("日期格式必须为 YYYY-MM-DD")
    try:
        return datetime.strptime(value, _DATE_FORMAT).date()
    except ValueError as exc:
        raise validation_error("日期格式必须为 YYYY-MM-DD") from exc


def resolve_business_date(now: str | None = None) -> str:
    if now is not None:
        return _parse_date(now).isoformat()
    env_now = os.environ.get("APP_NOW")
    if env_now:
        return _parse_date(env_now).isoformat()
    return date.today().isoformat()


def _is_positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _normalize_actor(actor: dict | None) -> dict:
    if not isinstance(actor, dict):
        raise unauthorized_error("未授权")
    user_id = actor.get("userId", actor.get("id"))
    role = actor.get("role")
    if not _is_positive_int(user_id) or role not in ROLES:
        raise unauthorized_error("未授权")
    normalized = dict(actor)
    normalized["userId"] = user_id
    normalized["role"] = role
    return normalized


def resolve_actor(
    headers: dict | None = None,
    *,
    data_dir: str | None = None,
) -> dict:
    if not isinstance(headers, dict):
        raise unauthorized_error("未授权")
    auth = None
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == "authorization":
            auth = value
            break
    if not isinstance(auth, str) or not auth.strip():
        raise unauthorized_error("未授权")
    parts = auth.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        raise unauthorized_error("未授权")
    token = parts[1]

    store = _load_store(data_dir)
    sessions = store.get("sessions")
    if not isinstance(sessions, list):
        raise unauthorized_error("未授权")
    for session in sessions:
        if not isinstance(session, dict):
            continue
        if session.get("token") != token:
            continue
        user_id = session.get("userId")
        role = session.get("role")
        if not _is_positive_int(user_id) or role not in ROLES:
            raise unauthorized_error("未授权")
        actor = {
            "userId": user_id,
            "role": role,
            "warehouseId": session.get("warehouseId"),
            "ownerId": session.get("ownerId"),
        }
        return actor
    raise unauthorized_error("未授权")


def _actor_scope(actor: dict) -> tuple[str, int | None, int | None]:
    role = actor["role"]
    if role == ROLE_ADMIN:
        return role, None, None
    if role in (ROLE_SUPERVISOR, ROLE_KEEPER):
        warehouse_id = actor.get("warehouseId")
        if not _is_int(warehouse_id):
            raise unauthorized_error("未授权")
        return role, warehouse_id, None
    if role == ROLE_OWNER:
        owner_id = actor.get("ownerId")
        if not _is_int(owner_id):
            raise unauthorized_error("未授权")
        return role, None, owner_id
    raise unauthorized_error("未授权")


def _visible(
    record: dict,
    role: str,
    scope_warehouse: int | None,
    scope_owner: int | None,
) -> bool:
    if role == ROLE_ADMIN:
        return True
    if role in (ROLE_SUPERVISOR, ROLE_KEEPER):
        return record.get("warehouseId") == scope_warehouse
    if role == ROLE_OWNER:
        return record.get("ownerId") == scope_owner
    return False


def _parse_int_param(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def _parse_bool_param(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False
    return None


def _parse_page(value: Any, default: int) -> int:
    parsed = _parse_int_param(value)
    if parsed is None or parsed < 1:
        return default
    return parsed


def _parse_page_size(value: Any, default: int) -> int:
    parsed = _parse_int_param(value)
    if parsed is None or parsed < 1:
        return default
    if parsed > 500:
        return 500
    return parsed


def _batch_expired(batch: dict, business_date: str) -> bool:
    expiry = batch.get("expiryDate")
    if not isinstance(expiry, str) or not expiry:
        return False
    try:
        expiry_date = _parse_date(expiry)
    except StockLedgerError:
        return False
    return _parse_date(business_date) > expiry_date


def _batch_to_response(batch: dict, business_date: str) -> dict:
    quantity = int(batch.get("quantity", 0))
    reserved = int(batch.get("reserved", 0))
    model = Batch.from_dict(batch, expired=_batch_expired(batch, business_date))
    model.quantity = quantity
    model.reserved = reserved
    model.availableQuantity = quantity - reserved
    model.expired = _batch_expired(batch, business_date)
    return model.to_dict()


def _ledger_to_response(entry: dict) -> dict:
    model = StockLedgerEntry(
        id=int(entry.get("id", 0)),
        batchId=int(entry.get("batchId", 0)),
        delta=int(entry.get("delta", 0)),
        beforeQuantity=int(entry.get("beforeQuantity", 0)),
        afterQuantity=int(entry.get("afterQuantity", 0)),
        operatorId=int(entry.get("operatorId", 0)),
        occurredAt=str(entry.get("occurredAt", "")),
        refType=str(entry.get("refType", "")),
        refId=str(entry.get("refId", "")),
        warehouseId=entry.get("warehouseId"),
        ownerId=entry.get("ownerId"),
        skuId=entry.get("skuId"),
    )
    return model.to_dict()


def _batches_list(store: dict) -> list[dict]:
    batches = store.get("batches")
    if not isinstance(batches, list):
        return []
    return [b for b in batches if isinstance(b, dict)]


def _ledger_list(store: dict) -> list[dict]:
    ledger = store.get("stockLedger")
    if not isinstance(ledger, list):
        return []
    return [e for e in ledger if isinstance(e, dict)]


def list_stock_ledger(
    actor: dict | None,
    batch_id: int | None = None,
    warehouse_id: int | None = None,
    owner_id: int | None = None,
    ref_type: str | None = None,
    ref_id: str | None = None,
    page: int = 1,
    page_size: int = 20,
    *,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    normalized = _normalize_actor(actor)
    role, scope_warehouse, scope_owner = _actor_scope(normalized)

    page_num = _parse_page(page, 1)
    page_size_num = _parse_page_size(page_size, 20)

    batch_filter = _parse_int_param(batch_id)
    warehouse_filter = _parse_int_param(warehouse_id)
    owner_filter = _parse_int_param(owner_id)
    ref_type_filter = ref_type if isinstance(ref_type, str) and ref_type else None
    ref_id_filter = ref_id if isinstance(ref_id, str) and ref_id else None

    store = _load_store(data_dir)
    entries = _ledger_list(store)

    filtered: list[dict] = []
    for entry in entries:
        if not _visible(entry, role, scope_warehouse, scope_owner):
            continue
        if batch_filter is not None and entry.get("batchId") != batch_filter:
            continue
        if warehouse_filter is not None and entry.get("warehouseId") != warehouse_filter:
            continue
        if owner_filter is not None and entry.get("ownerId") != owner_filter:
            continue
        if ref_type_filter is not None and entry.get("refType") != ref_type_filter:
            continue
        if ref_id_filter is not None and entry.get("refId") != ref_id_filter:
            continue
        filtered.append(entry)

    filtered.sort(key=lambda e: (int(e.get("id", 0)),))
    total = len(filtered)
    start = (page_num - 1) * page_size_num
    end = start + page_size_num
    items = [_ledger_to_response(e) for e in filtered[start:end]]

    return {
        "items": items,
        "page": page_num,
        "pageSize": page_size_num,
        "total": total,
    }


def list_batches(
    actor: dict | None,
    warehouse_id: int | None = None,
    owner_id: int | None = None,
    sku_id: int | None = None,
    inbound_order_id: int | None = None,
    frozen: bool | None = None,
    expired: bool | None = None,
    page: int = 1,
    page_size: int = 20,
    *,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    normalized = _normalize_actor(actor)
    role, scope_warehouse, scope_owner = _actor_scope(normalized)
    business_date = resolve_business_date(now)

    page_num = _parse_page(page, 1)
    page_size_num = _parse_page_size(page_size, 20)

    warehouse_filter = _parse_int_param(warehouse_id)
    owner_filter = _parse_int_param(owner_id)
    sku_filter = _parse_int_param(sku_id)
    inbound_filter = _parse_int_param(inbound_order_id)
    frozen_filter = _parse_bool_param(frozen)
    expired_filter = _parse_bool_param(expired)

    store = _load_store(data_dir)
    batches = _batches_list(store)

    filtered: list[dict] = []
    for batch in batches:
        if not _visible(batch, role, scope_warehouse, scope_owner):
            continue
        if warehouse_filter is not None and batch.get("warehouseId") != warehouse_filter:
            continue
        if owner_filter is not None and batch.get("ownerId") != owner_filter:
            continue
        if sku_filter is not None and batch.get("skuId") != sku_filter:
            continue
        if inbound_filter is not None and batch.get("inboundOrderId") != inbound_filter:
            continue
        is_frozen = bool(batch.get("frozen", False))
        if frozen_filter is not None and is_frozen != frozen_filter:
            continue
        is_expired = _batch_expired(batch, business_date)
        if expired_filter is not None and is_expired != expired_filter:
            continue
        filtered.append(batch)

    filtered.sort(key=lambda b: (int(b.get("id", 0)),))
    total = len(filtered)
    start = (page_num - 1) * page_size_num
    end = start + page_size_num
    items = [_batch_to_response(b, business_date) for b in filtered[start:end]]

    return {
        "items": items,
        "page": page_num,
        "pageSize": page_size_num,
        "total": total,
    }


def get_batch(
    actor: dict | None,
    batch_id: int,
    *,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    normalized = _normalize_actor(actor)
    role, scope_warehouse, scope_owner = _actor_scope(normalized)
    business_date = resolve_business_date(now)

    if not _is_int(batch_id):
        raise not_found_error("批次不存在")

    store = _load_store(data_dir)
    for batch in _batches_list(store):
        if batch.get("id") != batch_id:
            continue
        if not _visible(batch, role, scope_warehouse, scope_owner):
            raise not_found_error("批次不存在")
        return _batch_to_response(batch, business_date)
    raise not_found_error("批次不存在")


def _next_id(items: list[dict]) -> int:
    max_id = 0
    for item in items:
        value = item.get("id")
        if _is_int(value) and value > max_id:
            max_id = value
    return max_id + 1


def _ledger_sum(entries: list[dict], batch_id: int) -> int:
    total = 0
    for entry in entries:
        if entry.get("batchId") != batch_id:
            continue
        delta = entry.get("delta")
        if _is_int(delta):
            total += delta
    return total


def record_ledger_entry(
    batch_id: int,
    delta: int,
    operator_id: int,
    ref_type: str,
    ref_id: str,
    *,
    now: str | None = None,
    data_dir: str | None = None,
) -> dict:
    if not _is_int(batch_id) or batch_id <= 0:
        raise validation_error("batch_id 必须为正整数")
    if not _is_int(delta):
        raise validation_error("delta 必须为整数")
    if not _is_positive_int(operator_id):
        raise validation_error("operator_id 必须为正整数")
    if not isinstance(ref_type, str) or ref_type not in REF_TYPES:
        raise validation_error("refType 不合法")
    if not isinstance(ref_id, str) or not ref_id.strip():
        raise validation_error("refId 不能为空")

    business_date = resolve_business_date(now)

    with _LOCK:
        store = _load_store(data_dir)
        batches = _batches_list(store)
        ledger = _ledger_list(store)

        target_index = None
        for index, batch in enumerate(batches):
            if batch.get("id") == batch_id:
                target_index = index
                break
        if target_index is None:
            raise not_found_error("批次不存在")

        batch = batches[target_index]
        current_quantity = int(batch.get("quantity", 0))
        reserved = int(batch.get("reserved", 0))

        if delta == 0:
            return {
                "recorded": False,
                "batchId": batch_id,
                "delta": 0,
                "quantity": current_quantity,
            }

        ledger_total = _ledger_sum(ledger, batch_id)
        if ledger_total != current_quantity:
            raise invalid_state_error("批次数量与流水不一致")

        before_quantity = current_quantity
        after_quantity = before_quantity + delta

        if after_quantity < 0:
            raise invalid_state_error("调整后数量不能为负")
        if after_quantity < reserved:
            raise invalid_state_error("调整后数量不能小于已预留数量")

        entry_id = _next_id(ledger)
        entry = {
            "id": entry_id,
            "batchId": batch_id,
            "delta": delta,
            "beforeQuantity": before_quantity,
            "afterQuantity": after_quantity,
            "operatorId": operator_id,
            "occurredAt": business_date,
            "refType": ref_type,
            "refId": ref_id,
            "warehouseId": batch.get("warehouseId"),
            "ownerId": batch.get("ownerId"),
            "skuId": batch.get("skuId"),
        }

        batch["quantity"] = after_quantity
        batch["reserved"] = reserved
        batch["availableQuantity"] = after_quantity - reserved
        batch["updatedAt"] = business_date

        ledger.append(entry)
        store["batches"] = batches
        store["stockLedger"] = ledger
        _save_store(store, data_dir)

        return _ledger_to_response(entry)


def verify_invariants(*, data_dir: str | None = None) -> dict:
    store = _load_store(data_dir)
    batches = _batches_list(store)
    ledger = _ledger_list(store)

    violations: list[dict] = []
    for batch in batches:
        batch_id = batch.get("id")
        quantity = int(batch.get("quantity", 0))
        reserved = int(batch.get("reserved", 0))
        available = quantity - reserved

        if quantity < reserved:
            violations.append(
                {
                    "batchId": batch_id,
                    "type": "quantity_lt_reserved",
                    "quantity": quantity,
                    "reserved": reserved,
                }
            )
        if reserved < 0:
            violations.append(
                {
                    "batchId": batch_id,
                    "type": "reserved_negative",
                    "reserved": reserved,
                }
            )
        if available < 0:
            violations.append(
                {
                    "batchId": batch_id,
                    "type": "available_negative",
                    "availableQuantity": available,
                }
            )
        if quantity < 0:
            violations.append(
                {
                    "batchId": batch_id,
                    "type": "quantity_negative",
                    "quantity": quantity,
                }
            )

        ledger_total = _ledger_sum(ledger, batch_id)
        if ledger_total != quantity:
            violations.append(
                {
                    "batchId": batch_id,
                    "type": "ledger_sum_mismatch",
                    "quantity": quantity,
                    "ledgerSum": ledger_total,
                }
            )

    return {"ok": len(violations) == 0, "violations": violations}