"""M9 本地 JSON 持久化 —— 工单存储服务（并发安全 + 原子写入 + 分页筛选）。

所有读写只落在 ``data_dir`` 下的 tickets.json（缺省 ``data/``），
不连接真实数据库或外部服务；写入采用「进程内 RLock + 同目录临时文件 + os.replace」，
保证并发下不产生半写文件、不覆盖丢单。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from src.json.models import (
    DEFAULT_POLICIES,
    DEFAULT_PRIORITY,
    DEFAULT_STATUS,
    PRIORITIES,
    STATUSES,
    NotFoundError,
    PageMeta,
    ServiceError,
    Ticket,
    TicketCreateRequest,
    TicketListResponse,
    TicketUpdateRequest,
    ValidationError,
    VersionConflictError,
    compute_due_times,
    now_iso,
    validate_changes,
    validate_ticket_payload,
)

TICKETS_FILE = "tickets.json"
SLA_FILE = "sla.json"
DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 1000

logger = logging.getLogger(__name__)


class StorageCorruptedError(ServiceError):
    """tickets.json 存在但无法解析：禁止继续覆盖写入，避免丢单。"""

    code = "STORAGE_CORRUPTED"
    http_status = 500

_LOCKS_GUARD = threading.Lock()
_LOCKS: dict[str, threading.RLock] = {}


def _lock_for(data_dir: str | Path) -> threading.RLock:
    key = str(Path(data_dir).resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _tickets_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / TICKETS_FILE


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def _atomic_write_json(path: Path, payload: Any) -> None:
    """先写同目录临时文件，再 os.replace 原子替换目标文件。"""
    _ensure_dir(path.parent)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _read_raw_tickets(path: Path) -> list[dict[str, Any]]:
    """读取工单数组；文件不存在视为空库，文件损坏必须报错而不是静默返回空。"""
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except json.JSONDecodeError as exc:
        logger.error("tickets store unreadable (invalid JSON): %s", path, exc_info=True)
        raise StorageCorruptedError(
            f"tickets store is not valid JSON: {path}",
            details={"path": str(path), "reason": str(exc)},
        ) from exc
    except OSError as exc:
        logger.error("tickets store unreadable (I/O error): %s", path, exc_info=True)
        raise StorageCorruptedError(
            f"tickets store cannot be read: {path}",
            details={"path": str(path), "reason": str(exc)},
        ) from exc
    if not isinstance(raw, list):
        logger.error("tickets store root element is not a JSON array: %s", path)
        raise StorageCorruptedError(
            f"tickets store root element must be an array: {path}",
            details={"path": str(path), "type": type(raw).__name__},
        )
    if any(not isinstance(item, dict) for item in raw):
        raise StorageCorruptedError("tickets store contains a non-object record")
    return raw


def _load_sla(data_dir: str | Path) -> dict[str, Any]:
    """读取 sla.json 的只读快照；不可用时回退默认策略（不会覆盖写入该文件）。"""
    path = Path(data_dir) / SLA_FILE
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (json.JSONDecodeError, OSError) as exc:
        raise StorageCorruptedError("SLA store cannot be read") from exc
    if not isinstance(raw, dict):
        raise StorageCorruptedError("SLA store must be an object")
    return raw


def _sla_for_tenant(data_dir: str | Path, tenant_id: str) -> tuple[dict, dict, list]:
    """返回该租户的 (policies, work_hours, holidays)；缺省回退共享默认策略。"""
    sla = _load_sla(data_dir)
    entry = sla.get(tenant_id)
    if not isinstance(entry, dict):
        entry = sla.get("_default")
    if not isinstance(entry, dict):
        entry = {}
    policies = entry.get("policies")
    policies = policies if isinstance(policies, dict) else dict(DEFAULT_POLICIES)
    work_hours = entry.get("work_hours")
    work_hours = work_hours if isinstance(work_hours, dict) else {}
    holidays = entry.get("holidays")
    holidays = holidays if isinstance(holidays, list) else []
    return policies, work_hours, holidays


# ---------------------------------------------------------------------------
# 基础读写
# ---------------------------------------------------------------------------


def read_tickets(data_dir: str | Path = "data") -> list[dict]:
    """读取 tickets.json 中的工单数组；文件不存在返回空数组，文件损坏抛 STORAGE_CORRUPTED。"""
    path = _tickets_path(data_dir)
    with _lock_for(data_dir):
        records = _read_raw_tickets(path)
    logger.debug("tickets store read: %s (%d records)", path, len(records))
    return records


def write_tickets(tickets: list[dict], data_dir: str | Path = "data") -> None:
    """整体覆盖写 tickets.json（原子替换），输入必须为工单对象数组。"""
    if not isinstance(tickets, list):
        raise ValidationError("tickets must be a list")
    normalized: list[dict] = []
    for item in tickets:
        if not isinstance(item, dict):
            raise ValidationError("each ticket must be an object")
        normalized.append(dict(item))
    path = _tickets_path(data_dir)
    with _lock_for(data_dir):
        _atomic_write_json(path, normalized)
        logger.info("tickets store written: %s (%d records)", path, len(normalized))


# ---------------------------------------------------------------------------
# 单工单操作
# ---------------------------------------------------------------------------


def create_ticket(ticket: dict, data_dir: str | Path = "data", now: str | None = None) -> dict:
    """创建工单：校验 → 计算 SLA 期限 → 版本号 1 → 原子追加写回。"""
    request = TicketCreateRequest.from_dict(ticket or {})
    request.validate()
    payload = request.to_dict()
    # 服务端生成字段禁止由客户端注入（id / 期限 / 版本 / 时间戳）。
    for server_field in (
        "id",
        "version",
        "first_response_due_at",
        "resolution_due_at",
        "first_response_at",
        "resolution_at",
        "created_at",
        "updated_at",
    ):
        payload.pop(server_field, None)

    base_time = now_iso(now)
    policies, work_hours, holidays = _sla_for_tenant(data_dir, request.tenant_id)
    first_due, resolution_due = compute_due_times(
        request.priority,
        base_time,
        policies=policies,
        work_hours=work_hours,
        holidays=holidays,
    )

    path = _tickets_path(data_dir)
    with _lock_for(data_dir):
        tickets = _read_raw_tickets(path)
        existing_ids = {str(item.get("id")) for item in tickets}
        ticket_id = f"T-{uuid.uuid4().hex[:12]}"
        while ticket_id in existing_ids:
            ticket_id = f"T-{uuid.uuid4().hex[:12]}"

        model = Ticket.from_dict(
            {
                **payload,
                "id": ticket_id,
                "priority": request.priority if request.priority in PRIORITIES else DEFAULT_PRIORITY,
                "status": request.status if request.status in STATUSES else DEFAULT_STATUS,
                "version": 1,
                "first_response_due_at": first_due,
                "resolution_due_at": resolution_due,
                "first_response_at": None,
                "resolution_at": None,
                "created_at": base_time,
                "updated_at": base_time,
            }
        )
        record = model.to_dict()
        tickets.append(record)
        _atomic_write_json(path, tickets)
        logger.info("ticket created: %s (total %d)", record["id"], len(tickets))
    return record


def get_ticket(ticket_id: str, data_dir: str | Path = "data") -> dict | None:
    """按 id 读取单张工单；不存在返回 None。"""
    if not isinstance(ticket_id, str) or not ticket_id.strip():
        return None
    for item in read_tickets(data_dir):
        if str(item.get("id")) == ticket_id:
            return item
    return None


def update_ticket(
    ticket_id: str,
    changes: dict,
    expected_version: int | None = None,
    data_dir: str | Path = "data",
    now: str | None = None,
) -> dict:
    """按版本号乐观并发更新工单：版本不符抛 VersionConflictError(409)。"""
    if not isinstance(changes, dict):
        raise ValidationError("changes must be an object")
    request = TicketUpdateRequest.from_dict(changes)
    patch = request.to_changes()
    validate_changes(patch)

    path = _tickets_path(data_dir)
    with _lock_for(data_dir):
        tickets = _read_raw_tickets(path)
        index = next(
            (i for i, item in enumerate(tickets) if str(item.get("id")) == str(ticket_id)),
            None,
        )
        if index is None:
            raise NotFoundError(f"ticket not found: {ticket_id}")
        current = dict(tickets[index])
        try:
            current_version = int(current.get("version", 1) or 1)
        except (TypeError, ValueError) as exc:
            raise StorageCorruptedError("stored version is invalid") from exc
        expected = expected_version if expected_version is not None else request.expected_version
        try:
            expected = int(expected) if expected is not None else None
        except (TypeError, ValueError) as exc:
            raise ValidationError("expected_version must be an integer") from exc
        if expected is not None and expected != current_version:
            raise VersionConflictError(
                f"ticket version conflict: expected {expected}, current {current_version}",
                details={"ticket_id": str(ticket_id), "current_version": current_version},
            )

        stamped = now_iso(now)
        # 归属与创建信息不可通过更新改写（跨租户/改归属只能走受控业务接口）。
        for immutable in ("id", "tenant_id", "created_by", "created_at"):
            patch.pop(immutable, None)
        merged = {**current, **patch}
        merged.pop("version", None)
        model = Ticket.from_dict(
            {
                **merged,
                "id": current.get("id"),
                "tenant_id": merged.get("tenant_id", current.get("tenant_id")),
                "created_by": merged.get("created_by", current.get("created_by")),
                "status": merged.get("status", current.get("status", DEFAULT_STATUS)),
                "priority": merged.get("priority", current.get("priority", DEFAULT_PRIORITY)),
                "version": current_version + 1,
                "created_at": current.get("created_at"),
                "updated_at": stamped,
            }
        )
        record = model.to_dict()
        tickets[index] = record
        _atomic_write_json(path, tickets)
        logger.info("ticket updated: %s (version %d)", record["id"], record["version"])
    return record


# ---------------------------------------------------------------------------
# 列表（筛选 + 分页）
# ---------------------------------------------------------------------------


def _normalize_page_args(page: Any, page_size: Any) -> tuple[int, int]:
    try:
        page_value = int(page)
    except (TypeError, ValueError):
        page_value = DEFAULT_PAGE
    try:
        size_value = int(page_size)
    except (TypeError, ValueError):
        size_value = DEFAULT_PAGE_SIZE
    if page_value < 1:
        page_value = DEFAULT_PAGE
    if size_value < 1:
        size_value = DEFAULT_PAGE_SIZE
    if size_value > MAX_PAGE_SIZE:
        size_value = MAX_PAGE_SIZE
    return page_value, size_value


def list_tickets(
    data_dir: str | Path = "data",
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    tenant_id: str | None = None,
    created_by: str | None = None,
    assignee_id: str | None = None,
) -> dict:
    """按 tenant_id/created_by/assignee_id/status 精确筛选后分页，返回 {items, meta}。"""
    page_value, size_value = _normalize_page_args(page, page_size)
    if status is not None and status not in STATUSES:
        raise ValidationError(f"invalid status: {status}")

    rows = read_tickets(data_dir)
    filtered: list[dict] = []
    for item in rows:
        if tenant_id is not None and str(item.get("tenant_id")) != str(tenant_id):
            continue
        if created_by is not None and str(item.get("created_by")) != str(created_by):
            continue
        if assignee_id is not None and str(item.get("assignee_id")) != str(assignee_id):
            continue
        if status is not None and str(item.get("status")) != str(status):
            continue
        filtered.append(item)

    total = len(filtered)
    start = (page_value - 1) * size_value
    items = filtered[start : start + size_value]
    response = TicketListResponse(items=items, meta=PageMeta(page=page_value, page_size=size_value, total=total))
    return response.to_dict()


__all__ = [
    "ServiceError",
    "StorageCorruptedError",
    "ValidationError",
    "NotFoundError",
    "VersionConflictError",
    "read_tickets",
    "write_tickets",
    "create_ticket",
    "get_ticket",
    "update_ticket",
    "list_tickets",
]
