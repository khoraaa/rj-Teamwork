"""M5 拍卖延时与到期扫描：业务逻辑与 HTTP 分发。

核心能力：
  - extend_auction_if_needed：结束前 120 秒内（含边界）出价则 endTime 顺延 120 秒并记录 Extension；
  - scan_expired_auctions：管理员触发到期扫描，关闭到期商品并选出最高出价者；
  - list_extensions：返回某商品的延时记录；
  - handle_request：M5 唯一 HTTP 分发入口。
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from src.m5.models import (
    AuctionScan,
    Audit,
    Bid,
    ConflictError,
    Extension,
    ForbiddenError,
    Item,
    NotFoundError,
    ValidationError,
)

__all__ = [
    "list_extensions",
    "extend_auction_if_needed",
    "scan_expired_auctions",
    "handle_request",
]

DEFAULT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"
)
DB_FILENAME = "db.json"

EXTEND_WINDOW_SECONDS = 120
EXTEND_SECONDS = 120

_STATUS_CLOSED = "CLOSED"
_STATUS_BIDDING = "BIDDING"

# 进程内串行写队列：所有写操作（延时、扫描）统一经该锁串行执行，
# 保证“读-改-写”原子性，避免并发丢记录或重复中标。
# 说明：本模块不依赖任何外部共享存储模块（src.common 并不存在），
# 写队列与商品级锁全部在本模块内自洽实现。
#
# 锁层级（全局唯一顺序，禁止逆序获取，避免循环等待死锁）：
#   L1 = _WRITE_LOCK（全局写队列，最外层）
#   L2 = _item_lock(item_id)（商品级互斥锁，仅可在持有 L1 后获取）
# 所有写路径（extend_auction_if_needed / scan_expired_auctions）都必须
# 先获取 _WRITE_LOCK，再获取 _item_lock，且不得在持有 L2 时反向等待 L1。
_WRITE_LOCK = threading.RLock()

_ITEM_LOCKS: dict[str, threading.RLock] = {}
_ITEM_LOCKS_GUARD = threading.Lock()


def _item_lock(item_id: str) -> threading.RLock:
    """商品级互斥锁：按 itemId 分片，保证同一商品的读-改-写串行执行。"""
    key = str(item_id)
    with _ITEM_LOCKS_GUARD:
        lock = _ITEM_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ITEM_LOCKS[key] = lock
        return lock


# ---------------------------------------------------------------------------
# 时间与存储工具
# ---------------------------------------------------------------------------
def _resolve_data_dir(data_dir: str | None) -> str:
    if data_dir:
        return data_dir
    env_dir = os.environ.get("DATA_DIR")
    if env_dir:
        return env_dir
    return DEFAULT_DATA_DIR


def _db_path(data_dir: str | None) -> str:
    return os.path.join(_resolve_data_dir(data_dir), DB_FILENAME)


def _empty_db() -> dict:
    return {
        "meta": {},
        "users": [],
        "items": [],
        "bids": [],
        "extensions": [],
        "auctionScans": [],
        "audits": [],
        "orders": [],
        "reviews": [],
        "disputes": [],
    }


def _load_db(data_dir: str | None) -> dict:
    """读取本地 JSON 数据文件。

    区分两种失败：
      - 文件不存在：返回空库（首次写入场景，安全）；
      - 文件存在但无法解析（JSON 损坏 / 非对象 / 读取失败）：抛出
        ConflictError，绝不返回空库，避免后续 _save_db 用空库覆盖磁盘
        导致原有数据被清空。
    """
    path = _db_path(data_dir)
    if not os.path.exists(path):
        return _empty_db()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ConflictError(f"本地数据文件无法解析，已中止写入以避免数据丢失: {exc}")
    if not isinstance(raw, dict):
        raise ConflictError("本地数据文件格式非法（顶层不是对象），已中止写入以避免数据丢失")
    db = _empty_db()
    for key in db:
        value = raw.get(key)
        if key == "meta":
            db[key] = value if isinstance(value, dict) else {}
        else:
            db[key] = value if isinstance(value, list) else []
    return db


def _save_db(db: dict, data_dir: str | None) -> None:
    """写临时文件 + 原子 rename，避免半写文件导致数据丢失。"""
    path = _db_path(data_dir)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(db, handle, ensure_ascii=False, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


def _find_item(db: dict, item_id: str) -> dict | None:
    for item in db.get("items", []):
        if isinstance(item, dict) and str(item.get("id", "")) == str(item_id):
            return item
    return None


def _now_iso(now: str | None) -> str:
    if now:
        return str(now)
    env_now = os.environ.get("APP_NOW")
    if env_now:
        return str(env_now)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + "000Z"


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _format_time(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _highest_bid(db: dict, item_id: str) -> dict | None:
    """选出最高出价；金额相同则取更早提交的出价（先到先得）。"""
    best = None
    for bid in db.get("bids", []):
        if not isinstance(bid, dict):
            continue
        if str(bid.get("itemId", "")) != str(item_id):
            continue
        amount = int(bid.get("amountCents", 0) or 0)
        if best is None:
            best = bid
            continue
        best_amount = int(best.get("amountCents", 0) or 0)
        if amount > best_amount:
            best = bid
        elif amount == best_amount and str(bid.get("createdAt", "") or "") < str(
            best.get("createdAt", "") or ""
        ):
            best = bid
    return best


def _append_audit(
    db: dict,
    actor_id: str,
    action: str,
    target_type: str,
    target_id: str,
    detail: Any,
    now_text: str,
) -> None:
    audits = db.setdefault("audits", [])
    if not isinstance(audits, list):
        audits = []
        db["audits"] = audits
    audits.append(
        Audit(
            id=_new_id("aud"),
            actorId=str(actor_id or ""),
            action=action,
            targetType=target_type,
            targetId=str(target_id or ""),
            detail=detail,
            createdAt=now_text,
        ).to_dict()
    )


# ---------------------------------------------------------------------------
# 公开服务入口
# ---------------------------------------------------------------------------
def list_extensions(item_id: str, data_dir: str | None = None) -> dict:
    """返回商品延时记录 {itemId, extensions, total}，extensions 按 createdAt 升序。"""
    db = _load_db(data_dir)
    records = [
        ext for ext in db.get("extensions", [])
        if isinstance(ext, dict) and str(ext.get("itemId", "")) == str(item_id)
    ]
    records.sort(key=lambda e: str(e.get("createdAt", "") or ""))
    return {
        "itemId": str(item_id),
        "extensions": records,
        "total": len(records),
    }


def extend_auction_if_needed(
    item_id: str,
    bid_id: str,
    now: str | None = None,
    data_dir: str | None = None,
) -> dict:
    """结束前 120 秒内出价：endTime 顺延 120 秒并记录 Extension。

    返回结构：
      - {"extended": True, "extension": {...}, "itemId", "previousEndTime", "newEndTime"}
      - 未触发延时：{"extended": False, "extension": None, "itemId", "reason": ...}
    """
    # 锁顺序：先 L1(_WRITE_LOCK) 再 L2(_item_lock)，与 scan_expired_auctions 一致
    with _WRITE_LOCK:
        with _item_lock(str(item_id)):
            db = _load_db(data_dir)
            item = _find_item(db, str(item_id))
            if item is None:
                raise NotFoundError("商品不存在")

            now_text = _now_iso(now)
            now_dt = _parse_time(now_text)
            end_dt = _parse_time(item.get("endTime"))
            if now_dt is None or end_dt is None:
                return {
                    "extended": False,
                    "extension": None,
                    "itemId": str(item_id),
                    "reason": "INVALID_TIME",
                }

            # 仅在 [endTime - 120s, endTime) 窗口内触发延时（含下边界，与
            # design-m5.md design_notes 的“含边界”约定一致）；到达 endTime 视为已结束
            lower = end_dt - timedelta(seconds=EXTEND_WINDOW_SECONDS)
            if now_dt < lower or now_dt >= end_dt:
                return {
                    "extended": False,
                    "extension": None,
                    "itemId": str(item_id),
                    "reason": "OUT_OF_WINDOW",
                }

            previous = str(item.get("endTime") or "")
            new_end_dt = end_dt + timedelta(seconds=EXTEND_SECONDS)
            new_end = _format_time(new_end_dt)

            item["endTime"] = new_end
            item["updatedAt"] = now_text

            extension = Extension(
                id=_new_id("ext"),
                itemId=str(item_id),
                bidId=str(bid_id),
                previousEndTime=previous,
                newEndTime=new_end,
                extendedSeconds=EXTEND_SECONDS,
                createdAt=now_text,
            ).to_dict()
            extensions = db.setdefault("extensions", [])
            if not isinstance(extensions, list):
                extensions = []
                db["extensions"] = extensions
            extensions.append(extension)
            _append_audit(
                db,
                actor_id="system",
                action="AUCTION_EXTENDED",
                target_type="ITEM",
                target_id=str(item_id),
                detail={
                    "bidId": str(bid_id),
                    "previousEndTime": previous,
                    "newEndTime": new_end,
                    "extendedSeconds": EXTEND_SECONDS,
                },
                now_text=now_text,
            )
            _save_db(db, data_dir)
            return {
                "extended": True,
                "extension": extension,
                "itemId": str(item_id),
                "previousEndTime": previous,
                "newEndTime": new_end,
            }


def scan_expired_auctions(now: str | None = None, data_dir: str | None = None) -> dict:
    """到期扫描：关闭到期商品并选出最高出价者；已关闭商品重复扫描不改变结果。

    按商品逐个在独立事务内完成“判定到期 → 关闭 → 选最高出价者 → 落盘”，
    每个商品持有商品级互斥锁，与出价等写操作串行化。
    """
    now_text = _now_iso(now)
    now_dt = _parse_time(now_text)
    if now_dt is None:
        # 业务时间非法时显式报错，避免静默跳过所有到期判定
        raise ValidationError("now 不是合法的 ISO8601 时间", "now")

    with _WRITE_LOCK:
        db = _load_db(data_dir)
        item_ids = [
            str(item.get("id", ""))
            for item in db.get("items", [])
            if isinstance(item, dict)
        ]

    results: list[dict] = []
    closed_count = 0
    unchanged_count = 0
    scanned_count = 0

    for item_id in item_ids:
        # 锁顺序：先 L1(_WRITE_LOCK) 再 L2(_item_lock)，与 extend_auction_if_needed 一致
        with _WRITE_LOCK:
            with _item_lock(item_id):
                db = _load_db(data_dir)
                item = _find_item(db, item_id)
                if item is None:
                    continue
                scanned_count += 1
                status = str(item.get("status", "") or "")

                if status != _STATUS_BIDDING:
                    unchanged_count += 1
                    results.append({
                        "itemId": item_id,
                        "status": status,
                        "winnerId": item.get("winnerId"),
                        "winningBidId": item.get("winningBidId"),
                        "winningPriceCents": item.get("winningPriceCents"),
                        "changed": False,
                    })
                    continue

                end_dt = _parse_time(item.get("endTime"))
                if end_dt is None or now_dt < end_dt:
                    unchanged_count += 1
                    results.append({
                        "itemId": item_id,
                        "status": status,
                        "winnerId": item.get("winnerId"),
                        "winningBidId": item.get("winningBidId"),
                        "winningPriceCents": item.get("winningPriceCents"),
                        "changed": False,
                    })
                    continue

                winner = _highest_bid(db, item_id)
                winning_price = (
                    int(winner.get("amountCents", 0) or 0) if winner else None
                )
                item["status"] = _STATUS_CLOSED
                item["winnerId"] = str(winner.get("bidderId", "")) if winner else None
                item["winningBidId"] = str(winner.get("id", "")) if winner else None
                item["winningPriceCents"] = winning_price
                item["updatedAt"] = now_text
                closed_count += 1
                results.append({
                    "itemId": item_id,
                    "status": _STATUS_CLOSED,
                    "winnerId": item["winnerId"],
                    "winningBidId": item["winningBidId"],
                    "winningPriceCents": winning_price,
                    "changed": True,
                })
                _save_db(db, data_dir)

    with _WRITE_LOCK:
        db = _load_db(data_dir)
        scan = AuctionScan(
            id=_new_id("scan"),
            scannedAt=now_text,
            scannedCount=scanned_count,
            closedCount=closed_count,
            unchangedCount=unchanged_count,
            results=results,
        ).to_dict()
        scan["scanId"] = scan["id"]
        scans = db.setdefault("auctionScans", [])
        if not isinstance(scans, list):
            scans = []
            db["auctionScans"] = scans
        scans.append(scan)
        _append_audit(
            db,
            actor_id="admin",
            action="AUCTION_SCAN",
            target_type="AUCTION",
            target_id=str(scan["id"]),
            detail={
                "scannedCount": scanned_count,
                "closedCount": closed_count,
                "unchangedCount": unchanged_count,
            },
            now_text=now_text,
        )
        _save_db(db, data_dir)
        return scan


# ---------------------------------------------------------------------------
# HTTP 分发入口
# ---------------------------------------------------------------------------
def _session_user(session: dict | None) -> tuple[str | None, str | None]:
    if not isinstance(session, dict):
        return None, None
    user_id = session.get("userId") or session.get("id") or session.get("uid")
    role = session.get("role")
    return user_id, role


def _is_admin(session: dict | None) -> bool:
    _, role = _session_user(session)
    return str(role or "").upper() == "ADMIN"


def handle_request(
    method: str,
    path: str,
    query: dict | None = None,
    body: dict | None = None,
    session: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """M5 唯一 HTTP 分发入口，返回 (status_code, body_dict)。"""
    method = (method or "GET").upper()
    path = path or "/"

    m = re.match(r"^/api/items/([^/]+)/extensions$", path)
    if method == "GET" and m:
        if session is None:
            return 401, {"error": "UNAUTHORIZED", "message": "未登录"}
        try:
            return 200, list_extensions(m.group(1), data_dir=data_dir)
        except NotFoundError as exc:
            return 404, {"error": "NOT_FOUND", "message": exc.message}
        except ConflictError as exc:
            return 409, {"error": "CONFLICT", "message": exc.message}

    if method == "POST" and path == "/api/admin/auctions/scan":
        if session is None:
            return 401, {"error": "UNAUTHORIZED", "message": "未登录"}
        if not _is_admin(session):
            return 403, {"error": "FORBIDDEN", "message": "仅管理员可触发扫描"}
        try:
            return 200, scan_expired_auctions(now=now, data_dir=data_dir)
        except NotFoundError as exc:
            return 404, {"error": "NOT_FOUND", "message": exc.message}
        except ConflictError as exc:
            return 409, {"error": "CONFLICT", "message": exc.message}
        except ValidationError as exc:
            return 400, {"error": "VALIDATION_ERROR", "message": exc.message}

    return 404, {"error": "NOT_FOUND", "message": "接口不存在"}
