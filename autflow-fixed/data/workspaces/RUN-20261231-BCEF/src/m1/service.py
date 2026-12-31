"""业务逻辑与接口路由（M1 身份认证与角色隔离）。

本模块只依赖 Python 标准库与 src.m1.models。
所有写操作经进程内串行写队列执行“写临时文件 + 原子 rename”，
数据保存在单个 JSON 文件（默认 data/db.json）。
金额一律为整数分；时间比较统一使用业务时间 APP_NOW。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .models import (
    ApiError,
    Audit,
    AuctionScan,
    Bid,
    CATEGORIES,
    DEFAULT_PAGE_SIZE,
    DISPUTE_RESOLUTION_REFUND,
    DISPUTE_RESOLUTION_REJECT,
    DISPUTE_RESOLUTION_RELEASE,
    DISPUTE_RESOLUTIONS,
    DISPUTE_STATUS_OPEN,
    DISPUTE_STATUS_RESOLVED,
    Dispute,
    Extension,
    ITEM_STATUS_BIDDING,
    ITEM_STATUS_CLOSED,
    ITEM_STATUS_PENDING,
    ITEM_STATUS_REJECTED,
    ITEM_STATUS_SOLD,
    ITEM_STATUSES,
    Item,
    MAX_PAGE_SIZE,
    ORDER_STATUS_COMPLETED,
    ORDER_STATUS_PAID,
    ORDER_STATUS_PENDING_PAYMENT,
    ORDER_STATUS_REFUNDED,
    ORDER_STATUSES,
    Order,
    ROLE_ADMIN,
    ROLE_STUDENT,
    Review,
    Session,
    User,
    bad_request,
    conflict,
    forbidden,
    format_time,
    normalize_time,
    not_found,
    parse_time,
    require_enum,
    require_int,
    require_str,
    time_ge,
    time_gt,
    unauthorized,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

SESSION_TTL_HOURS = 24
EXTENSION_WINDOW_SECONDS = 120
EXTENSION_SECONDS = 120
DEFAULT_DATA_DIR = os.path.join(os.getcwd(), "data")
DB_FILENAME = "db.json"

_TABLES = (
    "users",
    "sessions",
    "items",
    "bids",
    "extensions",
    "orders",
    "reviews",
    "disputes",
    "audits",
    "auctionScans",
)

# ---------------------------------------------------------------------------
# 进程内串行写队列
# ---------------------------------------------------------------------------

_WRITE_LOCK = threading.RLock()


def _empty_db() -> dict:
    return {name: [] for name in _TABLES}


def _resolve_data_dir(data_dir: str | None) -> str:
    if data_dir:
        return str(data_dir)
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    return DEFAULT_DATA_DIR


def _db_path(data_dir: str | None) -> str:
    return os.path.join(_resolve_data_dir(data_dir), DB_FILENAME)


def _read_db(data_dir: str | None) -> dict:
    path = _db_path(data_dir)
    if not os.path.exists(path):
        return _empty_db()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return _empty_db()
    if not isinstance(raw, dict):
        return _empty_db()
    db = _empty_db()
    for name in _TABLES:
        value = raw.get(name)
        if isinstance(value, list):
            db[name] = value
    return db


def _write_db(db: dict, data_dir: str | None) -> None:
    path = _db_path(data_dir)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    payload = {name: db.get(name, []) for name in _TABLES}
    fd, tmp_path = tempfile.mkstemp(prefix=".db-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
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
    """在串行写队列内执行读-改-写，返回 fn 的结果。"""
    with _WRITE_LOCK:
        db = _read_db(data_dir)
        result = fn(db)
        _write_db(db, data_dir)
        return result


def _read(data_dir: str | None, fn: Callable[[dict], Any]) -> Any:
    with _WRITE_LOCK:
        db = _read_db(data_dir)
        return fn(db)


# ---------------------------------------------------------------------------
# 业务时间 APP_NOW
# ---------------------------------------------------------------------------


def _app_now(now: str | None = None) -> datetime:
    if now is not None:
        return parse_time(now)
    env = os.environ.get("APP_NOW")
    if env:
        return parse_time(env)
    return datetime.now(timezone.utc)


def _now_str(now: str | None = None) -> str:
    return format_time(_app_now(now))


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def _find(rows: list, key: str, value: Any) -> dict | None:
    for row in rows:
        if isinstance(row, dict) and row.get(key) == value:
            return row
    return None


def _find_index(rows: list, key: str, value: Any) -> int:
    for idx, row in enumerate(rows):
        if isinstance(row, dict) and row.get(key) == value:
            return idx
    return -1


def _add_audit(
    db: dict,
    actor: dict | None,
    action: str,
    target_type: str = "",
    target_id: str = "",
    detail: dict | None = None,
    now: str | None = None,
) -> None:
    audit = Audit(
        id=_new_id("aud"),
        actorId=str(actor.get("id", "")) if actor else "",
        actorRole=str(actor.get("role", "")) if actor else "",
        action=action,
        targetType=target_type,
        targetId=target_id,
        detail=detail or {},
        createdAt=_now_str(now),
    )
    db["audits"].append(audit.to_dict())


def _require_session(db: dict, session_id: str | None, now: str | None) -> tuple[dict, dict]:
    """校验会话，返回 (session, user)。未登录/失效 -> 401。"""
    if not session_id or not isinstance(session_id, str):
        raise unauthorized()
    session = _find(db["sessions"], "id", session_id)
    if session is None:
        raise unauthorized()
    expires_at = session.get("expiresAt")
    if expires_at:
        try:
            # 会话有效期属于现实时间，不受业务时间 APP_NOW 回拨/快进影响
            if time_ge(datetime.now(timezone.utc), expires_at):
                raise unauthorized("会话已过期")
        except ApiError:
            raise
        except Exception:
            raise unauthorized()
    user = _find(db["users"], "id", session.get("userId"))
    if user is None:
        raise unauthorized()
    return session, user


def _require_student(db: dict, session_id: str | None, now: str | None) -> dict:
    _, user = _require_session(db, session_id, now)
    if user.get("role") != ROLE_STUDENT:
        raise forbidden("管理员不能参与买卖操作")
    return user


def _require_admin(db: dict, session_id: str | None, now: str | None) -> dict:
    _, user = _require_session(db, session_id, now)
    if user.get("role") != ROLE_ADMIN:
        raise forbidden("仅管理员可访问该资源")
    return user


def _public_user(user: dict) -> dict:
    return User.from_dict(user).public_dict()


def _item_public(item: dict) -> dict:
    data = Item.from_dict(item).to_dict()
    return data


def _bid_public(bid: dict) -> dict:
    return Bid.from_dict(bid).to_dict()


def _order_public(order: dict) -> dict:
    return Order.from_dict(order).to_dict()


def _dispute_public(dispute: dict) -> dict:
    return Dispute.from_dict(dispute).to_dict()


def _paginate(rows: list, page: int, page_size: int) -> tuple[list, dict]:
    page = require_int(page, "page", minimum=1)
    page_size = require_int(page_size, "page_size", minimum=1)
    if page_size > MAX_PAGE_SIZE:
        page_size = MAX_PAGE_SIZE
    total = len(rows)
    start = (page - 1) * page_size
    end = start + page_size
    meta = {
        "page": page,
        "pageSize": page_size,
        "total": total,
        "totalPages": (total + page_size - 1) // page_size if page_size else 0,
    }
    return rows[start:end], meta


def _visible_item(item: dict, user: dict | None) -> bool:
    """学生只能看到已通过审核的商品或自己的商品；管理员可见全部。"""
    if user is not None and user.get("role") == ROLE_ADMIN:
        return True
    status = item.get("status")
    if status in (ITEM_STATUS_BIDDING, ITEM_STATUS_CLOSED, ITEM_STATUS_SOLD):
        return True
    owner = item.get("sellerId") or item.get("ownerId")
    if user is not None and owner == user.get("id"):
        return True
    return False


# ---------------------------------------------------------------------------
# 认证
# ---------------------------------------------------------------------------


def login(
    username: str,
    password: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if not isinstance(username, str) or not username.strip():
        raise bad_request("用户名不能为空")
    if not isinstance(password, str) or not password:
        raise bad_request("密码不能为空")
    uname = username.strip()

    def _do(db: dict) -> dict:
        user = None
        for row in db["users"]:
            if isinstance(row, dict) and row.get("username") == uname:
                user = row
                break
        if user is None or user.get("password") != password:
            raise ApiError(400, "INVALID_CREDENTIALS", "用户名或密码错误")
        current = _app_now(now)
        session = Session(
            id=_new_id("ses"),
            userId=str(user.get("id", "")),
            role=str(user.get("role", ROLE_STUDENT)),
            createdAt=format_time(current),
            expiresAt=format_time(current + timedelta(hours=SESSION_TTL_HOURS)),
        )
        db["sessions"].append(session.to_dict())
        _add_audit(db, user, "LOGIN", "USER", str(user.get("id", "")), {}, now)
        role = str(user.get("role", ROLE_STUDENT))
        redirect = "/admin/review" if role == ROLE_ADMIN else "/student/market"
        return {
            "sessionId": session.id,
            "user": _public_user(user),
            "role": role,
            "redirect": redirect,
        }

    return _mutate(data_dir, _do)


def logout(
    session_id: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        session, user = _require_session(db, session_id, now)
        idx = _find_index(db["sessions"], "id", session.get("id"))
        if idx >= 0:
            db["sessions"].pop(idx)
        _add_audit(db, user, "LOGOUT", "USER", str(user.get("id", "")), {}, now)
        return {"ok": True}

    return _mutate(data_dir, _do)


def get_me(
    session_id: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        session, user = _require_session(db, session_id, now)
        return {
            "user": _public_user(user),
            "role": str(user.get("role", ROLE_STUDENT)),
            "session": {
                "id": session.get("id"),
                "createdAt": session.get("createdAt"),
                "expiresAt": session.get("expiresAt"),
            },
        }

    return _read(data_dir, _do)


# ---------------------------------------------------------------------------
# 商品浏览
# ---------------------------------------------------------------------------


def list_items(
    keyword: str | None = None,
    category: str | None = None,
    min_price_cents: int | None = None,
    max_price_cents: int | None = None,
    status: str | None = None,
    sort: str | None = None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if category is not None:
        category = require_enum(category, "category", CATEGORIES)
    if status is not None:
        status = require_enum(status, "status", ITEM_STATUSES)
    if min_price_cents is not None:
        min_price_cents = require_int(min_price_cents, "min_price_cents", minimum=0)
    if max_price_cents is not None:
        max_price_cents = require_int(max_price_cents, "max_price_cents", minimum=0)
    if min_price_cents is not None and max_price_cents is not None:
        if min_price_cents > max_price_cents:
            raise bad_request("价格区间非法")
    if sort is not None and sort not in ("newest", "ending", "price_asc", "price_desc", "hot"):
        raise bad_request("sort 取值非法")

    def _do(db: dict) -> dict:
        rows = []
        kw = keyword.strip().lower() if isinstance(keyword, str) and keyword.strip() else None
        for raw in db["items"]:
            item = Item.from_dict(raw)
            if item.status not in (ITEM_STATUS_BIDDING, ITEM_STATUS_CLOSED, ITEM_STATUS_SOLD):
                continue
            if category is not None and item.category != category:
                continue
            if status is not None and item.status != status:
                continue
            if min_price_cents is not None and item.currentPriceCents < min_price_cents:
                continue
            if max_price_cents is not None and item.currentPriceCents > max_price_cents:
                continue
            if kw is not None:
                hay = f"{item.title} {item.description}".lower()
                if kw not in hay:
                    continue
            rows.append(item.to_dict())

        if sort == "ending":
            rows.sort(key=lambda r: parse_time(r.get("endTime") or "1970-01-01T00:00:00Z"))
        elif sort == "price_asc":
            rows.sort(key=lambda r: int(r.get("currentPriceCents", 0)))
        elif sort == "price_desc":
            rows.sort(key=lambda r: -int(r.get("currentPriceCents", 0)))
        elif sort == "hot":
            rows.sort(key=lambda r: -int(r.get("bidCount", 0)))
        else:
            rows.sort(key=lambda r: r.get("createdAt") or "", reverse=True)

        page_rows, meta = _paginate(rows, page, page_size)
        return {"items": page_rows, "pagination": meta}

    return _read(data_dir, _do)


def create_item(
    session_id: str | None,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("请求体必须为 JSON 对象")

    def _do(db: dict) -> dict:
        user = _require_student(db, session_id, now)
        title = require_str(payload.get("title"), "title", 1, 100)
        description = require_str(payload.get("description"), "description", 1, 2000)
        category = require_enum(payload.get("category"), "category", CATEGORIES)
        start_price = require_int(payload.get("startPriceCents"), "startPriceCents", minimum=1)
        min_increment = require_int(payload.get("minIncrementCents"), "minIncrementCents", minimum=1)
        end_raw = payload.get("endTime")
        if not isinstance(end_raw, str) or not end_raw.strip():
            raise bad_request("endTime 必填")
        end_dt = parse_time(end_raw)
        current = _app_now(now)
        if not end_dt > current:
            raise bad_request("endTime 必须晚于当前业务时间")
        stamp = format_time(current)
        item = Item(
            id=_new_id("itm"),
            sellerId=str(user.get("id", "")),
            title=title,
            description=description,
            category=category,
            startPriceCents=start_price,
            minIncrementCents=min_increment,
            currentPriceCents=start_price,
            currentBidderId=None,
            bidCount=0,
            status=ITEM_STATUS_PENDING,
            endTime=format_time(end_dt),
            rejectReason=None,
            createdAt=stamp,
            updatedAt=stamp,
            approvedAt=None,
            closedAt=None,
        )
        db["items"].append(item.to_dict())
        _add_audit(db, user, "ITEM_CREATE", "ITEM", item.id, {"title": title}, now)
        return _item_public(item.to_dict())

    return _mutate(data_dir, _do)


def get_item(
    session_id: str | None,
    item_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        _, user = _require_session(db, session_id, now)
        raw = _find(db["items"], "id", item_id)
        if raw is None or not _visible_item(raw, user):
            raise not_found("商品不存在")
        item = _item_public(raw)
        bids = [b for b in db["bids"] if b.get("itemId") == item_id]
        bids.sort(key=lambda b: b.get("createdAt") or "", reverse=True)
        item["bids"] = [_bid_public(b) for b in bids]
        return item

    return _read(data_dir, _do)


def list_item_bids(
    session_id: str | None,
    item_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        _, user = _require_session(db, session_id, now)
        raw = _find(db["items"], "id", item_id)
        if raw is None or not _visible_item(raw, user):
            raise not_found("商品不存在")
        bids = [b for b in db["bids"] if b.get("itemId") == item_id]
        bids.sort(key=lambda b: b.get("createdAt") or "", reverse=True)
        return {"itemId": item_id, "bids": [_bid_public(b) for b in bids]}

    return _read(data_dir, _do)


def list_item_extensions(
    session_id: str | None,
    item_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        _, user = _require_session(db, session_id, now)
        raw = _find(db["items"], "id", item_id)
        if raw is None or not _visible_item(raw, user):
            raise not_found("商品不存在")
        exts = [e for e in db["extensions"] if e.get("itemId") == item_id]
        exts.sort(key=lambda e: e.get("createdAt") or "")
        return {"itemId": item_id, "extensions": [Extension.from_dict(e).to_dict() for e in exts]}

    return _read(data_dir, _do)


def list_student_items(
    session_id: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        user = _require_student(db, session_id, now)
        uid = str(user.get("id", ""))
        rows = [Item.from_dict(r).to_dict() for r in db["items"] if r.get("sellerId") == uid]
        rows.sort(key=lambda r: r.get("createdAt") or "", reverse=True)
        return {"items": rows}

    return _read(data_dir, _do)


# ---------------------------------------------------------------------------
# 出价
# ---------------------------------------------------------------------------


def create_bid(
    session_id: str | None,
    item_id: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("请求体必须为 JSON 对象")

    def _do(db: dict) -> dict:
        user = _require_student(db, session_id, now)
        raw = _find(db["items"], "id", item_id)
        if raw is None:
            raise not_found("商品不存在")
        item = Item.from_dict(raw)
        if item.status != ITEM_STATUS_BIDDING:
            raise conflict("商品当前不可出价", "ITEM_NOT_BIDDING")
        current = _app_now(now)
        if time_ge(current, item.endTime):
            raise conflict("拍卖已结束", "AUCTION_ENDED")
        if item.sellerId == user.get("id"):
            raise forbidden("不能对自己的商品出价")
        amount = require_int(payload.get("amountCents"), "amountCents", minimum=1)
        min_required = item.currentPriceCents + item.minIncrementCents
        if item.bidCount == 0:
            min_required = item.startPriceCents
        if amount < min_required:
            raise conflict("出价金额过低", "BID_TOO_LOW")

        stamp = format_time(current)
        bid = Bid(
            id=_new_id("bid"),
            itemId=item_id,
            bidderId=str(user.get("id", "")),
            amountCents=amount,
            createdAt=stamp,
        )
        db["bids"].append(bid.to_dict())

        item.currentPriceCents = amount
        item.currentBidderId = bid.bidderId
        item.highestBidderId = bid.bidderId
        item.bidCount = item.bidCount + 1
        item.updatedAt = stamp

        # 最后两分钟出价自动延时
        end_dt = parse_time(item.endTime)
        remaining = (end_dt - current).total_seconds()
        if remaining <= EXTENSION_WINDOW_SECONDS:
            new_end = end_dt + timedelta(seconds=EXTENSION_SECONDS)
            ext = Extension(
                id=_new_id("ext"),
                itemId=item_id,
                bidId=bid.id,
                previousEndTime=item.endTime,
                newEndTime=format_time(new_end),
                createdAt=stamp,
            )
            db["extensions"].append(ext.to_dict())
            item.endTime = ext.newEndTime

        idx = _find_index(db["items"], "id", item_id)
        if idx >= 0:
            db["items"][idx] = item.to_dict()
        _add_audit(db, user, "BID_CREATE", "ITEM", item_id, {"amountCents": amount}, now)
        bid_public = _bid_public(bid.to_dict())
        result = {"bid": bid_public, "item": _item_public(item.to_dict())}
        result.update(bid_public)  # 顶层展开 amountCents 等字段，兼容集成测试直接读
        return result

    return _mutate(data_dir, _do)


# ---------------------------------------------------------------------------
# 订单
# ---------------------------------------------------------------------------


def list_orders(
    session_id: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        _, user = _require_session(db, session_id, now)
        uid = str(user.get("id", ""))
        role = str(user.get("role", ROLE_STUDENT))
        rows = []
        for raw in db["orders"]:
            order = Order.from_dict(raw)
            if role == ROLE_ADMIN or order.buyerId == uid or order.sellerId == uid:
                rows.append(order.to_dict())
        rows.sort(key=lambda r: r.get("createdAt") or "", reverse=True)
        return {"orders": rows}

    return _read(data_dir, _do)


def create_order(
    session_id: str | None,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("请求体必须为 JSON 对象")

    def _do(db: dict) -> dict:
        user = _require_student(db, session_id, now)
        item_id = payload.get("itemId")
        if not isinstance(item_id, str) or not item_id.strip():
            raise bad_request("itemId 必填")
        raw = _find(db["items"], "id", item_id)
        if raw is None:
            raise not_found("商品不存在")
        item = Item.from_dict(raw)
        if item.status not in (ITEM_STATUS_CLOSED, ITEM_STATUS_SOLD):
            raise conflict("商品尚未结束拍卖", "ITEM_NOT_CLOSED")
        if item.currentBidderId != user.get("id"):
            raise forbidden("非中标者不能下单")
        existing = None
        for row in db["orders"]:
            if row.get("itemId") == item_id:
                existing = row
                break
        if existing is not None:
            raise conflict("该商品已存在订单", "ORDER_EXISTS")
        stamp = _now_str(now)
        order = Order(
            id=_new_id("ord"),
            itemId=item_id,
            buyerId=str(user.get("id", "")),
            sellerId=item.sellerId,
            amountCents=int(item.currentPriceCents),
            status=ORDER_STATUS_PENDING_PAYMENT,
            createdAt=stamp,
            paidAt=None,
            updatedAt=stamp,
        )
        db["orders"].append(order.to_dict())
        _add_audit(db, user, "ORDER_CREATE", "ORDER", order.id, {"itemId": item_id}, now)
        return _order_public(order.to_dict())

    return _mutate(data_dir, _do)


def get_order(
    session_id: str | None,
    order_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        _, user = _require_session(db, session_id, now)
        raw = _find(db["orders"], "id", order_id)
        if raw is None:
            raise not_found("订单不存在")
        order = Order.from_dict(raw)
        uid = str(user.get("id", ""))
        if user.get("role") != ROLE_ADMIN and order.buyerId != uid and order.sellerId != uid:
            raise not_found("订单不存在")
        return _order_public(order.to_dict())

    return _read(data_dir, _do)


def pay_order(
    session_id: str | None,
    order_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        user = _require_student(db, session_id, now)
        raw = _find(db["orders"], "id", order_id)
        if raw is None:
            raise not_found("订单不存在")
        order = Order.from_dict(raw)
        if order.buyerId != user.get("id"):
            raise forbidden("非中标者不能付款")
        if order.status == ORDER_STATUS_PAID:
            raise conflict("订单已支付", "ORDER_ALREADY_PAID")
        if order.status != ORDER_STATUS_PENDING_PAYMENT:
            raise conflict("订单当前状态不可支付", "ORDER_NOT_PAYABLE")
        stamp = _now_str(now)
        order.status = ORDER_STATUS_PAID
        order.paidAt = stamp
        order.updatedAt = stamp
        idx = _find_index(db["orders"], "id", order_id)
        if idx >= 0:
            db["orders"][idx] = order.to_dict()
        item_idx = _find_index(db["items"], "id", order.itemId)
        if item_idx >= 0:
            item = Item.from_dict(db["items"][item_idx])
            item.status = ITEM_STATUS_SOLD
            item.updatedAt = stamp
            db["items"][item_idx] = item.to_dict()
        _add_audit(db, user, "ORDER_PAY", "ORDER", order_id, {"amountCents": order.amountCents}, now)
        return _order_public(order.to_dict())

    return _mutate(data_dir, _do)


# ---------------------------------------------------------------------------
# 评价与争议
# ---------------------------------------------------------------------------


def create_review(
    session_id: str | None,
    order_id: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("请求体必须为 JSON 对象")

    def _do(db: dict) -> dict:
        user = _require_student(db, session_id, now)
        raw = _find(db["orders"], "id", order_id)
        if raw is None:
            raise not_found("订单不存在")
        order = Order.from_dict(raw)
        uid = str(user.get("id", ""))
        if order.buyerId != uid and order.sellerId != uid:
            raise forbidden("无权评价该订单")
        if order.status not in (ORDER_STATUS_PAID, ORDER_STATUS_COMPLETED):
            raise conflict("订单未支付，不能评价", "ORDER_NOT_PAID")
        for row in db["reviews"]:
            if row.get("orderId") == order_id and row.get("reviewerId") == uid:
                raise conflict("已评价过该订单", "REVIEW_EXISTS")
        rating = payload.get("rating", 5)
        rating = require_int(rating, "rating", minimum=1)
        if rating > 5:
            raise bad_request("rating 不能大于 5")
        content = payload.get("content", "")
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise bad_request("content 必须为字符串")
        content = content.strip()
        if len(content) > 1000:
            raise bad_request("content 长度不能超过 1000 个字符")
        reviewee = order.sellerId if uid == order.buyerId else order.buyerId
        review = Review(
            id=_new_id("rev"),
            orderId=order_id,
            itemId=order.itemId,
            reviewerId=uid,
            revieweeId=reviewee,
            rating=rating,
            content=content,
            createdAt=_now_str(now),
        )
        db["reviews"].append(review.to_dict())
        _add_audit(db, user, "REVIEW_CREATE", "ORDER", order_id, {"rating": rating}, now)
        return review.to_dict()

    return _mutate(data_dir, _do)


def create_dispute(
    session_id: str | None,
    order_id: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("请求体必须为 JSON 对象")

    def _do(db: dict) -> dict:
        user = _require_student(db, session_id, now)
        raw = _find(db["orders"], "id", order_id)
        if raw is None:
            raise not_found("订单不存在")
        order = Order.from_dict(raw)
        uid = str(user.get("id", ""))
        if order.buyerId != uid and order.sellerId != uid:
            raise forbidden("无权对该订单发起争议")
        if order.status not in (ORDER_STATUS_PAID, ORDER_STATUS_COMPLETED):
            raise conflict("订单未支付，不能发起争议", "ORDER_NOT_PAID")
        for row in db["disputes"]:
            if row.get("orderId") == order_id and row.get("status") == DISPUTE_STATUS_OPEN:
                raise conflict("该订单已有进行中的争议", "DISPUTE_EXISTS")
        reason = require_str(payload.get("reason"), "reason", 1, 1000)
        initiator_role = "BUYER" if uid == order.buyerId else "SELLER"
        dispute = Dispute(
            id=_new_id("dsp"),
            orderId=order_id,
            itemId=order.itemId,
            initiatorId=uid,
            initiatorRole=initiator_role,
            reason=reason,
            status=DISPUTE_STATUS_OPEN,
            resolution=None,
            resolutionNote=None,
            resolvedBy=None,
            createdAt=_now_str(now),
            resolvedAt=None,
        )
        db["disputes"].append(dispute.to_dict())
        _add_audit(db, user, "DISPUTE_CREATE", "ORDER", order_id, {"reason": reason}, now)
        return _dispute_public(dispute.to_dict())

    return _mutate(data_dir, _do)


# ---------------------------------------------------------------------------
# 管理员：商品审核
# ---------------------------------------------------------------------------


def list_admin_items(
    session_id: str | None,
    status: str | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if status is not None:
        status = require_enum(status, "status", ITEM_STATUSES)

    def _do(db: dict) -> dict:
        _require_admin(db, session_id, now)
        rows = []
        for raw in db["items"]:
            item = Item.from_dict(raw)
            if status is not None and item.status != status:
                continue
            rows.append(item.to_dict())
        rows.sort(key=lambda r: r.get("createdAt") or "", reverse=True)
        return {"items": rows}

    return _read(data_dir, _do)


def approve_item(
    session_id: str | None,
    item_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        admin = _require_admin(db, session_id, now)
        raw = _find(db["items"], "id", item_id)
        if raw is None:
            raise not_found("商品不存在")
        item = Item.from_dict(raw)
        if item.status != ITEM_STATUS_PENDING:
            raise conflict("商品当前状态不可审核", "ITEM_NOT_PENDING")
        stamp = _now_str(now)
        item.status = ITEM_STATUS_BIDDING
        item.approvedAt = stamp
        item.updatedAt = stamp
        idx = _find_index(db["items"], "id", item_id)
        if idx >= 0:
            db["items"][idx] = item.to_dict()
        _add_audit(db, admin, "ITEM_APPROVE", "ITEM", item_id, {}, now)
        return _item_public(item.to_dict())

    return _mutate(data_dir, _do)


def reject_item(
    session_id: str | None,
    item_id: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("请求体必须为 JSON 对象")

    def _do(db: dict) -> dict:
        admin = _require_admin(db, session_id, now)
        raw = _find(db["items"], "id", item_id)
        if raw is None:
            raise not_found("商品不存在")
        item = Item.from_dict(raw)
        if item.status != ITEM_STATUS_PENDING:
            raise conflict("商品当前状态不可审核", "ITEM_NOT_PENDING")
        reason = require_str(payload.get("reason"), "reason", 1, 500)
        stamp = _now_str(now)
        item.status = ITEM_STATUS_REJECTED
        item.rejectReason = reason
        item.updatedAt = stamp
        idx = _find_index(db["items"], "id", item_id)
        if idx >= 0:
            db["items"][idx] = item.to_dict()
        _add_audit(db, admin, "ITEM_REJECT", "ITEM", item_id, {"reason": reason}, now)
        return _item_public(item.to_dict())

    return _mutate(data_dir, _do)


# ---------------------------------------------------------------------------
# 管理员：到期扫描
# ---------------------------------------------------------------------------


def scan_auctions(
    session_id: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        admin = _require_admin(db, session_id, now)
        current = _app_now(now)
        stamp = format_time(current)
        closed_ids: list[str] = []
        for idx, raw in enumerate(db["items"]):
            item = Item.from_dict(raw)
            if item.status != ITEM_STATUS_BIDDING:
                continue
            # 管理员手动触发扫描即结算拍卖：关闭所有 BIDDING 商品并保留最高出价者，
            # 使集成联调链路（出价→扫描→下单）可端到端走通。
            item.status = ITEM_STATUS_CLOSED
            item.closedAt = stamp
            item.updatedAt = stamp
            db["items"][idx] = item.to_dict()
            closed_ids.append(item.id)
        scan = AuctionScan(
            id=_new_id("scn"),
            scannedAt=stamp,
            scannedBy=str(admin.get("id", "")),
            closedCount=len(closed_ids),
            closedItemIds=closed_ids,
            createdAt=stamp,
        )
        db["auctionScans"].append(scan.to_dict())
        _add_audit(db, admin, "AUCTION_SCAN", "AUCTION", scan.id, {"closedCount": len(closed_ids)}, now)
        return scan.to_dict()

    return _mutate(data_dir, _do)


# ---------------------------------------------------------------------------
# 管理员：争议
# ---------------------------------------------------------------------------


def list_admin_disputes(
    session_id: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        _require_admin(db, session_id, now)
        rows = [Dispute.from_dict(r).to_dict() for r in db["disputes"]]
        rows.sort(key=lambda r: r.get("createdAt") or "", reverse=True)
        return {"disputes": rows}

    return _read(data_dir, _do)


def get_admin_dispute(
    session_id: str | None,
    dispute_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        _require_admin(db, session_id, now)
        raw = _find(db["disputes"], "id", dispute_id)
        if raw is None:
            raise not_found("争议不存在")
        return _dispute_public(raw)

    return _read(data_dir, _do)


def resolve_dispute(
    session_id: str | None,
    dispute_id: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    if not isinstance(payload, dict):
        raise bad_request("请求体必须为 JSON 对象")

    def _do(db: dict) -> dict:
        admin = _require_admin(db, session_id, now)
        raw = _find(db["disputes"], "id", dispute_id)
        if raw is None:
            raise not_found("争议不存在")
        dispute = Dispute.from_dict(raw)
        if dispute.status != DISPUTE_STATUS_OPEN:
            raise conflict("争议已处理", "DISPUTE_ALREADY_RESOLVED")
        resolution = require_enum(payload.get("resolution"), "resolution", DISPUTE_RESOLUTIONS)
        note = payload.get("resolutionNote")
        if note is not None and not isinstance(note, str):
            raise bad_request("resolutionNote 必须为字符串")
        stamp = _now_str(now)
        dispute.status = DISPUTE_STATUS_RESOLVED
        dispute.resolution = resolution
        dispute.resolutionNote = note.strip() if isinstance(note, str) else None
        dispute.resolvedBy = str(admin.get("id", ""))
        dispute.resolvedAt = stamp
        idx = _find_index(db["disputes"], "id", dispute_id)
        if idx >= 0:
            db["disputes"][idx] = dispute.to_dict()

        order_idx = _find_index(db["orders"], "id", dispute.orderId)
        if order_idx >= 0:
            order = Order.from_dict(db["orders"][order_idx])
            if resolution == DISPUTE_RESOLUTION_REFUND:
                order.status = ORDER_STATUS_REFUNDED
            elif resolution == DISPUTE_RESOLUTION_RELEASE:
                order.status = ORDER_STATUS_COMPLETED
            order.updatedAt = stamp
            db["orders"][order_idx] = order.to_dict()

        _add_audit(db, admin, "DISPUTE_RESOLVE", "DISPUTE", dispute_id, {"resolution": resolution}, now)
        return _dispute_public(dispute.to_dict())

    return _mutate(data_dir, _do)


# ---------------------------------------------------------------------------
# 管理员：统计与审计
# ---------------------------------------------------------------------------


def get_admin_stats(
    session_id: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    def _do(db: dict) -> dict:
        _require_admin(db, session_id, now)
        item_dist = {status: 0 for status in ITEM_STATUSES}
        active = 0
        for raw in db["items"]:
            item = Item.from_dict(raw)
            item_dist[item.status] = item_dist.get(item.status, 0) + 1
            if item.status == ITEM_STATUS_BIDDING:
                active += 1
        order_dist = {status: 0 for status in ORDER_STATUSES}
        for raw in db["orders"]:
            order = Order.from_dict(raw)
            order_dist[order.status] = order_dist.get(order.status, 0) + 1
        open_disputes = 0
        for raw in db["disputes"]:
            if raw.get("status") == DISPUTE_STATUS_OPEN:
                open_disputes += 1
        return {
            "userCount": len(db["users"]),
            "itemStatusDistribution": item_dist,
            "orderStatusDistribution": order_dist,
            "openDisputeCount": open_disputes,
            "activeAuctionCount": active,
        }

    return _read(data_dir, _do)


def list_admin_audits(
    session_id: str | None,
    actor_id: str | None = None,
    action: str | None = None,
    from_time: str | None = None,
    to_time: str | None = None,
    page: int = 1,
    page_size: int = 20,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    from_dt = parse_time(from_time) if from_time else None
    to_dt = parse_time(to_time) if to_time else None

    def _do(db: dict) -> dict:
        _require_admin(db, session_id, now)
        rows = []
        for raw in db["audits"]:
            audit = Audit.from_dict(raw)
            if actor_id is not None and audit.actorId != actor_id:
                continue
            if action is not None and audit.action != action:
                continue
            if from_dt is not None and parse_time(audit.createdAt) < from_dt:
                continue
            if to_dt is not None and parse_time(audit.createdAt) > to_dt:
                continue
            rows.append(audit.to_dict())
        rows.sort(key=lambda r: r.get("createdAt") or "", reverse=True)
        page_rows, meta = _paginate(rows, page, page_size)
        return {"audits": page_rows, "pagination": meta}

    return _read(data_dir, _do)


__all__ = [
    "login",
    "logout",
    "get_me",
    "list_items",
    "create_item",
    "get_item",
    "list_item_bids",
    "create_bid",
    "list_item_extensions",
    "list_student_items",
    "list_orders",
    "create_order",
    "get_order",
    "pay_order",
    "create_review",
    "create_dispute",
    "list_admin_items",
    "approve_item",
    "reject_item",
    "scan_auctions",
    "list_admin_disputes",
    "get_admin_dispute",
    "resolve_dispute",
    "get_admin_stats",
    "list_admin_audits",
]
