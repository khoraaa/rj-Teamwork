"""M3 商品浏览、筛选与详情：HTTP 接口分发层（不启动应用服务）。

按 docs/design-m3.md 的端点把请求路由到 src.m3.service 的路由处理函数，
并补齐本模块负责的只读详情接口：
  GET /api/items/{id}
  GET /api/items/{id}/bids
  GET /api/items/{id}/extensions
  GET /api/orders/{id}
  GET /api/admin/disputes/{id}
统一返回 (status_code, body_dict)。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any

from src.m3.service import (
    NotFoundError,
    ValidationError,
    get_item_detail,
    list_items,
)

DEFAULT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"
)
DB_FILENAME = "db.json"

_ITEM_RE = re.compile(r"^/api/items/([^/]+)$")
_ITEM_BIDS_RE = re.compile(r"^/api/items/([^/]+)/bids$")
_ITEM_EXT_RE = re.compile(r"^/api/items/([^/]+)/extensions$")
_ORDER_RE = re.compile(r"^/api/orders/([^/]+)$")
_DISPUTE_RE = re.compile(r"^/api/admin/disputes/([^/]+)$")


def _session_ids(session: dict | None) -> tuple[str | None, str | None]:
    if not isinstance(session, dict):
        return None, None
    viewer_id = session.get("userId") or session.get("id") or session.get("uid")
    viewer_role = session.get("role")
    return viewer_id, viewer_role


def _resolve_data_dir(data_dir: str | None) -> str:
    if data_dir:
        return data_dir
    env_dir = os.environ.get("DATA_DIR")
    if env_dir:
        return env_dir
    return DEFAULT_DATA_DIR


def _empty_db() -> dict:
    return {
        "users": [],
        "items": [],
        "bids": [],
        "orders": [],
        "reviews": [],
        "disputes": [],
        "extensions": [],
        "audits": [],
    }


def _load_db(data_dir: str | None) -> dict:
    path = os.path.join(_resolve_data_dir(data_dir), DB_FILENAME)
    if not os.path.exists(path):
        return _empty_db()
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return _empty_db()
    if not isinstance(raw, dict):
        return _empty_db()
    db = _empty_db()
    for key in db:
        value = raw.get(key)
        db[key] = value if isinstance(value, list) else []
    return db


def _now_iso(now: str | None) -> str:
    if now:
        return str(now)
    env_now = os.environ.get("APP_NOW")
    if env_now:
        return str(env_now)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text, 10)
    return default


def _user_index(db: dict) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for user in db.get("users", []):
        if isinstance(user, dict) and user.get("id"):
            index[str(user["id"])] = user
    return index


def _user_name(users: dict[str, dict], user_id: str) -> str:
    user = users.get(user_id)
    if not user:
        return ""
    for key in ("nickname", "displayName", "name", "username"):
        value = user.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _find_item(db: dict, item_id: str) -> dict | None:
    for item in db.get("items", []):
        if isinstance(item, dict) and str(item.get("id", "")) == item_id:
            return item
    return None


def _find_order(db: dict, order_id: str) -> dict | None:
    for order in db.get("orders", []):
        if isinstance(order, dict) and str(order.get("id", "")) == order_id:
            return order
    return None


def _find_dispute(db: dict, dispute_id: str) -> dict | None:
    for dispute in db.get("disputes", []):
        if isinstance(dispute, dict) and str(dispute.get("id", "")) == dispute_id:
            return dispute
    return None


def _error_body(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _query_int(query: dict, key: str) -> int | None:
    value = query.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValidationError(f"{key} 必须为整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.lstrip("-").isdigit():
            return int(text, 10)
    raise ValidationError(f"{key} 必须为整数")


def _query_str(query: dict, key: str) -> str | None:
    value = query.get(key)
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return str(value)


def _handle_list_items(
    query: dict, data_dir: str | None, now: str | None
) -> tuple[int, dict]:
    try:
        page = _query_int(query, "page")
        page_size = _query_int(query, "pageSize")
        min_price = _query_int(query, "minPriceCents")
        max_price = _query_int(query, "maxPriceCents")
        result = list_items(
            keyword=_query_str(query, "keyword"),
            category=_query_str(query, "category"),
            min_price_cents=min_price,
            max_price_cents=max_price,
            status=_query_str(query, "status"),
            sort=_query_str(query, "sort") or "endTimeAsc",
            page=page if page is not None else 1,
            page_size=page_size if page_size is not None else 12,
            data_dir=data_dir,
            now=now,
        )
    except ValidationError as exc:
        return 400, _error_body("VALIDATION_ERROR", str(exc))
    except NotFoundError as exc:
        return 404, _error_body("NOT_FOUND", str(exc))
    return 200, result


def _handle_item_detail(
    item_id: str,
    session: dict | None,
    data_dir: str | None,
    now: str | None,
) -> tuple[int, dict]:
    viewer_id, viewer_role = _session_ids(session)
    if not viewer_id:
        return 401, _error_body("UNAUTHORIZED", "请先登录")
    try:
        result = get_item_detail(
            item_id,
            viewer_id=viewer_id,
            viewer_role=viewer_role,
            data_dir=data_dir,
            now=now,
        )
    except ValidationError as exc:
        return 400, _error_body("VALIDATION_ERROR", str(exc))
    except NotFoundError as exc:
        return 404, _error_body("NOT_FOUND", str(exc))
    return 200, result


def _item_visible(item: dict, viewer_id: str | None, viewer_role: str | None) -> bool:
    status = str(item.get("status", "") or "")
    if status != "PENDING":
        return True
    if viewer_role == "ADMIN":
        return True
    seller_id = str(item.get("sellerId", "") or "")
    return bool(viewer_id) and viewer_id == seller_id


def _bid_records(db: dict, item_id: str, users: dict[str, dict]) -> list[dict]:
    records: list[dict] = []
    for bid in db.get("bids", []):
        if not isinstance(bid, dict):
            continue
        if str(bid.get("itemId", "")) != item_id:
            continue
        bidder_id = str(bid.get("bidderId", "") or "")
        bidder_name = bid.get("bidderName")
        if not isinstance(bidder_name, str) or not bidder_name.strip():
            bidder_name = _user_name(users, bidder_id)
        records.append(
            {
                "id": str(bid.get("id", "") or ""),
                "itemId": item_id,
                "bidderId": bidder_id,
                "bidderName": bidder_name,
                "amountCents": _to_int(bid.get("amountCents"), 0),
                "createdAt": str(bid.get("createdAt", "") or ""),
            }
        )
    records.sort(key=lambda b: (b["createdAt"], b["amountCents"]))
    return records


def _handle_item_bids(item_id: str, session: dict | None, data_dir: str | None) -> tuple[int, dict]:
    viewer_id, _viewer_role = _session_ids(session)
    if not viewer_id:
        return 401, {"error": "UNAUTHORIZED", "message": "请先登录"}
    db = _load_db(data_dir)
    item = _find_item(db, item_id)
    if item is None:
        return 404, {"error": "NOT_FOUND", "message": "商品不存在"}
    users = _user_index(db)
    records = _bid_records(db, item_id, users)
    return 200, {"itemId": item_id, "bids": records, "bidCount": len(records)}


def _handle_item_extensions(
    item_id: str, session: dict | None, data_dir: str | None
) -> tuple[int, dict]:
    viewer_id, _viewer_role = _session_ids(session)
    if not viewer_id:
        return 401, {"error": "UNAUTHORIZED", "message": "请先登录"}
    db = _load_db(data_dir)
    item = _find_item(db, item_id)
    if item is None:
        return 404, {"error": "NOT_FOUND", "message": "商品不存在"}
    extensions: list[dict] = []
    for record in db.get("extensions", []):
        if not isinstance(record, dict):
            continue
        if str(record.get("itemId", "")) != item_id:
            continue
        extensions.append(
            {
                "id": str(record.get("id", "") or ""),
                "itemId": item_id,
                "previousEndTime": str(record.get("previousEndTime", "") or ""),
                "newEndTime": str(record.get("newEndTime", "") or ""),
                "triggerBidId": str(record.get("triggerBidId", "") or ""),
                "createdAt": str(record.get("createdAt", "") or ""),
            }
        )
    extensions.sort(key=lambda e: e["createdAt"])
    return 200, {"itemId": item_id, "extensions": extensions, "extensionCount": len(extensions)}


def _handle_order_detail(
    order_id: str, session: dict | None, data_dir: str | None
) -> tuple[int, dict]:
    viewer_id, viewer_role = _session_ids(session)
    if not viewer_id:
        return 401, {"error": "UNAUTHORIZED", "message": "请先登录"}
    db = _load_db(data_dir)
    order = _find_order(db, order_id)
    if order is None:
        return 404, {"error": "NOT_FOUND", "message": "订单不存在"}
    buyer_id = str(order.get("buyerId", "") or "")
    seller_id = str(order.get("sellerId", "") or "")
    if viewer_role != "ADMIN" and viewer_id not in (buyer_id, seller_id):
        return 404, {"error": "NOT_FOUND", "message": "订单不存在"}
    users = _user_index(db)
    item_id = str(order.get("itemId", "") or "")
    item = _find_item(db, item_id) or {}
    detail = {
        "id": str(order.get("id", "") or ""),
        "itemId": item_id,
        "itemTitle": str(order.get("itemTitle", "") or item.get("title", "") or ""),
        "buyerId": buyer_id,
        "buyerName": str(order.get("buyerName", "") or _user_name(users, buyer_id)),
        "sellerId": seller_id,
        "sellerName": str(order.get("sellerName", "") or _user_name(users, seller_id)),
        "amountCents": _to_int(order.get("amountCents"), 0),
        "status": str(order.get("status", "") or ""),
        "createdAt": str(order.get("createdAt", "") or ""),
        "paidAt": str(order.get("paidAt", "") or ""),
        "payDeadline": str(order.get("payDeadline", "") or ""),
    }
    return 200, {"order": detail}


def _handle_dispute_detail(
    dispute_id: str, session: dict | None, data_dir: str | None
) -> tuple[int, dict]:
    viewer_id, viewer_role = _session_ids(session)
    if not viewer_id:
        return 401, {"error": "UNAUTHORIZED", "message": "请先登录"}
    if viewer_role != "ADMIN":
        return 403, {"error": "FORBIDDEN", "message": "仅管理员可查看争议详情"}
    db = _load_db(data_dir)
    dispute = _find_dispute(db, dispute_id)
    if dispute is None:
        return 404, {"error": "NOT_FOUND", "message": "争议不存在"}
    users = _user_index(db)
    order_id = str(dispute.get("orderId", "") or "")
    order = _find_order(db, order_id) or {}
    item_id = str(dispute.get("itemId", "") or order.get("itemId", "") or "")
    item = _find_item(db, item_id) or {}
    buyer_id = str(dispute.get("buyerId", "") or order.get("buyerId", "") or "")
    seller_id = str(dispute.get("sellerId", "") or order.get("sellerId", "") or "")
    detail = {
        "id": str(dispute.get("id", "") or ""),
        "orderId": order_id,
        "itemId": item_id,
        "itemTitle": str(dispute.get("itemTitle", "") or order.get("itemTitle", "")
                         or item.get("title", "") or ""),
        "buyerId": buyer_id,
        "buyerName": str(dispute.get("buyerName", "") or _user_name(users, buyer_id)),
        "sellerId": seller_id,
        "sellerName": str(dispute.get("sellerName", "") or _user_name(users, seller_id)),
        "amountCents": _to_int(
            dispute.get("amountCents", order.get("amountCents", 0)), 0
        ),
        "reason": str(dispute.get("reason", "") or ""),
        "status": str(dispute.get("status", "") or ""),
        "resolution": str(dispute.get("resolution", "") or ""),
        "resolutionNote": str(dispute.get("resolutionNote", "") or ""),
        "createdAt": str(dispute.get("createdAt", "") or ""),
        "resolvedAt": str(dispute.get("resolvedAt", "") or ""),
    }
    return 200, {"dispute": detail}


def handle_request(
    method: str,
    path: str,
    query: dict | None = None,
    body: dict | None = None,
    session: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """按 method + path 分发，返回 (status_code, body_dict)。"""
    method = (method or "GET").upper()
    path = path or "/"
    query = dict(query or {})
    viewer_id, viewer_role = _session_ids(session)

    if method == "GET" and path == "/api/items":
        return _handle_list_items(query, data_dir, now)

    m = _ITEM_BIDS_RE.match(path)
    if method == "GET" and m:
        return _handle_item_bids(m.group(1), session, data_dir)

    m = _ITEM_EXT_RE.match(path)
    if method == "GET" and m:
        return _handle_item_extensions(m.group(1), session, data_dir)

    m = _ITEM_RE.match(path)
    if method == "GET" and m:
        return _handle_item_detail(m.group(1), session, data_dir, now)

    m = _ORDER_RE.match(path)
    if method == "GET" and m:
        return _handle_order_detail(m.group(1), session, data_dir)

    m = _DISPUTE_RE.match(path)
    if method == "GET" and m:
        return _handle_dispute_detail(m.group(1), session, data_dir)

    return 404, {"error": "NOT_FOUND", "message": "接口不存在"}
