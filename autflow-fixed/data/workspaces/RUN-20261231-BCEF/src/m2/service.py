"""M2 商品发布与审核：业务逻辑与接口路由。

数据保存在单个 JSON 文件（默认 data/db.json），所有写操作经进程内串行写队列
执行“写临时文件 + 原子 rename”，保证并发原子性。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from .models import (
    Audit,
    ConflictError,
    ForbiddenError,
    Item,
    NotFoundError,
    STATUS_BIDDING,
    STATUS_PENDING,
    STATUS_REJECTED,
    ValidationError,
    now_iso,
    validate_create_payload,
    validate_reject_reason,
)

DEFAULT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"
)
DB_FILENAME = "db.json"

_WRITE_LOCK = threading.RLock()

_EMPTY_DB: dict[str, Any] = {
    "users": [],
    "items": [],
    "bids": [],
    "orders": [],
    "reviews": [],
    "disputes": [],
    "audits": [],
    "extensions": [],
    "scans": [],
}


def _db_path(data_dir: str | None = None) -> str:
    base = data_dir or os.environ.get("DATA_DIR") or DEFAULT_DATA_DIR
    return os.path.join(base, DB_FILENAME)


class StorageError(RuntimeError):
    """本地数据文件损坏或不可读，对应 HTTP 500；禁止在损坏数据上写回。"""

    def __init__(self, message: str = "本地数据文件不可用") -> None:
        super().__init__(message)
        self.message = message


def _empty_db() -> dict:
    return {k: (list(v) if isinstance(v, list) else v) for k, v in _EMPTY_DB.items()}


def _backup_corrupt(path: str) -> str | None:
    """把损坏的数据文件另存备份，避免后续写入覆盖原始内容。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    backup = f"{path}.corrupt-{stamp}"
    try:
        os.replace(path, backup)
        return backup
    except OSError:
        return None


def _load_db(data_dir: str | None = None) -> dict:
    """读取本地数据文件。

    区分两种分支：文件不存在 -> 返回空库（首次运行）；文件存在但解析失败
    -> 备份为 db.json.corrupt-<ts> 并抛 StorageError，绝不在空库上写回覆盖。
    """
    path = _db_path(data_dir)
    if not os.path.exists(path):
        return _empty_db()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (json.JSONDecodeError, OSError, UnicodeDecodeError) as exc:
        backup = _backup_corrupt(path)
        raise StorageError(
            f"本地数据文件损坏，已备份为 {backup or '（备份失败）'}：{exc}"
        ) from exc
    if not isinstance(data, dict):
        backup = _backup_corrupt(path)
        raise StorageError(f"本地数据文件结构非法，已备份为 {backup or '（备份失败）'}")
    for key, default in _EMPTY_DB.items():
        if key not in data or not isinstance(data[key], list):
            data[key] = list(default) if isinstance(default, list) else default
    return data


def _save_db(db: dict, data_dir: str | None = None) -> None:
    path = _db_path(data_dir)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".db-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(db, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _mutate(data_dir: str | None, fn: Callable[[dict], Any]) -> Any:
    """在串行写队列内执行读-改-写。

    fn 抛异常时不写回（避免把半成品状态落盘）；_load_db 抛 StorageError 时
    直接向上传播，绝不在空库基础上覆盖原文件。
    """
    with _WRITE_LOCK:
        db = _load_db(data_dir)
        result = fn(db)
        _save_db(db, data_dir)
        return result


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _append_audit(
    db: dict,
    action: str,
    actor_id: str,
    actor_role: str,
    target_type: str,
    target_id: str,
    detail: dict | None,
    created_at: str,
) -> None:
    audit = Audit(
        id=_new_id("aud"),
        action=action,
        actorId=actor_id,
        actorRole=actor_role,
        targetType=target_type,
        targetId=target_id,
        detail=detail or {},
        createdAt=created_at,
    )
    db["audits"].append(audit.to_dict())


def _find_item(db: dict, item_id: str) -> dict | None:
    for raw in db["items"]:
        if isinstance(raw, dict) and raw.get("id") == item_id:
            return raw
    return None


def _visible_to(item: dict, viewer_id: str | None, viewer_role: str | None) -> bool:
    """可见性规则：管理员可见全部；普通学生仅可见本人发布的商品。

    M2 是「商品发布与审核」模块，其学生端列表/详情面向"我的发布"视角，
    全网浏览与出价由 M3/M5 承担，因此非 ADMIN 访问者只放行 ownerId 匹配的条目。
    """
    if viewer_role == "ADMIN":
        return True
    return bool(viewer_id) and item.get("ownerId") == viewer_id


def _paginate(records: list[dict], page: int, page_size: int) -> dict:
    try:
        page = int(page)
    except (TypeError, ValueError):
        raise ValidationError("page 必须为正整数", "page")
    try:
        page_size = int(page_size)
    except (TypeError, ValueError):
        raise ValidationError("pageSize 必须为正整数", "pageSize")
    if page < 1:
        raise ValidationError("page 必须为正整数", "page")
    if page_size < 1:
        raise ValidationError("pageSize 必须为正整数", "pageSize")
    total = len(records)
    start = (page - 1) * page_size
    end = start + page_size
    return {
        "items": records[start:end],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "totalPages": (total + page_size - 1) // page_size if page_size else 0,
    }


def _normalize_status_filter(status: str | None) -> str | None:
    if status is None:
        return None
    text = str(status).strip().upper()
    if not text or text == "ALL":
        return None
    return text


def create_item(
    owner_id: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """学生创建商品，初始状态 PENDING。"""
    if not owner_id:
        raise ForbiddenError("未登录")
    created_at = now_iso(now)
    fields = validate_create_payload(payload, created_at)

    def _apply(db: dict) -> dict:
        item = Item(
            id=_new_id("item"),
            ownerId=owner_id,
            title=fields["title"],
            description=fields["description"],
            category=fields["category"],
            startPriceCents=fields["startPriceCents"],
            minIncrementCents=fields["minIncrementCents"],
            endTime=fields["endTime"],
            status=STATUS_PENDING,
            currentPriceCents=fields["startPriceCents"],
            bidCount=0,
            highestBidderId=None,
            rejectReason=None,
            reviewedBy=None,
            reviewedAt=None,
            createdAt=created_at,
            updatedAt=created_at,
            statusHistory=[
                {"status": STATUS_PENDING, "at": created_at, "by": owner_id, "note": "创建商品"}
            ],
        )
        record = item.to_dict()
        db["items"].append(record)
        _append_audit(
            db,
            "ITEM_CREATE",
            owner_id,
            "STUDENT",
            "ITEM",
            item.id,
            {"title": item.title, "startPriceCents": item.startPriceCents},
            created_at,
        )
        return record

    record = _mutate(data_dir, _apply)
    return Item.from_dict(record).public_dict()


def list_items(
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
    viewer_id: str | None = None,
    viewer_role: str | None = None,
    data_dir: str | None = None,
) -> dict:
    """学生端商品列表：按可见范围过滤，支持 status=ALL。"""
    db = _load_db(data_dir)
    wanted = _normalize_status_filter(status)
    records: list[dict] = []
    for raw in db["items"]:
        if not isinstance(raw, dict):
            continue
        if wanted is not None and raw.get("status") != wanted:
            continue
        if not _visible_to(raw, viewer_id, viewer_role):
            continue
        records.append(Item.from_dict(raw).public_dict())
    records.sort(key=lambda r: (r.get("createdAt") or "", r.get("id") or ""), reverse=True)
    return _paginate(records, page, page_size)


def get_item(
    item_id: str,
    viewer_id: str | None = None,
    viewer_role: str | None = None,
    data_dir: str | None = None,
) -> dict:
    """商品详情；不可见时抛 NotFoundError（不泄露标题等敏感字段）。"""
    db = _load_db(data_dir)
    raw = _find_item(db, item_id)
    if raw is None:
        raise NotFoundError("商品不存在")
    if not _visible_to(raw, viewer_id, viewer_role):
        raise NotFoundError("商品不存在")
    return Item.from_dict(raw).public_dict()


def list_admin_items(
    status: str | None = None,
    page: int = 1,
    page_size: int = 50,
    data_dir: str | None = None,
) -> dict:
    """管理员审核队列：可见全部状态。"""
    db = _load_db(data_dir)
    wanted = _normalize_status_filter(status)
    records: list[dict] = []
    for raw in db["items"]:
        if not isinstance(raw, dict):
            continue
        if wanted is not None and raw.get("status") != wanted:
            continue
        records.append(Item.from_dict(raw).public_dict())
    records.sort(key=lambda r: (r.get("createdAt") or "", r.get("id") or ""), reverse=True)
    return _paginate(records, page, page_size)


def approve_item(
    item_id: str,
    admin_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """管理员审核通过：PENDING -> BIDDING。"""
    if not admin_id:
        raise ForbiddenError("未登录")
    at = now_iso(now)

    def _apply(db: dict) -> dict:
        raw = _find_item(db, item_id)
        if raw is None:
            raise NotFoundError("商品不存在")
        if raw.get("status") != STATUS_PENDING:
            raise ConflictError("仅待审核商品可以审核通过")
        raw["status"] = STATUS_BIDDING
        raw["reviewedBy"] = admin_id
        raw["reviewedAt"] = at
        raw["rejectReason"] = None
        raw["updatedAt"] = at
        history = raw.get("statusHistory")
        if not isinstance(history, list):
            history = []
        history.append(
            {"status": STATUS_BIDDING, "at": at, "by": admin_id, "note": "审核通过"}
        )
        raw["statusHistory"] = history
        _append_audit(
            db,
            "ITEM_APPROVE",
            admin_id,
            "ADMIN",
            "ITEM",
            item_id,
            {"from": STATUS_PENDING, "to": STATUS_BIDDING},
            at,
        )
        return raw

    record = _mutate(data_dir, _apply)
    return Item.from_dict(record).public_dict()


def reject_item(
    item_id: str,
    admin_id: str,
    reason: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """管理员审核拒绝：必须填写原因，PENDING -> REJECTED。"""
    if not admin_id:
        raise ForbiddenError("未登录")
    at = now_iso(now)
    clean_reason = validate_reject_reason(reason)

    def _apply(db: dict) -> dict:
        raw = _find_item(db, item_id)
        if raw is None:
            raise NotFoundError("商品不存在")
        if raw.get("status") != STATUS_PENDING:
            raise ConflictError("仅待审核商品可以审核拒绝")
        raw["status"] = STATUS_REJECTED
        raw["rejectReason"] = clean_reason
        raw["reviewedBy"] = admin_id
        raw["reviewedAt"] = at
        raw["updatedAt"] = at
        history = raw.get("statusHistory")
        if not isinstance(history, list):
            history = []
        history.append(
            {"status": STATUS_REJECTED, "at": at, "by": admin_id, "note": clean_reason}
        )
        raw["statusHistory"] = history
        _append_audit(
            db,
            "ITEM_REJECT",
            admin_id,
            "ADMIN",
            "ITEM",
            item_id,
            {"from": STATUS_PENDING, "to": STATUS_REJECTED, "reason": clean_reason},
            at,
        )
        return raw

    record = _mutate(data_dir, _apply)
    return Item.from_dict(record).public_dict()
