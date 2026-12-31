"""M6 订单与模拟支付：业务逻辑与接口路由。"""
from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from .models import (
        ORDER_STATUS_CANCELLED,
        ORDER_STATUS_PAID,
        ORDER_STATUS_PENDING_PAYMENT,
        PAYMENT_METHOD_SIMULATED,
        PAYMENT_WINDOW_SECONDS,
        Order,
        OrderConflictError,
        OrderCreateRequest,
        OrderError,
        OrderForbiddenError,
        OrderListResponse,
        OrderNotFoundError,
        OrderPayRequest,
        OrderValidationError,
        validate_pagination,
        validate_status_filter,
    )
except ImportError:  # 允许以独立模块方式加载（无父包上下文）
    from models import (  # type: ignore[no-redef]
        ORDER_STATUS_CANCELLED,
        ORDER_STATUS_PAID,
        ORDER_STATUS_PENDING_PAYMENT,
        PAYMENT_METHOD_SIMULATED,
        PAYMENT_WINDOW_SECONDS,
        Order,
        OrderConflictError,
        OrderCreateRequest,
        OrderError,
        OrderForbiddenError,
        OrderListResponse,
        OrderNotFoundError,
        OrderPayRequest,
        OrderValidationError,
        validate_pagination,
        validate_status_filter,
    )

_DEFAULT_DATA_DIR = os.path.join(os.getcwd(), "data")
_DB_FILENAME = "db.json"
_LIST_KEYS = ("users", "items", "bids", "extensions", "orders", "reviews", "disputes", "audits", "sessions")

# 进程内串行写队列：所有模块共享同一把可重入锁，保证跨模块读-改-写原子性。
_WRITE_LOCK = threading.RLock()


def _write_queue():
    """返回进程内串行写队列（上下文管理器）。

    所有模块（出价、扫描、下单、支付、争议裁决、评价）统一使用同一把
    进程级可重入锁，保证跨模块读-改-写串行执行、不丢记录。
    """
    return _WRITE_LOCK


def _resolve_data_dir(data_dir: str | None) -> str:
    if data_dir:
        return data_dir
    return os.environ.get("APP_DATA_DIR") or _DEFAULT_DATA_DIR


def _db_path(data_dir: str | None) -> str:
    return os.path.join(_resolve_data_dir(data_dir), _DB_FILENAME)


def _empty_db() -> dict:
    db: dict[str, Any] = {key: [] for key in _LIST_KEYS}
    db["meta"] = {}
    return db


def _load_db(data_dir: str | None) -> dict:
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
    db.update(raw)
    for key in _LIST_KEYS:
        if not isinstance(db.get(key), list):
            db[key] = []
    return db


def _save_db(db: dict, data_dir: str | None) -> None:
    path = _db_path(data_dir)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _parse_time(value: str) -> datetime:
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_TIME_FORMAT = "%Y-%m-%dT%H:%M:%S.000Z"


def _normalize_time(value: str) -> str:
    try:
        return _parse_time(value).strftime(_TIME_FORMAT)
    except (ValueError, TypeError):
        return str(value)


def _now_iso(now: str | None = None) -> str:
    if now:
        return _normalize_time(now)
    env_now = os.environ.get("APP_NOW")
    if env_now:
        return _normalize_time(env_now)
    return datetime.now(timezone.utc).strftime(_TIME_FORMAT)


def _add_seconds(iso_time: str, seconds: int) -> str:
    return (_parse_time(iso_time) + timedelta(seconds=seconds)).strftime(_TIME_FORMAT)


def _append_audit(db: dict, action: str, actor_id: str, target_id: str, detail: dict, now: str) -> None:
    db.setdefault("audits", []).append(
        {
            "id": f"aud_{uuid.uuid4().hex[:12]}",
            "action": action,
            "actorId": actor_id,
            "targetId": target_id,
            "detail": detail,
            "createdAt": now,
        }
    )


def _find_user(db: dict, user_id: str) -> dict | None:
    for user in db.get("users", []):
        if isinstance(user, dict) and str(user.get("id")) == str(user_id):
            return user
    return None


def _require_student(db: dict, user_id: str) -> dict:
    if not user_id:
        raise OrderError("未登录", status_code=401, code="UNAUTHORIZED")
    user = _find_user(db, user_id)
    if user is None:
        raise OrderError("未登录", status_code=401, code="UNAUTHORIZED")
    if str(user.get("role", "STUDENT")).upper() == "ADMIN":
        raise OrderForbiddenError("管理员不能参与买卖")
    return user


def _find_item(db: dict, item_id: str) -> dict | None:
    for item in db.get("items", []):
        if isinstance(item, dict) and str(item.get("id")) == str(item_id):
            return item
    return None


def _find_order(db: dict, order_id: str) -> dict | None:
    for order in db.get("orders", []):
        if isinstance(order, dict) and str(order.get("id")) == str(order_id):
            return order
    return None


_CLOSED_ITEM_STATUSES = ("CLOSED", "SOLD", "ENDED", "FINISHED")


def _item_is_closed(item: dict) -> bool:
    return str(item.get("status", "")).upper() in _CLOSED_ITEM_STATUSES


def _winner_id(item: dict) -> str | None:
    """仅读取商品上的正式中标者字段，不做最高出价者回退。"""
    for key in ("winnerId", "winnerUserId", "highestBidderId", "topBidderId"):
        value = item.get(key)
        if value:
            return str(value)
    return None


def _final_price_cents(item: dict) -> int:
    for key in ("finalPriceCents", "currentPriceCents", "highestBidCents", "soldPriceCents", "startPriceCents"):
        value = item.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return 0


def _highest_bid(db: dict, item_id: str) -> dict | None:
    best: dict | None = None
    for bid in db.get("bids", []):
        if not isinstance(bid, dict) or str(bid.get("itemId")) != str(item_id):
            continue
        amount = bid.get("amountCents")
        if not isinstance(amount, int) or isinstance(amount, bool):
            continue
        if best is None or amount > int(best.get("amountCents", 0)):
            best = bid
    return best


def _resolve_winner(db: dict, item: dict) -> tuple[str | None, int]:
    """解析中标者与成交价。

    只有已关闭（CLOSED 等终态）且存在正式中标者字段的商品才允许下单；
    未结束商品一律视为无中标者，避免绕过拍卖结束流程直接下单。
    """
    if not _item_is_closed(item):
        return None, _final_price_cents(item)
    winner = _winner_id(item)
    price = _final_price_cents(item)
    if not winner:
        return None, price
    bid = _highest_bid(db, str(item.get("id")))
    if bid is not None:
        amount = bid.get("amountCents")
        if isinstance(amount, int) and not isinstance(amount, bool) and amount > price:
            price = amount
    return winner, price


def _order_for_item(db: dict, item_id: str) -> dict | None:
    for order in db.get("orders", []):
        if isinstance(order, dict) and str(order.get("itemId")) == str(item_id):
            return order
    return None


def list_orders(
    user_id: str,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    data_dir: str | None = None,
) -> dict:
    db = _load_db(data_dir)
    _require_student(db, user_id)
    status_filter = validate_status_filter(status)
    page_num, size_num = validate_pagination(page, page_size)

    rows = []
    for raw in db.get("orders", []):
        if not isinstance(raw, dict):
            continue
        if str(raw.get("buyerId")) != str(user_id) and str(raw.get("sellerId")) != str(user_id):
            continue
        if status_filter and str(raw.get("status")) != status_filter:
            continue
        rows.append(Order.from_dict(raw).to_dict())

    rows.sort(key=lambda o: (str(o.get("createdAt", "")), str(o.get("id", ""))), reverse=True)
    total = len(rows)
    start = (page_num - 1) * size_num
    total_pages = (total + size_num - 1) // size_num if total else 0
    return OrderListResponse(
        items=rows[start : start + size_num],
        total=total,
        page=page_num,
        pageSize=size_num,
        totalPages=total_pages,
    ).to_dict()


def create_order(
    user_id: str,
    item_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    with _write_queue():
        db = _load_db(data_dir)
        _require_student(db, user_id)
        request = OrderCreateRequest.from_dict({"itemId": item_id})

        item = _find_item(db, request.itemId)
        if item is None:
            raise OrderNotFoundError("商品不存在")

        created_at = _now_iso(now)
        if not _item_is_closed(item):
            raise OrderConflictError("商品尚未结束竞价，不能创建订单")
        winner, price = _resolve_winner(db, item)
        if not winner:
            raise OrderConflictError("该商品尚无中标者")
        if str(winner) != str(user_id):
            raise OrderForbiddenError("只有中标者可以创建订单")
        if _order_for_item(db, request.itemId) is not None:
            raise OrderConflictError("该商品已存在订单")

        order = Order(
            id=f"ord_{uuid.uuid4().hex[:12]}",
            itemId=str(item.get("id")),
            itemTitle=str(item.get("title", "")),
            sellerId=str(item.get("sellerId") or item.get("ownerId") or ""),
            buyerId=str(user_id),
            amountCents=int(price),
            status=ORDER_STATUS_PENDING_PAYMENT,
            createdAt=created_at,
            updatedAt=created_at,
            paymentDeadline=_add_seconds(created_at, PAYMENT_WINDOW_SECONDS),
        )
        payload = order.to_dict()
        db.setdefault("orders", []).append(payload)
        _append_audit(
            db,
            "ORDER_CREATED",
            str(user_id),
            order.id,
            {"itemId": order.itemId, "amountCents": order.amountCents},
            created_at,
        )
        _save_db(db, data_dir)
        return payload


def get_order(user_id: str, order_id: str, data_dir: str | None = None) -> dict:
    db = _load_db(data_dir)
    _require_student(db, user_id)
    raw = _find_order(db, order_id)
    if raw is None:
        raise OrderNotFoundError("订单不存在")
    if str(raw.get("buyerId")) != str(user_id) and str(raw.get("sellerId")) != str(user_id):
        raise OrderNotFoundError("订单不存在")
    return Order.from_dict(raw).to_dict()


def pay_order(
    user_id: str,
    order_id: str,
    payment_method: str = PAYMENT_METHOD_SIMULATED,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    with _write_queue():
        db = _load_db(data_dir)
        _require_student(db, user_id)
        request = OrderPayRequest.from_dict({"paymentMethod": payment_method})

        raw = _find_order(db, order_id)
        if raw is None:
            raise OrderNotFoundError("订单不存在")
        if str(raw.get("buyerId")) != str(user_id):
            raise OrderForbiddenError("只有中标者可以支付订单")

        status = str(raw.get("status"))
        if status == ORDER_STATUS_PAID:
            raise OrderConflictError("订单已支付")
        if status != ORDER_STATUS_PENDING_PAYMENT:
            raise OrderConflictError(f"订单状态 {status} 不可支付")

        paid_at = _now_iso(now)
        deadline = raw.get("paymentDeadline")
        if deadline:
            try:
                deadline_dt = _parse_time(str(deadline))
            except (ValueError, TypeError):
                raise OrderConflictError("订单付款期限数据异常，无法支付")
            if _parse_time(paid_at) > deadline_dt:
                raise OrderConflictError("订单已超过付款期限")

        raw["status"] = ORDER_STATUS_PAID
        raw["paymentMethod"] = request.paymentMethod
        raw["paidAt"] = paid_at
        raw["updatedAt"] = paid_at
        _append_audit(
            db,
            "ORDER_PAID",
            str(user_id),
            str(raw.get("id")),
            {"amountCents": int(raw.get("amountCents", 0)), "paymentMethod": request.paymentMethod},
            paid_at,
        )
        _save_db(db, data_dir)
        return Order.from_dict(raw).to_dict()


def cancel_expired_orders(data_dir: str | None = None, now: str | None = None) -> dict:
    with _write_queue():
        db = _load_db(data_dir)
        current = _now_iso(now)
        current_dt = _parse_time(current)
        cancelled: list[str] = []
        invalid: list[str] = []

        for raw in db.get("orders", []):
            if not isinstance(raw, dict) or str(raw.get("status")) != ORDER_STATUS_PENDING_PAYMENT:
                continue
            deadline = raw.get("paymentDeadline")
            if not deadline:
                invalid.append(str(raw.get("id")))
                _append_audit(
                    db,
                    "ORDER_DEADLINE_INVALID",
                    "SYSTEM",
                    str(raw.get("id")),
                    {"reason": "MISSING_PAYMENT_DEADLINE"},
                    current,
                )
                continue
            try:
                deadline_dt = _parse_time(str(deadline))
            except (ValueError, TypeError):
                invalid.append(str(raw.get("id")))
                _append_audit(
                    db,
                    "ORDER_DEADLINE_INVALID",
                    "SYSTEM",
                    str(raw.get("id")),
                    {"reason": "UNPARSABLE_PAYMENT_DEADLINE", "paymentDeadline": str(deadline)},
                    current,
                )
                continue
            if current_dt < deadline_dt:
                continue
            raw["status"] = ORDER_STATUS_CANCELLED
            raw["cancelledAt"] = current
            raw["updatedAt"] = current
            raw["cancelReason"] = "PAYMENT_TIMEOUT"
            cancelled.append(str(raw.get("id")))
            _append_audit(
                db,
                "ORDER_CANCELLED",
                "SYSTEM",
                str(raw.get("id")),
                {"reason": "PAYMENT_TIMEOUT"},
                current,
            )

        if cancelled or invalid:
            _save_db(db, data_dir)
        return {
            "cancelledCount": len(cancelled),
            "cancelledOrderIds": cancelled,
            "invalidDeadlineOrderIds": invalid,
            "scannedAt": current,
        }


def _json_response(status: int, payload: Any) -> tuple[int, dict, bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return status, {"Content-Type": "application/json; charset=utf-8"}, body


_SESSION_COOKIE_NAMES = ("session", "sid", "sessionId", "session_id")


def _session_token(headers: dict | None) -> str:
    """仅从 Cookie 中读取会话令牌；不信任任何客户端自报身份头。"""
    if not headers:
        return ""
    cookie = ""
    for key, value in headers.items():
        if str(key).lower() == "cookie":
            cookie = str(value)
            break
    for part in cookie.split(";"):
        key, _, val = part.strip().partition("=")
        if key in _SESSION_COOKIE_NAMES:
            return val.strip()
    return ""


def _session_user_id(headers: dict | None, data_dir: str | None = None) -> str:
    """按服务端会话存储（db.json 的 sessions 列表）解析当前用户。

    会话令牌只来自 Cookie；X-User-Id 等客户端自报头一律忽略，
    避免伪造身份绕过越权校验。
    """
    token = _session_token(headers)
    if not token:
        return ""
    db = _load_db(data_dir)
    now_dt = _parse_time(_now_iso())
    for session in db.get("sessions", []):
        if not isinstance(session, dict):
            continue
        if str(session.get("token") or session.get("id") or "") != token:
            continue
        expires_at = session.get("expiresAt")
        if expires_at:
            try:
                if _parse_time(str(expires_at)) <= now_dt:
                    return ""
            except (ValueError, TypeError):
                return ""
        user_id = session.get("userId") or session.get("user_id")
        return str(user_id) if user_id else ""
    return ""


def _parse_query_int(params: dict[str, str], key: str, default: int) -> int:
    raw = params.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        raise OrderValidationError(f"{key} 必须为整数")


def handle_request(
    method: str,
    path: str,
    headers: dict | None = None,
    body: Any = None,
    data_dir: str | None = None,
) -> tuple[int, dict, bytes]:
    """轻量路由：/api/orders、/api/orders/{id}、/api/orders/{id}/pay。"""
    method = str(method).upper()
    raw_path, _, query = str(path).partition("?")
    segments = [seg for seg in raw_path.split("/") if seg]
    user_id = _session_user_id(headers, data_dir)
    try:
        if len(segments) < 2 or segments[0] != "api" or segments[1] != "orders":
            return _json_response(404, {"error": "NOT_FOUND", "message": "路由不存在"})
        if len(segments) == 2:
            if method == "GET":
                params: dict[str, str] = {}
                for pair in query.split("&"):
                    if pair:
                        key, _, value = pair.partition("=")
                        params[key] = value
                page = _parse_query_int(params, "page", 1)
                page_size = _parse_query_int(
                    params,
                    "pageSize",
                    _parse_query_int(params, "page_size", 20),
                )
                result = list_orders(
                    user_id,
                    status=params.get("status"),
                    page=page,
                    page_size=page_size,
                    data_dir=data_dir,
                )
                return _json_response(200, result)
            if method == "POST":
                request = OrderCreateRequest.from_dict(body if isinstance(body, dict) else {})
                return _json_response(201, create_order(user_id, request.itemId, data_dir=data_dir))
            return _json_response(405, {"error": "METHOD_NOT_ALLOWED", "message": "方法不允许"})
        if len(segments) == 3 and method == "GET":
            return _json_response(200, get_order(user_id, segments[2], data_dir=data_dir))
        if len(segments) == 4 and segments[3] == "pay" and method == "POST":
            request = OrderPayRequest.from_dict(body if isinstance(body, dict) else None)
            result = pay_order(
                user_id,
                segments[2],
                payment_method=request.paymentMethod,
                data_dir=data_dir,
            )
            return _json_response(200, result)
        return _json_response(405, {"error": "METHOD_NOT_ALLOWED", "message": "方法不允许"})
    except OrderError as exc:
        return _json_response(exc.status_code, exc.to_dict())
