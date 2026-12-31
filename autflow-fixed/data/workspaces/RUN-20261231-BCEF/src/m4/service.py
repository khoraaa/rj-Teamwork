"""M4 竞价出价与并发控制：业务逻辑与接口路由。

设计要点：
- 所有金额为整数分，比较与计算全部使用 int。
- 时间统一使用项目业务时间 APP_NOW（环境变量注入），到达 endTime 视为已结束。
- 所有写操作经进程内串行写队列执行“写临时文件 + 原子 rename”，保证并发出价原子性。
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

try:  # 作为包内模块导入（正常路径）
    from .models import (
        BIDDABLE_STATUSES,
        Bid,
        BidConflictError,
        BidCreateResponse,
        BidError,
        BidForbiddenError,
        BidListResponse,
        BidNotFoundError,
        BidValidationError,
        Item,
        validate_amount_cents,
        validate_bidder_id,
        validate_item_id,
    )
except ImportError:  # 以文件路径独立加载时回退到绝对导入
    from src.m4.models import (  # type: ignore[no-redef]
        BIDDABLE_STATUSES,
        Bid,
        BidConflictError,
        BidCreateResponse,
        BidError,
        BidForbiddenError,
        BidListResponse,
        BidNotFoundError,
        BidValidationError,
        Item,
        validate_amount_cents,
        validate_bidder_id,
        validate_item_id,
    )

DEFAULT_DATA_DIR = os.path.join(os.getcwd(), "data")
DB_FILENAME = "db.json"

# 进程内串行写队列：跨模块（出价/扫描/下单/支付/争议裁决/评价）共享同一把锁。
# 通过模块级注册表按锁名复用，保证同一进程内所有模块拿到的是同一个 RLock 实例。
_WRITE_LOCK_NAME = "campus_market_db_write_queue"
_LOCK_REGISTRY: dict[str, threading.RLock] = {}
_LOCK_REGISTRY_GUARD = threading.Lock()


def _shared_write_lock(name: str = _WRITE_LOCK_NAME) -> threading.RLock:
    """返回进程内唯一的串行写队列锁（同名锁全局复用）。"""
    with _LOCK_REGISTRY_GUARD:
        lock = _LOCK_REGISTRY.get(name)
        if lock is None:
            lock = threading.RLock()
            _LOCK_REGISTRY[name] = lock
        return lock


_WRITE_LOCK = _shared_write_lock()


# --------------------------------------------------------------------------
# 时间工具
# --------------------------------------------------------------------------
def _parse_time(value: str) -> datetime:
    """解析 ISO8601 时间字符串为带时区的 datetime。"""
    text = (value or "").strip()
    if not text:
        raise BidValidationError("时间字段为空")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise BidValidationError(f"时间格式非法: {value}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def resolve_now(now: str | None = None) -> str:
    """返回当前业务时间字符串：显式 now > 环境变量 APP_NOW > 系统 UTC 时间。"""
    if now:
        _parse_time(now)
        return now
    env_now = os.environ.get("APP_NOW", "").strip()
    if env_now:
        _parse_time(env_now)
        return env_now
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def is_ended(item: Item, now: str) -> bool:
    """当前时间到达（或超过）结束时间即视为已结束。"""
    if not item.endTime:
        return False
    return _parse_time(now) >= _parse_time(item.endTime)


# --------------------------------------------------------------------------
# 数据文件读写（写临时文件 + 原子 rename）
# --------------------------------------------------------------------------
def _db_path(data_dir: str | None = None) -> str:
    base = data_dir or os.environ.get("DATA_DIR") or DEFAULT_DATA_DIR
    return os.path.join(base, DB_FILENAME)


def _empty_db() -> dict:
    return {"users": [], "items": [], "bids": [], "orders": [], "reviews": [], "disputes": [], "audits": []}


def _read_db(path: str) -> dict:
    """读取本地 JSON 数据文件。

    文件不存在 → 返回空库（首次写入场景）。
    文件存在但读取/解析失败 → 备份为 .corrupt 并抛出异常，禁止静默返回空库覆盖原数据。
    """
    if not os.path.exists(path):
        return _empty_db()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError) as exc:
        backup = f"{path}.corrupt"
        try:
            os.replace(path, backup)
        except OSError:
            backup = "<备份失败>"
        _LOGGER.error("数据文件损坏，已备份到 %s 并中止本次读写: %s", backup, exc)
        raise BidError(f"数据文件损坏，已备份到 {backup}", status=500, code="DATA_CORRUPTED") from exc
    if not isinstance(raw, dict):
        backup = f"{path}.corrupt"
        try:
            os.replace(path, backup)
        except OSError:
            backup = "<备份失败>"
        _LOGGER.error("数据文件根节点不是对象，已备份到 %s 并中止本次读写", backup)
        raise BidError(f"数据文件损坏，已备份到 {backup}", status=500, code="DATA_CORRUPTED")
    db = _empty_db()
    db.update(raw)
    for key in ("users", "items", "bids", "orders", "reviews", "disputes", "audits"):
        if not isinstance(db.get(key), list):
            db[key] = []
    return db


def _write_db(path: str, db: dict) -> None:
    directory = os.path.dirname(path) or "."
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


def _serialized_write(path: str, mutator: Callable[[dict], Any]) -> Any:
    """在进程内串行写队列中执行读-改-写，保证并发原子性。

    队列锁为进程级共享锁（见 _shared_write_lock），出价、扫描、下单、支付、
    争议裁决、评价等跨模块写操作统一走该队列；mutator 抛异常时不写回文件。
    """
    with _WRITE_LOCK:
        db = _read_db(path)
        result = mutator(db)
        _write_db(path, db)
        return result


# --------------------------------------------------------------------------
# 查询辅助
# --------------------------------------------------------------------------
def _find_item(db: dict, item_id: str) -> Item | None:
    for raw in db.get("items", []):
        if isinstance(raw, dict) and str(raw.get("id", "")) == item_id:
            return Item.from_dict(raw)
    return None


def _item_index(db: dict, item_id: str) -> int:
    for idx, raw in enumerate(db.get("items", [])):
        if isinstance(raw, dict) and str(raw.get("id", "")) == item_id:
            return idx
    return -1


def _bids_for_item(db: dict, item_id: str) -> list[Bid]:
    bids = [
        Bid.from_dict(raw)
        for raw in db.get("bids", [])
        if isinstance(raw, dict) and str(raw.get("itemId", "")) == item_id
    ]
    # 契约：按 amountCents 升序、createdAt 升序排列
    bids.sort(key=lambda b: (b.amountCents, b.createdAt, b.seq, b.id))
    return bids


def _next_seq(db: dict) -> int:
    seq = 0
    for raw in db.get("bids", []):
        if isinstance(raw, dict):
            value = raw.get("seq", 0)
            if isinstance(value, int) and not isinstance(value, bool) and value > seq:
                seq = value
    return seq + 1


# --------------------------------------------------------------------------
# 公开接口
# --------------------------------------------------------------------------
def _is_visible(item: Item, viewer_id: str | None) -> bool:
    """商品可见性：未审核（PENDING/REJECTED）商品仅卖家本人可见。"""
    if item.status in BIDDABLE_STATUSES:
        return True
    if viewer_id is not None and viewer_id == item.sellerId:
        return True
    return False


def list_bids(
    item_id: str,
    data_dir: str | None = None,
    now: str | None = None,
    viewer_id: str | None = None,
) -> dict:
    """GET /api/items/{id}/bids：返回商品当前价与出价记录。

    viewer_id 为可选调用者身份：未审核（PENDING/REJECTED）商品对非卖家不可见，
    统一按 404 处理且不泄露标题等敏感字段。
    """
    item_id = validate_item_id(item_id)
    resolve_now(now)
    path = _db_path(data_dir)
    db = _read_db(path)
    item = _find_item(db, item_id)
    if item is None:
        raise BidNotFoundError("商品不存在")
    if not _is_visible(item, viewer_id):
        raise BidNotFoundError("商品不存在")
    bids = _bids_for_item(db, item_id)
    current = item.currentPriceCents if item.has_bids else item.startPriceCents
    response = BidListResponse(
        itemId=item.id,
        currentPriceCents=int(current),
        bidCount=len(bids),
        bids=[b.to_dict() for b in bids],
    )
    return response.to_dict()


def _error_result(exc: BidError) -> dict:
    """把业务异常转换为统一结果字典（含 HTTP 语义状态码）。"""
    body = exc.to_dict()
    body["status"] = exc.status
    return body


def _bid_attempt(
    item_id: str,
    bidder_id: str,
    amount_cents: int,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """出价核心逻辑：成功返回 201 结果，业务失败返回对应状态码结果（不抛异常）。"""
    try:
        item_id = validate_item_id(item_id)
        bidder_id = validate_bidder_id(bidder_id)
        amount = validate_amount_cents(amount_cents)
        current_now = resolve_now(now)
    except BidError as exc:
        return _error_result(exc)

    path = _db_path(data_dir)

    def mutate(db: dict) -> dict:
        idx = _item_index(db, item_id)
        if idx < 0:
            raise BidNotFoundError("商品不存在")
        item = Item.from_dict(db["items"][idx])

        # 卖家不能对自己的商品出价，优先于状态校验
        if item.sellerId == bidder_id:
            raise BidForbiddenError("卖家不能对自己的商品出价")

        if item.status not in BIDDABLE_STATUSES:
            raise BidConflictError("商品当前状态不可出价", code="ITEM_NOT_BIDDABLE")
        if is_ended(item, current_now):
            raise BidConflictError("商品竞价已结束", code="ITEM_NOT_BIDDABLE")

        minimum = item.minimum_acceptable_bid()
        if amount < minimum:
            raise BidConflictError(f"出价金额不足，最低需 {minimum} 分", code="BID_TOO_LOW")

        # 并发出价冲突：金额必须严格高于当前最高价（首次出价已由 minimum 覆盖）
        if item.has_bids and amount <= item.currentPriceCents:
            raise BidConflictError("出价金额未超过当前最高价", code="BID_CONFLICT")

        seq = _next_seq(db)
        bid = Bid(
            id=f"bid_{uuid.uuid4().hex[:12]}",
            itemId=item.id,
            bidderId=bidder_id,
            amountCents=amount,
            createdAt=current_now,
            seq=seq,
        )
        db["bids"].append(bid.to_dict())

        item.currentPriceCents = amount
        item.bidCount = item.bidCount + 1
        item.highestBidderId = bidder_id
        item.updatedAt = current_now
        db["items"][idx] = item.to_dict()

        response = BidCreateResponse(
            bid=bid.to_dict(),
            item=item.to_dict(),
            itemId=item.id,
            currentPriceCents=item.currentPriceCents,
            bidCount=item.bidCount,
            highestBidderId=item.highestBidderId,
        )
        body = response.to_dict()
        body["status"] = 201
        return body

    try:
        return _serialized_write(path, mutate)
    except BidError as exc:
        return _error_result(exc)


def place_bid(
    item_id: str,
    bidder_id: str,
    amount_cents: int,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """POST /api/items/{id}/bids：出价。

    校验顺序：参数合法性(400) → 商品存在(404) → 卖家自出价(403) →
    商品状态/是否到期(409) → 金额不足(409) → 并发出价冲突(409)。

    返回统一结果字典：成功含 status=201 与 bid/item 等字段；
    业务失败含 status=403/404/409/400 与 error/message 字段。
    """
    return _bid_attempt(item_id, bidder_id, amount_cents, data_dir=data_dir, now=now)


__all__ = [
    "Bid",
    "Item",
    "BidListResponse",
    "BidCreateResponse",
    "BidError",
    "BidValidationError",
    "BidForbiddenError",
    "BidConflictError",
    "BidNotFoundError",
    "list_bids",
    "place_bid",
    "resolve_now",
    "is_ended",
    "shared_write_lock",
    "read_db",
    "write_db",
    "serialized_write",
    "db_path",
]


# --------------------------------------------------------------------------
# 跨模块共享数据访问入口（供扫描/下单/支付/争议裁决/评价等模块复用同一写队列）
# --------------------------------------------------------------------------
def shared_write_lock() -> threading.RLock:
    """返回进程内唯一的串行写队列锁。"""
    return _WRITE_LOCK


def db_path(data_dir: str | None = None) -> str:
    """返回本地 JSON 数据文件路径。"""
    return _db_path(data_dir)


def read_db(path: str) -> dict:
    """读取数据文件（文件不存在返回空库，损坏则备份并抛错）。"""
    return _read_db(path)


def write_db(path: str, db: dict) -> None:
    """写临时文件 + 原子 rename 落盘。"""
    _write_db(path, db)


def serialized_write(path: str, mutator: Callable[[dict], Any]) -> Any:
    """在共享串行写队列中执行读-改-写。"""
    return _serialized_write(path, mutator)
