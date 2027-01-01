"""统一业务时间与过期检查功能实现。

本模块在既有 FEFO 出库服务基础上，统一业务时间来源（支持注入 now 参数），
并在批次可分配性判断中执行过期检查。同时提供 M5 设计契约要求的公开入口：
resolve_business_date / is_expired / is_batch_expired / is_batch_allocatable /
filter_allocatable_batches / lazy_check_batch_expiry / lazy_expire_batches_for_query /
prepare_allocation_batches / pre_ship_expire_check / expire_check。
"""
from __future__ import annotations



import json
import os
import tempfile
import threading
import time
from datetime import date, datetime, timezone
from typing import Any

from src.fefo.models import (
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
from src.m5.models import (
    ExpireCheckResponse,
    LazyExpireResult,
    PreShipExpireResult,
    ServiceError,
)

_LOCK = threading.RLock()

_ACTION_EXPIRE_MARK = "EXPIRE_MARK"
_OBJECT_TYPE_BATCH = "BATCH"
_STATUS_EXPIRED = "expired"
_ROLE_SUPERVISOR = "supervisor"
_ROLE_ADMIN = "admin"
_ROLE_WAREHOUSE_KEEPER = "warehouse_keeper"
_ROLE_OWNER = "owner"


# ---------------------------------------------------------------------------
# 业务时间工具
# ---------------------------------------------------------------------------

def _utc_now() -> datetime:
    """返回当前 UTC 时间（带时区）。"""
    return datetime.now(timezone.utc)


def _parse_business_time(now: str | None) -> datetime:
    """解析业务时间参数。

    - now 为 None 时使用当前 UTC 时间；
    - now 为 ISO 8601 字符串时解析为带时区 datetime；
    - 解析失败抛出 validation_error。
    """
    if now is None:
        return _utc_now()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    if not isinstance(now, str):
        raise validation_error("业务时间格式无效")
    text = now.strip()
    if not text:
        raise validation_error("业务时间不能为空")
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise validation_error(f"业务时间格式无效: {now}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_business_time(value: datetime) -> str:
    """将业务时间格式化为 ISO 8601 字符串。"""
    return value.astimezone(timezone.utc).isoformat()


def _parse_date(value: Any) -> date | None:
    """解析日期字段，支持 date/datetime/ISO 字符串。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
            except ValueError:
                return None
    return None


def _batch_expiry_date(batch: Any) -> date | None:
    """从批次对象中提取过期日期。"""
    if isinstance(batch, dict):
        for key in ("expiryDate", "expiry_date", "expire_date", "expiration_date", "expired_at"):
            if key in batch:
                parsed = _parse_date(batch.get(key))
                if parsed is not None:
                    return parsed
        return None
    for attr in ("expiry_date", "expire_date", "expiration_date", "expired_at"):
        if hasattr(batch, attr):
            parsed = _parse_date(getattr(batch, attr))
            if parsed is not None:
                return parsed
    return None


def _batch_status(batch: Any) -> str | None:
    """从批次对象中提取状态。"""
    if isinstance(batch, dict):
        return batch.get("status")
    if hasattr(batch, "status"):
        return getattr(batch, "status")
    return None


def _batch_field(batch: Any, *names: str) -> Any:
    """按候选字段名从 dict 或对象中取值。"""
    if isinstance(batch, dict):
        for name in names:
            if name in batch:
                return batch.get(name)
        return None
    for name in names:
        if hasattr(batch, name):
            return getattr(batch, name)
    return None


def _batch_available_quantity(batch: Any) -> int | None:
    """计算批次可用量 quantity - reserved。"""
    if isinstance(batch, dict):
        qty = batch.get("quantity")
        reserved = batch.get("reserved", 0)
    else:
        qty = getattr(batch, "quantity", None)
        reserved = getattr(batch, "reserved", 0)
    if qty is None:
        return None
    try:
        return int(qty) - int(reserved or 0)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# 公开纯函数：业务日期与过期规则
# ---------------------------------------------------------------------------

def resolve_business_date(now: str | None = None) -> str:
    """解析业务日期，返回 YYYY-MM-DD。

    优先级：调用参数 now > 环境变量 APP_NOW > 服务器当前日期。
    APP_NOW 非 YYYY-MM-DD 或可解析 ISO 日期时抛 ValueError。
    """
    if now is not None:
        parsed = _parse_date(now)
        if parsed is None:
            raise ValueError(f"业务时间格式无效: {now}")
        return parsed.isoformat()

    env_now = os.environ.get("APP_NOW")
    if env_now is not None and str(env_now).strip():
        parsed = _parse_date(env_now)
        if parsed is None:
            raise ValueError(f"APP_NOW 格式无效: {env_now}")
        return parsed.isoformat()

    return _utc_now().date().isoformat()


def _resolve_business_date_or_error(now: str | None = None) -> str:
    """服务层使用的业务日期解析，失败抛 ServiceError(400)。"""
    try:
        return resolve_business_date(now)
    except ValueError as exc:
        raise ServiceError(400, "VALIDATION_ERROR", str(exc)) from exc


def is_expired(expiry_date: str, business_date: str) -> bool:
    """仅当 business_date > expiry_date 时返回 True；到期当天仍可用。"""
    expiry = _parse_date(expiry_date)
    business = _parse_date(business_date)
    if expiry is None or business is None:
        return False
    return business > expiry


def is_batch_expired(batch: dict, business_date: str) -> bool:
    """判断批次是否过期（使用批次 expiryDate）。"""
    expiry = _batch_expiry_date(batch)
    business = _parse_date(business_date)
    if expiry is None or business is None:
        return False
    return business > expiry


def is_batch_allocatable(batch: dict, business_date: str) -> bool:
    """判断批次是否可分配。

    排除：status=expired、frozen=True、frozenByCountTaskId 非空、
    quantity-reserved<=0、以及业务日期晚于 expiryDate 的批次。
    不修改 reserved。
    """
    status = _batch_status(batch)
    if status == _STATUS_EXPIRED:
        return False

    if _batch_field(batch, "frozen") is True:
        return False
    frozen_task = _batch_field(batch, "frozenByCountTaskId", "frozen_by_count_task_id")
    if frozen_task not in (None, ""):
        return False

    if is_batch_expired(batch, business_date):
        return False

    available = _batch_available_quantity(batch)
    if available is not None and available <= 0:
        return False

    return True


def filter_allocatable_batches(batches: list[dict], business_date: str) -> list[dict]:
    """过滤出可分配批次，只读，不修改输入。"""
    return [b for b in batches if is_batch_allocatable(b, business_date)]


# ---------------------------------------------------------------------------
# 存储工具
# ---------------------------------------------------------------------------

def _data_dir(data_dir: str | None) -> str:
    if data_dir:
        return data_dir
    return os.environ.get("FEFO_DATA_DIR", os.path.join(tempfile.gettempdir(), "fefo_data"))


def _orders_path(data_dir: str | None) -> str:
    return os.path.join(_data_dir(data_dir), "outbound_orders.json")


def _batches_path(data_dir: str | None) -> str:
    return os.path.join(_data_dir(data_dir), "batches.json")


def _m5_store_path(data_dir: str | None) -> str:
    return os.path.join(_data_dir(data_dir), "data.json")


def _load_json(path: str, default: Any) -> Any:
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return default


def _save_json(path: str, payload: Any) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(dir=directory or None, suffix=".tmp")
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _load_m5_store(data_dir: str | None) -> dict[str, Any]:
    raw = _load_json(_m5_store_path(data_dir), None)
    if not isinstance(raw, dict):
        raw = {}
    batches = raw.get("batches")
    warehouses = raw.get("warehouses")
    audit_logs = raw.get("auditLogs")
    return {
        "batches": batches if isinstance(batches, list) else [],
        "warehouses": warehouses if isinstance(warehouses, list) else [],
        "auditLogs": audit_logs if isinstance(audit_logs, list) else [],
    }


def _save_m5_store(store: dict[str, Any], data_dir: str | None) -> None:
    _save_json(_m5_store_path(data_dir), store)


def _warehouse_exists(store: dict[str, Any], warehouse_id: str) -> bool:
    for wh in store.get("warehouses", []):
        if isinstance(wh, dict) and wh.get("id") == warehouse_id:
            return True
    return False


def _has_expire_mark_audit(store: dict[str, Any], batch_id: str) -> bool:
    for log in store.get("auditLogs", []):
        if not isinstance(log, dict):
            continue
        if (
            log.get("action") == _ACTION_EXPIRE_MARK
            and log.get("objectType") == _OBJECT_TYPE_BATCH
            and log.get("objectId") == batch_id
        ):
            return True
    return False


def _mark_batch_expired(
    store: dict[str, Any],
    batch: dict[str, Any],
    *,
    business_date: str,
    occurred_at: str,
    actor_id: str,
    actor_role: str,
    trigger: str,
) -> bool:
    """将批次标记为过期并写审计；返回是否发生了状态变更。"""
    if batch.get("status") == _STATUS_EXPIRED:
        return False
    batch_id = batch.get("id")
    if batch_id is None:
        batch_id = batch.get("batchId")
    batch["status"] = _STATUS_EXPIRED
    batch["expiredAt"] = occurred_at
    batch["expiredBy"] = actor_id

    if not _has_expire_mark_audit(store, str(batch_id)):
        store.setdefault("auditLogs", []).append(
            {
                "action": _ACTION_EXPIRE_MARK,
                "objectType": _OBJECT_TYPE_BATCH,
                "objectId": str(batch_id),
                "actorId": actor_id,
                "actorRole": actor_role,
                "warehouseId": batch.get("warehouseId", batch.get("warehouse_id")),
                "occurredAt": occurred_at,
                "detail": {
                    "expiryDate": batch.get("expiryDate", batch.get("expiry_date")),
                    "businessDate": business_date,
                    "trigger": trigger,
                },
            }
        )
    return True


def _occurred_at(business_date: str) -> str:
    """构造审计 occurredAt，日期部分等于业务日期。"""
    return f"{business_date}T00:00:00"


def _batch_id_of(batch: dict[str, Any]) -> str:
    value = batch.get("id")
    if value is None:
        value = batch.get("batchId")
    return str(value) if value is not None else ""


def _batch_warehouse_id(batch: dict[str, Any]) -> str | None:
    value = batch.get("warehouseId")
    if value is None:
        value = batch.get("warehouse_id")
    return str(value) if value is not None else None


def _batch_sku_id(batch: dict[str, Any]) -> str | None:
    value = batch.get("skuId")
    if value is None:
        value = batch.get("sku_id")
    return str(value) if value is not None else None


# ---------------------------------------------------------------------------
# 惰性过期检查
# ---------------------------------------------------------------------------

def lazy_check_batch_expiry(
    data_dir: str,
    batch_id: str,
    *,
    now: str | None = None,
) -> dict:
    """查询单个批次时惰性触发过期检查。

    若业务日期晚于 expiryDate 且 status 非 expired，则置 status=expired、
    expiredAt、expiredBy，并写一条 EXPIRE_MARK 审计；否则原样返回。
    找不到批次抛 ServiceError(404, NOT_FOUND)。
    """
    business_date = _resolve_business_date_or_error(now)
    occurred_at = _occurred_at(business_date)

    with _LOCK:
        store = _load_m5_store(data_dir)
        target: dict[str, Any] | None = None
        for batch in store.get("batches", []):
            if not isinstance(batch, dict):
                continue
            if _batch_id_of(batch) == str(batch_id):
                target = batch
                break
        if target is None:
            raise ServiceError(404, "NOT_FOUND", f"批次不存在: {batch_id}")

        if target.get("status") != _STATUS_EXPIRED and is_batch_expired(target, business_date):
            _mark_batch_expired(
                store,
                target,
                business_date=business_date,
                occurred_at=occurred_at,
                actor_id="system",
                actor_role="system",
                trigger="lazy_query",
            )
            _save_m5_store(store, data_dir)

        return dict(target)


def lazy_expire_batches_for_query(
    data_dir: str,
    *,
    warehouse_id: str | None = None,
    batch_ids: list[str] | None = None,
    now: str | None = None,
) -> dict:
    """列表查询前按范围惰性触发过期检查。

    返回 LazyExpireResult 对应 dict。对不存在批次 id 忽略，不抛异常。
    """
    business_date = _resolve_business_date_or_error(now)
    occurred_at = _occurred_at(business_date)

    id_filter: set[str] | None = None
    if batch_ids is not None:
        id_filter = {str(b) for b in batch_ids}

    with _LOCK:
        store = _load_m5_store(data_dir)
        scanned = 0
        marked: list[str] = []
        changed = False

        for batch in store.get("batches", []):
            if not isinstance(batch, dict):
                continue
            if warehouse_id is not None and _batch_warehouse_id(batch) != str(warehouse_id):
                continue
            if id_filter is not None and _batch_id_of(batch) not in id_filter:
                continue
            scanned += 1
            if batch.get("status") == _STATUS_EXPIRED:
                continue
            if not is_batch_expired(batch, business_date):
                continue
            if _mark_batch_expired(
                store,
                batch,
                business_date=business_date,
                occurred_at=occurred_at,
                actor_id="system",
                actor_role="system",
                trigger="lazy_query",
            ):
                marked.append(_batch_id_of(batch))
                changed = True

        if changed:
            _save_m5_store(store, data_dir)

        result = LazyExpireResult(
            expired=len(marked),
            scanned=scanned,
            businessDate=business_date,
            markedBatchIds=marked,
        )
        return result.to_dict()


def prepare_allocation_batches(
    data_dir: str,
    warehouse_id: str,
    sku_id: str,
    *,
    now: str | None = None,
) -> list[dict]:
    """分配前准备候选批次。

    对同仓同 SKU 的过期候选惰性标记并写 EXPIRE_MARK 审计，
    再用 filter_allocatable_batches 过滤后返回可分配批次列表。
    过期批次保持原 reserved 且不进入返回列表。
    """
    business_date = _resolve_business_date_or_error(now)
    occurred_at = _occurred_at(business_date)

    with _LOCK:
        store = _load_m5_store(data_dir)
        candidates: list[dict[str, Any]] = []
        changed = False

        for batch in store.get("batches", []):
            if not isinstance(batch, dict):
                continue
            if _batch_warehouse_id(batch) != str(warehouse_id):
                continue
            if _batch_sku_id(batch) != str(sku_id):
                continue
            candidates.append(batch)
            if batch.get("status") == _STATUS_EXPIRED:
                continue
            if not is_batch_expired(batch, business_date):
                continue
            if _mark_batch_expired(
                store,
                batch,
                business_date=business_date,
                occurred_at=occurred_at,
                actor_id="system",
                actor_role="system",
                trigger="allocation",
            ):
                changed = True

        if changed:
            _save_m5_store(store, data_dir)

        return filter_allocatable_batches(candidates, business_date)


def pre_ship_expire_check(
    data_dir: str,
    batch_ids: list[str],
    *,
    now: str | None = None,
) -> dict:
    """发货前惰性过期检查。

    只标记过期并返回 PreShipExpireResult 对应 dict，
    对已过期批次不抛异常、不阻止发货。对不存在批次 id 忽略。
    """
    business_date = _resolve_business_date_or_error(now)
    occurred_at = _occurred_at(business_date)

    id_filter = {str(b) for b in batch_ids or []}

    with _LOCK:
        store = _load_m5_store(data_dir)
        marked: list[str] = []
        changed = False

        for batch in store.get("batches", []):
            if not isinstance(batch, dict):
                continue
            if _batch_id_of(batch) not in id_filter:
                continue
            if batch.get("status") == _STATUS_EXPIRED:
                continue
            if not is_batch_expired(batch, business_date):
                continue
            if _mark_batch_expired(
                store,
                batch,
                business_date=business_date,
                occurred_at=occurred_at,
                actor_id="system",
                actor_role="system",
                trigger="pre_ship",
            ):
                marked.append(_batch_id_of(batch))
                changed = True

        if changed:
            _save_m5_store(store, data_dir)

        result = PreShipExpireResult(
            expired=len(marked),
            businessDate=business_date,
            batchIds=marked,
        )
        return result.to_dict()


# ---------------------------------------------------------------------------
# 维护接口：过期检查
# ---------------------------------------------------------------------------

def expire_check(
    data_dir: str,
    actor_role: str,
    actor_id: str,
    actor_warehouse_id: str | None = None,
    warehouse_id: str | None = None,
    *,
    now: str | None = None,
) -> dict:
    """维护接口过期检查。

    仅允许 admin/supervisor。
    - supervisor 未传 warehouse_id 时默认 actor_warehouse_id；
      传入其他仓库返回 ServiceError(404, NOT_FOUND) 且不写数据。
    - admin 未传 warehouse_id 时全局扫描；传入则校验仓库存在，不存在返回 404。
    - warehouse_keeper/owner 返回 ServiceError(403, FORBIDDEN)。
    - actor_id 为空返回 ServiceError(401, UNAUTHORIZED)。
    - warehouseId 非字符串或空串返回 ServiceError(400, VALIDATION_ERROR)。
    成功返回 {expired, scanned, warehouseId, businessDate, markedBatchIds}。
    """
    if actor_id is None or str(actor_id).strip() == "":
        raise ServiceError(401, "UNAUTHORIZED", "未授权")

    role = str(actor_role) if actor_role is not None else ""
    if role not in (_ROLE_ADMIN, _ROLE_SUPERVISOR):
        raise ServiceError(403, "FORBIDDEN", "无权限执行该操作")

    if warehouse_id is not None:
        if not isinstance(warehouse_id, str) or warehouse_id.strip() == "":
            raise ServiceError(400, "VALIDATION_ERROR", "warehouseId 无效")
        warehouse_id = warehouse_id.strip()

    business_date = _resolve_business_date_or_error(now)
    occurred_at = _occurred_at(business_date)

    with _LOCK:
        store = _load_m5_store(data_dir)

        scope_warehouse: str | None
        if role == _ROLE_SUPERVISOR:
            if actor_warehouse_id is None or str(actor_warehouse_id).strip() == "":
                raise ServiceError(403, "FORBIDDEN", "supervisor 缺少仓库绑定，不能执行过期检查")
            actor_warehouse_id = str(actor_warehouse_id).strip()
            if warehouse_id is None:
                scope_warehouse = actor_warehouse_id
            else:
                if str(warehouse_id) != str(actor_warehouse_id):
                    raise ServiceError(404, "NOT_FOUND", "仓库不存在")
                scope_warehouse = warehouse_id
        else:  # admin
            if warehouse_id is not None:
                if not _warehouse_exists(store, warehouse_id):
                    raise ServiceError(404, "NOT_FOUND", "仓库不存在")
                scope_warehouse = warehouse_id
            else:
                scope_warehouse = None

        scanned = 0
        marked: list[str] = []
        changed = False

        for batch in store.get("batches", []):
            if not isinstance(batch, dict):
                continue
            if scope_warehouse is not None and _batch_warehouse_id(batch) != str(scope_warehouse):
                continue
            scanned += 1
            if batch.get("status") == _STATUS_EXPIRED:
                continue
            if not is_batch_expired(batch, business_date):
                continue
            if _mark_batch_expired(
                store,
                batch,
                business_date=business_date,
                occurred_at=occurred_at,
                actor_id=str(actor_id),
                actor_role=role,
                trigger="maintenance",
            ):
                marked.append(_batch_id_of(batch))
                changed = True

        if changed:
            _save_m5_store(store, data_dir)

        result = ExpireCheckResponse(
            expired=len(marked),
            scanned=scanned,
            warehouseId=scope_warehouse,
            businessDate=business_date,
            markedBatchIds=marked,
        )
        return result.to_dict()
