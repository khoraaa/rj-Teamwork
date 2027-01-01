"""按批次盘点、录入与审批服务。

本模块实现库存盘点（stocktake）的批次级盘点、录入与审批流程。
所有持久化均通过 src.json.service 提供的 JSON 存储接口完成，
不假定存在任何未声明的模块级函数。
"""
from __future__ import annotations


import json
import os
import threading
from datetime import date, datetime, timezone
from typing import Any

from src.json.service import (
    atomic_write_json,
    ensure_data_dir,
    load_collection,
    load_mapping,
    read_json_file,
    save_collection,
    save_mapping,
)

from src.m6.models import (
    COUNT_TASK_STATUS_APPROVED,
    COUNT_TASK_STATUS_COUNTING,
    COUNT_TASK_STATUS_REJECTED,
    COUNT_TASK_STATUS_REVIEW,
    COUNT_TASK_STATUSES,
    REF_TYPE_COUNT_TASK,
    BatchRelease,
    CountTask,
    CountTaskItem,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

ROLE_OWNER = "owner"
ROLE_SUPERVISOR = "supervisor"
ROLE_CLERK = "clerk"
ROLE_ADMIN = "admin"

SUPERVISOR_ROLES = {"supervisor", "warehouse_supervisor"}
KEEPER_ROLES = {"warehouse_keeper", "keeper", "warehouse_operator"}
ADMIN_ROLES = {"admin"}
OWNER_ROLES = {"owner"}

COUNT_TASKS_COLLECTION = "countTasks"
BATCHES_COLLECTION = "batches"
LEDGER_COLLECTION = "stockLedger"
AUDIT_COLLECTION = "auditLogs"
SESSIONS_COLLECTION = "sessions"
ACCOUNTS_COLLECTION = "accounts"
SEQUENCES_COLLECTION = "sequences"

_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------


class ServiceError(Exception):
    """盘点业务错误。"""

    def __init__(self, message: str, code: str = "SERVICE_ERROR", status: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}

    def to_response(self) -> dict[str, Any]:
        return {"error": self.to_dict()}


def validation_error(message: str) -> ServiceError:
    return ServiceError(message, code="VALIDATION_ERROR", status=400)


def unauthorized_error(message: str = "未授权") -> ServiceError:
    return ServiceError(message, code="UNAUTHORIZED", status=401)


def forbidden_error(message: str = "无权限执行该操作") -> ServiceError:
    return ServiceError(message, code="FORBIDDEN", status=403)


def not_found_error(message: str = "资源不存在") -> ServiceError:
    return ServiceError(message, code="NOT_FOUND", status=404)


def batch_locked_error(message: str = "批次已被锁定") -> ServiceError:
    return ServiceError(message, code="BATCH_LOCKED", status=409)


def invalid_state_error(message: str = "当前状态不允许该操作") -> ServiceError:
    return ServiceError(message, code="INVALID_STATE", status=409)


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


def _today(now: str | None = None) -> str:
    if now:
        return str(now)[:10]
    env_now = os.environ.get("APP_NOW")
    if env_now:
        return str(env_now)[:10]
    return date.today().isoformat()


def _require_actor(actor: dict | None) -> dict:
    if not actor or not isinstance(actor, dict):
        raise unauthorized_error()
    if not actor.get("id") and not actor.get("user_id") and not actor.get("username"):
        raise unauthorized_error()
    return actor


def _actor_id(actor: dict) -> str:
    return str(actor.get("id") or actor.get("user_id") or actor.get("username") or "")


def _actor_role(actor: dict) -> str:
    return str(actor.get("role") or "").strip().lower()


def _actor_warehouse(actor: dict) -> str:
    return str(actor.get("warehouseId") or actor.get("warehouse_id") or "")


def _is_supervisor(actor: dict) -> bool:
    return _actor_role(actor) in SUPERVISOR_ROLES


def _is_keeper(actor: dict) -> bool:
    return _actor_role(actor) in KEEPER_ROLES


def _is_admin(actor: dict) -> bool:
    return _actor_role(actor) in ADMIN_ROLES


def _is_owner(actor: dict) -> bool:
    return _actor_role(actor) in OWNER_ROLES


def _data_dir(data_dir: str | None) -> str:
    return ensure_data_dir(data_dir)


def _store_path(ddir: str) -> str:
    """M6 的共享 JSON 文件为 <data_dir>/store.json（设计约定）。"""
    return os.path.join(ddir, "store.json")


def _read_store(ddir: str) -> dict:
    path = _store_path(ddir)
    if not os.path.exists(path):
        return {}
    data = read_json_file(path)
    return data if isinstance(data, dict) else {}


def _write_store(ddir: str, data: dict) -> None:
    atomic_write_json(_store_path(ddir), data)


def _load_collection_key(key: str, ddir: str) -> list[dict]:
    items = _read_store(ddir).get(key, [])
    if not isinstance(items, list):
        return []
    return [dict(x) for x in items if isinstance(x, dict)]


def _save_collection_key(key: str, items: list[dict], ddir: str) -> None:
    data = _read_store(ddir)
    data[key] = items
    _write_store(ddir, data)


def _load_auth_mapping(key: str, ddir: str) -> dict:
    """共享 JSON 中的 sessions/accounts 可能是数组或字典，统一成字典视图。"""
    items = _read_store(ddir).get(key, [])
    if isinstance(items, dict):
        return items
    result: dict = {}
    if isinstance(items, list):
        for index, item in enumerate(items):
            if isinstance(item, dict):
                lookup = item.get("token") or item.get("id") or str(index)
                result[str(lookup)] = item
    return result


def _load_count_tasks(ddir: str) -> list[dict]:
    return _load_collection_key(COUNT_TASKS_COLLECTION, ddir)


def _save_count_tasks(items: list[dict], ddir: str) -> None:
    _save_collection_key(COUNT_TASKS_COLLECTION, items, ddir)


def _load_batches(ddir: str) -> list[dict]:
    # Integration uses M2's canonical batches.json; keep store.json for
    # standalone M6 fixtures/tests.
    path = os.path.join(ddir, "batches.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        if isinstance(value, list):
            return [dict(x) for x in value if isinstance(x, dict)]
    return _load_collection_key(BATCHES_COLLECTION, ddir)


def _save_batches(items: list[dict], ddir: str) -> None:
    _save_collection_key(BATCHES_COLLECTION, items, ddir)
    atomic_write_json(os.path.join(ddir, "batches.json"), items)


def _load_ledger(ddir: str) -> list[dict]:
    path = os.path.join(ddir, "stock_ledger.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        if isinstance(value, list):
            return [dict(x) for x in value if isinstance(x, dict)]
    return _load_collection_key(LEDGER_COLLECTION, ddir)


def _save_ledger(items: list[dict], ddir: str) -> None:
    _save_collection_key(LEDGER_COLLECTION, items, ddir)
    atomic_write_json(os.path.join(ddir, "stock_ledger.json"), items)


def _load_audit(ddir: str) -> list[dict]:
    path = os.path.join(ddir, "audit_logs.json")
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as handle:
            value = json.load(handle)
        if isinstance(value, list):
            return [dict(x) for x in value if isinstance(x, dict)]
    return _load_collection_key(AUDIT_COLLECTION, ddir)


def _save_audit(items: list[dict], ddir: str) -> None:
    _save_collection_key(AUDIT_COLLECTION, items, ddir)
    atomic_write_json(os.path.join(ddir, "audit_logs.json"), items)


def _next_id(prefix: str, existing: list[dict]) -> str:
    max_num = 0
    for item in existing:
        raw = str(item.get("id") or "")
        if raw.startswith(prefix):
            suffix = raw[len(prefix):]
            if suffix.isdigit():
                max_num = max(max_num, int(suffix))
    return f"{prefix}{max_num + 1:06d}"


def _as_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != int(value):
            return None
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return int(s)
        except ValueError:
            return None
    return None


def _batch_id(batch: dict) -> str:
    return str(batch.get("id") or "")


def _batch_warehouse(batch: dict) -> str:
    return str(batch.get("warehouseId") or batch.get("warehouse_id") or "")


def _batch_quantity(batch: dict) -> int:
    val = _as_int(batch.get("quantity"))
    return val if val is not None else 0


def _batch_reserved(batch: dict) -> int:
    val = _as_int(batch.get("reserved"))
    return val if val is not None else 0


def _batch_frozen(batch: dict) -> bool:
    return bool(batch.get("frozen", False))


def _find_batch(batches: list[dict], batch_id: str) -> dict | None:
    for b in batches:
        if _batch_id(b) == str(batch_id):
            return b
    return None


def _find_task(tasks: list[dict], task_id: str) -> dict | None:
    for t in tasks:
        if str(t.get("id")) == str(task_id):
            return t
    return None


def _task_to_dict(task: dict) -> dict:
    return CountTask.from_dict(task).to_dict()


def _append_audit(
    ddir: str,
    actor: dict,
    action: str,
    object_id: str,
    warehouse_id: str,
    detail: str,
    now: str | None,
) -> None:
    audits = _load_audit(ddir)
    audit_id = _next_id("AUD", audits)
    audits.append(
        {
            "id": audit_id,
            "operatorId": _actor_id(actor),
            "action": action,
            "objectType": "COUNT_TASK",
            "objectId": str(object_id),
            "occurredAt": _today(now),
            "warehouseId": warehouse_id,
            "detail": detail,
        }
    )
    _save_audit(audits, ddir)


# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------


def resolve_actor(headers: dict | None, data_dir: str | None = None) -> dict:
    """根据 Authorization 请求头解析当前操作者。"""
    if not headers or not isinstance(headers, dict):
        raise unauthorized_error()

    token = None
    for key, value in headers.items():
        if str(key).lower() == "authorization":
            token = value
            break
    if not token or not isinstance(token, str):
        raise unauthorized_error()

    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        raise unauthorized_error()

    ddir = _data_dir(data_dir)
    sessions = _load_auth_mapping(SESSIONS_COLLECTION, ddir)
    accounts = _load_auth_mapping(ACCOUNTS_COLLECTION, ddir)

    session = None
    if isinstance(sessions, dict):
        session = sessions.get(token)
        if session is None:
            for s in sessions.values():
                if isinstance(s, dict) and str(s.get("token") or "") == token:
                    session = s
                    break
    if not isinstance(session, dict):
        raise unauthorized_error()

    account_id = session.get("accountId") or session.get("account_id") or session.get("userId") or session.get("user_id")
    account = None
    if isinstance(accounts, dict) and account_id is not None:
        account = accounts.get(str(account_id))
        if account is None:
            for a in accounts.values():
                if isinstance(a, dict) and str(a.get("id") or "") == str(account_id):
                    account = a
                    break
    if not isinstance(account, dict):
        raise unauthorized_error()

    return {
        "id": str(account.get("id") or account_id or ""),
        "role": str(account.get("role") or ""),
        "warehouseId": str(account.get("warehouseId") or account.get("warehouse_id") or ""),
        "ownerId": str(account.get("ownerId") or account.get("owner_id") or ""),
    }


# ---------------------------------------------------------------------------
# 盘点任务：创建
# ---------------------------------------------------------------------------


def create_count_task(
    actor: dict,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """主管创建盘点任务。"""
    actor = _require_actor(actor)
    if not _is_supervisor(actor) and not _is_admin(actor):
        raise forbidden_error()

    if not isinstance(payload, dict):
        raise validation_error("请求体必须为对象")

    raw_ids = payload.get("batchIds")
    if raw_ids is None:
        raw_ids = payload.get("batch_ids")
    if raw_ids is None and payload.get("batchId") is not None:
        raw_ids = [payload.get("batchId")]
    if not isinstance(raw_ids, list) or not raw_ids:
        raise validation_error("batchIds 不能为空")

    batch_ids: list[str] = []
    seen: set[str] = set()
    for raw in raw_ids:
        if raw is None or isinstance(raw, (dict, list, bool)):
            raise validation_error("batchIds 含非法元素")
        bid = str(raw).strip()
        if not bid:
            raise validation_error("batchIds 含空值")
        if bid not in seen:
            seen.add(bid)
            batch_ids.append(bid)

    warehouse_id = str(payload.get("warehouseId") or _actor_warehouse(actor) or "")

    with _LOCK:
        ddir = _data_dir(data_dir)
        batches = _load_batches(ddir)
        tasks = _load_count_tasks(ddir)

        selected: list[dict] = []
        for bid in batch_ids:
            batch = _find_batch(batches, bid)
            if batch is None:
                raise not_found_error(f"批次不存在: {bid}")
            if warehouse_id and _batch_warehouse(batch) != warehouse_id:
                raise not_found_error(f"批次不存在: {bid}")
            selected.append(batch)

        for batch in selected:
            if _batch_reserved(batch) > 0 or _batch_frozen(batch):
                raise batch_locked_error(f"批次已被锁定: {_batch_id(batch)}")

        today = _today(now)
        task_id = _next_id("CT", tasks)

        items: list[CountTaskItem] = []
        for batch in selected:
            qty = _batch_quantity(batch)
            items.append(
                CountTaskItem(
                    batchId=_batch_id(batch),
                    snapshotQuantity=qty,
                    countedQuantity=None,
                    quantity=qty,
                    released=False,
                )
            )

        task = CountTask(
            id=task_id,
            status=COUNT_TASK_STATUS_COUNTING,
            warehouseId=warehouse_id,
            batchIds=list(batch_ids),
            items=items,
            createdBy=_actor_id(actor),
            createdAt=today,
            updatedAt=today,
            submittedAt=None,
            approvedAt=None,
            rejectedAt=None,
            rejectReason=None,
        )

        for batch in selected:
            batch["frozen"] = True
            batch["updatedAt"] = today

        tasks.append(task.to_dict())
        _save_count_tasks(tasks, ddir)
        _save_batches(batches, ddir)
        _append_audit(
            ddir,
            actor,
            "COUNT_TASK_CREATE",
            task_id,
            warehouse_id,
            f"创建盘点任务，批次: {','.join(batch_ids)}",
            now,
        )

        return task.to_dict()


# ---------------------------------------------------------------------------
# 盘点任务：查询
# ---------------------------------------------------------------------------


def list_count_tasks(
    actor: dict,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    warehouse_id: str | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """分页查询盘点任务。"""
    actor = _require_actor(actor)

    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = int(page_size)
    except (TypeError, ValueError):
        page_size = 20
    if page < 1:
        page = 1
    if page_size < 1:
        page_size = 20

    if _is_owner(actor):
        return {"items": [], "total": 0, "page": page, "pageSize": page_size}

    ddir = _data_dir(data_dir)
    tasks = _load_count_tasks(ddir)

    actor_wh = _actor_warehouse(actor)
    filtered: list[dict] = []
    for t in tasks:
        t_wh = str(t.get("warehouseId") or "")
        if not _is_admin(actor):
            if actor_wh and t_wh != actor_wh:
                continue
        if warehouse_id and t_wh != str(warehouse_id):
            continue
        if status and str(t.get("status") or "") != str(status):
            continue
        filtered.append(t)

    total = len(filtered)
    start = (page - 1) * page_size
    end = start + page_size
    page_items = filtered[start:end]

    return {
        "items": [_task_to_dict(t) for t in page_items],
        "total": total,
        "page": page,
        "pageSize": page_size,
    }


def get_count_task(
    actor: dict,
    task_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """查询单个盘点任务。"""
    actor = _require_actor(actor)
    if _is_owner(actor):
        raise not_found_error("盘点任务不存在")

    ddir = _data_dir(data_dir)
    tasks = _load_count_tasks(ddir)
    task = _find_task(tasks, task_id)
    if task is None:
        raise not_found_error("盘点任务不存在")

    actor_wh = _actor_warehouse(actor)
    if not _is_admin(actor) and actor_wh and str(task.get("warehouseId") or "") != actor_wh:
        raise not_found_error("盘点任务不存在")

    return _task_to_dict(task)


# ---------------------------------------------------------------------------
# 盘点任务：录入
# ---------------------------------------------------------------------------


def record_count(
    actor: dict,
    task_id: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """仓管员录入实盘数量。"""
    actor = _require_actor(actor)
    if not _is_keeper(actor) and not _is_admin(actor):
        raise forbidden_error()

    if not isinstance(payload, dict):
        raise validation_error("请求体必须为对象")

    raw_counted = payload.get("countedQuantity")
    if raw_counted is None:
        raw_counted = payload.get("counted_quantity")
    counted = _as_int(raw_counted)
    if counted is None or counted < 0:
        raise validation_error("countedQuantity 必须为非负整数")

    with _LOCK:
        ddir = _data_dir(data_dir)
        tasks = _load_count_tasks(ddir)
        task = _find_task(tasks, task_id)
        if task is None:
            raise not_found_error("盘点任务不存在")

        actor_wh = _actor_warehouse(actor)
        if not _is_admin(actor) and actor_wh and str(task.get("warehouseId") or "") != actor_wh:
            raise not_found_error("盘点任务不存在")

        if str(task.get("status") or "") != COUNT_TASK_STATUS_COUNTING:
            raise invalid_state_error("任务当前状态不允许录入")

        items = task.get("items") or []
        if not isinstance(items, list) or not items:
            raise invalid_state_error("任务无盘点项")

        batch_id = payload.get("batchId")
        if batch_id is None:
            batch_id = payload.get("batch_id")

        target: dict | None = None
        if batch_id is not None and str(batch_id).strip():
            bid = str(batch_id).strip()
            for it in items:
                if str(it.get("batchId") or "") == bid:
                    target = it
                    break
            if target is None:
                raise not_found_error("盘点项不存在")
        else:
            if len(items) == 1:
                target = items[0]
            else:
                raise validation_error("多批次任务必须指定 batchId")

        target["countedQuantity"] = counted
        target["quantity"] = counted
        task["updatedAt"] = _today(now)

        _save_count_tasks(tasks, ddir)
        _append_audit(
            ddir,
            actor,
            "COUNT_TASK_RECORD",
            task_id,
            str(task.get("warehouseId") or ""),
            f"录入批次 {target.get('batchId')} 实盘数量 {counted}",
            now,
        )

        return _task_to_dict(task)


# ---------------------------------------------------------------------------
# 盘点任务：提交
# ---------------------------------------------------------------------------


def submit_count_task(
    actor: dict,
    task_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """仓管员提交盘点任务进入复核。"""
    actor = _require_actor(actor)
    if not _is_keeper(actor) and not _is_admin(actor):
        raise forbidden_error()

    with _LOCK:
        ddir = _data_dir(data_dir)
        tasks = _load_count_tasks(ddir)
        task = _find_task(tasks, task_id)
        if task is None:
            raise not_found_error("盘点任务不存在")

        actor_wh = _actor_warehouse(actor)
        if not _is_admin(actor) and actor_wh and str(task.get("warehouseId") or "") != actor_wh:
            raise not_found_error("盘点任务不存在")

        if str(task.get("status") or "") != COUNT_TASK_STATUS_COUNTING:
            raise invalid_state_error("任务当前状态不允许提交")

        items = task.get("items") or []
        if not isinstance(items, list) or not items:
            raise invalid_state_error("任务无盘点项")

        for it in items:
            if it.get("countedQuantity") is None:
                raise invalid_state_error("存在未录入实盘数量的批次")

        today = _today(now)
        task["status"] = COUNT_TASK_STATUS_REVIEW
        task["submittedAt"] = today
        task["updatedAt"] = today

        _save_count_tasks(tasks, ddir)
        _append_audit(
            ddir,
            actor,
            "COUNT_TASK_SUBMIT",
            task_id,
            str(task.get("warehouseId") or ""),
            "提交盘点任务",
            now,
        )

        return _task_to_dict(task)


# ---------------------------------------------------------------------------
# 盘点任务：审批通过
# ---------------------------------------------------------------------------


def approve_count_task(
    actor: dict,
    task_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """主管审批通过盘点任务。"""
    actor = _require_actor(actor)
    if not _is_supervisor(actor) and not _is_admin(actor):
        raise forbidden_error()

    with _LOCK:
        ddir = _data_dir(data_dir)
        tasks = _load_count_tasks(ddir)
        task = _find_task(tasks, task_id)
        if task is None:
            raise not_found_error("盘点任务不存在")

        actor_wh = _actor_warehouse(actor)
        if not _is_admin(actor) and actor_wh and str(task.get("warehouseId") or "") != actor_wh:
            raise not_found_error("盘点任务不存在")

        if str(task.get("status") or "") != COUNT_TASK_STATUS_REVIEW:
            raise invalid_state_error("任务当前状态不允许审批")

        batches = _load_batches(ddir)
        ledger = _load_ledger(ddir)
        today = _today(now)

        items = task.get("items") or []
        released: list[dict] = []
        for it in items:
            bid = str(it.get("batchId") or "")
            counted = _as_int(it.get("countedQuantity"))
            if counted is None:
                raise invalid_state_error("存在未录入实盘数量的批次")

            batch = _find_batch(batches, bid)
            if batch is None:
                raise not_found_error(f"批次不存在: {bid}")

            old_qty = _batch_quantity(batch)
            delta = counted - old_qty

            batch["quantity"] = counted
            batch["availableQuantity"] = counted - int(batch.get("reserved") or 0)
            batch["frozen"] = False
            batch["updatedAt"] = today

            if delta != 0:
                ledger_id = _next_id("LED", ledger)
                ledger.append(
                    {
                        "id": ledger_id,
                        "batchId": bid,
                        "warehouseId": str(batch.get("warehouseId") or task.get("warehouseId") or ""),
                        "skuId": str(batch.get("skuId") or ""),
                        "delta": delta,
                        "refType": REF_TYPE_COUNT_TASK,
                        "refId": str(task.get("id") or ""),
                        "occurredAt": today,
                        "operatorId": _actor_id(actor),
                        "note": f"盘点调整 {old_qty} -> {counted}",
                    }
                )

            it["quantity"] = counted
            it["released"] = True
            released.append(
                BatchRelease(batchId=bid, quantity=counted, released=True).to_dict()
            )

        task["status"] = COUNT_TASK_STATUS_APPROVED
        task["approvedAt"] = today
        task["updatedAt"] = today

        _save_count_tasks(tasks, ddir)
        _save_batches(batches, ddir)
        _save_ledger(ledger, ddir)
        _append_audit(
            ddir,
            actor,
            "COUNT_TASK_APPROVE",
            task_id,
            str(task.get("warehouseId") or ""),
            "审批通过盘点任务",
            now,
        )

        result = _task_to_dict(task)
        result["releasedBatches"] = released
        return result


# ---------------------------------------------------------------------------
# 盘点任务：驳回
# ---------------------------------------------------------------------------


def reject_count_task(
    actor: dict,
    task_id: str,
    reason: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """主管驳回盘点任务，必须提供理由。"""
    actor = _require_actor(actor)
    if not _is_supervisor(actor) and not _is_admin(actor):
        raise forbidden_error()

    if reason is None or not isinstance(reason, str) or not reason.strip():
        raise validation_error("驳回理由不能为空")
    reason = reason.strip()

    with _LOCK:
        ddir = _data_dir(data_dir)
        tasks = _load_count_tasks(ddir)
        task = _find_task(tasks, task_id)
        if task is None:
            raise not_found_error("盘点任务不存在")

        actor_wh = _actor_warehouse(actor)
        if not _is_admin(actor) and actor_wh and str(task.get("warehouseId") or "") != actor_wh:
            raise not_found_error("盘点任务不存在")

        if str(task.get("status") or "") != COUNT_TASK_STATUS_REVIEW:
            raise invalid_state_error("任务当前状态不允许驳回")

        batches = _load_batches(ddir)
        today = _today(now)

        items = task.get("items") or []
        released: list[dict] = []
        for it in items:
            bid = str(it.get("batchId") or "")
            batch = _find_batch(batches, bid)
            if batch is not None:
                batch["frozen"] = False
                batch["updatedAt"] = today
                qty = _batch_quantity(batch)
            else:
                qty = _as_int(it.get("quantity")) or 0
            it["released"] = True
            released.append(
                BatchRelease(batchId=bid, quantity=qty, released=True).to_dict()
            )

        task["status"] = COUNT_TASK_STATUS_REJECTED
        task["rejectedAt"] = today
        task["rejectReason"] = reason
        task["updatedAt"] = today

        _save_count_tasks(tasks, ddir)
        _save_batches(batches, ddir)
        _append_audit(
            ddir,
            actor,
            "COUNT_TASK_REJECT",
            task_id,
            str(task.get("warehouseId") or ""),
            f"驳回盘点任务，理由: {reason}",
            now,
        )

        result = _task_to_dict(task)
        result["releasedBatches"] = released
        return result
