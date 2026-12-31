"""M3 商品浏览、筛选与详情：业务逻辑与接口路由。"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any

from src.m3.models import (
    CATEGORIES,
    CATEGORY_LABELS,
    DEFAULT_PAGE_SIZE,
    DEFAULT_SORT,
    ITEM_STATUSES,
    SORT_OPTIONS,
    STATUS_LABELS,
    BidRecord,
    ItemCard,
    ItemDetail,
    ItemDetailResponse,
    ItemListResponse,
    NotFoundError,
    ValidationError,
    build_item_card,
    build_item_detail,
    is_int,
    validate_category,
    validate_keyword,
    validate_pagination,
    validate_price_range,
    validate_sort,
    validate_status,
)

__all__ = [
    "ItemCard",
    "ItemDetail",
    "BidRecord",
    "ItemListResponse",
    "ItemDetailResponse",
    "ValidationError",
    "NotFoundError",
    "list_items",
    "get_item_detail",
    "handle_list_items_request",
    "handle_get_item_request",
    "CATEGORIES",
    "CATEGORY_LABELS",
    "ITEM_STATUSES",
    "STATUS_LABELS",
    "SORT_OPTIONS",
    "DEFAULT_SORT",
    "DEFAULT_PAGE_SIZE",
]

DEFAULT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"
)
DB_FILENAME = "db.json"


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
    path = _db_path(data_dir)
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
    # M2 持久化用 ownerId，M3 视图读 sellerId：统一补 sellerId，避免跨模块字段名不一致
    for item in db.get("items", []):
        if isinstance(item, dict) and not item.get("sellerId"):
            item["sellerId"] = item.get("ownerId", "")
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


def _bids_for_item(db: dict, item_id: str) -> list[dict]:
    result = [
        bid
        for bid in db.get("bids", [])
        if isinstance(bid, dict) and str(bid.get("itemId", "")) == item_id
    ]
    result.sort(key=lambda b: (str(b.get("createdAt", "")), int(b.get("amountCents", 0) or 0)))
    return result


def _item_current_price(item: dict) -> int:
    start = int(item.get("startPriceCents", 0) or 0)
    current = item.get("currentPriceCents")
    if is_int(current):
        return int(current)
    if isinstance(current, str) and current.strip().lstrip("-").isdigit():
        return int(current.strip(), 10)
    return start


def _item_bid_count(item: dict, db: dict) -> int:
    count = item.get("bidCount")
    if is_int(count):
        return int(count)
    return len(_bids_for_item(db, str(item.get("id", ""))))


def _matches_keyword(item: dict, keyword: str) -> bool:
    needle = keyword.lower()
    for key in ("title", "description", "categoryLabel"):
        value = item.get(key)
        if isinstance(value, str) and needle in value.lower():
            return True
    category = str(item.get("category", "") or "")
    label = CATEGORY_LABELS.get(category, "")
    if needle in category.lower() or (label and needle in label.lower()):
        return True
    return False


def _sort_items(items: list[dict], sort: str) -> list[dict]:
    def price_of(item: dict) -> int:
        return _item_current_price(item)

    def end_of(item: dict) -> str:
        return str(item.get("endTime", "") or "")

    def created_of(item: dict) -> str:
        return str(item.get("createdAt", "") or "")

    if sort == "endTimeDesc":
        return sorted(items, key=end_of, reverse=True)
    if sort == "priceAsc":
        return sorted(items, key=price_of)
    if sort == "priceDesc":
        return sorted(items, key=price_of, reverse=True)
    if sort == "newest":
        return sorted(items, key=created_of, reverse=True)
    if sort == "bidCountDesc":
        return sorted(items, key=lambda i: int(i.get("bidCount", 0) or 0), reverse=True)
    return sorted(items, key=end_of)


def _is_visible_to_public(item: dict) -> bool:
    status = str(item.get("status", "") or "")
    return status in ("BIDDING", "CLOSED", "SOLD")


def list_items(
    keyword: str | None = None,
    category: str | None = None,
    min_price_cents: int | None = None,
    max_price_cents: int | None = None,
    status: str | None = None,
    sort: str = "endTimeAsc",
    page: int = 1,
    page_size: int = 12,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """商品列表：支持关键词、分类、价格区间、状态筛选、排序与分页。"""
    clean_keyword = validate_keyword(keyword)
    clean_category = validate_category(category)
    clean_status = validate_status(status)
    clean_sort = validate_sort(sort)
    low, high = validate_price_range(min_price_cents, max_price_cents)
    page_num, size = validate_pagination(page, page_size)

    db = _load_db(data_dir)
    users = _user_index(db)
    current_time = _now_iso(now)

    candidates: list[dict] = []
    for item in db.get("items", []):
        if not isinstance(item, dict):
            continue
        if not _is_visible_to_public(item):
            continue
        if clean_category and str(item.get("category", "")) != clean_category:
            continue
        if clean_status and str(item.get("status", "")) != clean_status:
            continue
        price = _item_current_price(item)
        if low is not None and price < low:
            continue
        if high is not None and price > high:
            continue
        if clean_keyword and not _matches_keyword(item, clean_keyword):
            continue
        candidates.append(item)

    candidates = _sort_items(candidates, clean_sort)

    total = len(candidates)
    total_pages = (total + size - 1) // size if total else 0
    start = (page_num - 1) * size
    page_items = candidates[start : start + size]

    cards: list[ItemCard] = []
    for item in page_items:
        enriched = dict(item)
        enriched["currentPriceCents"] = _item_current_price(item)
        enriched["bidCount"] = _item_bid_count(item, db)
        seller_id = str(item.get("sellerId", "") or "")
        cards.append(build_item_card(enriched, _user_name(users, seller_id)))

    response = ItemListResponse(
        items=cards,
        total=total,
        page=page_num,
        pageSize=size,
        totalPages=total_pages,
        filters={
            "keyword": clean_keyword or "",
            "category": clean_category or "",
            "minPriceCents": low if low is not None else None,
            "maxPriceCents": high if high is not None else None,
            "status": clean_status or "",
            "sort": clean_sort,
            "now": current_time,
        },
    )
    return response.to_dict()


def get_item_detail(
    item_id: str,
    viewer_id: str | None = None,
    viewer_role: str | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """商品详情：展示出价记录与出价入口可用性。"""
    if not isinstance(item_id, str) or not item_id.strip():
        raise ValidationError("itemId 不能为空", "itemId")
    target_id = item_id.strip()

    db = _load_db(data_dir)
    users = _user_index(db)
    current_time = _now_iso(now)

    raw_item: dict | None = None
    for item in db.get("items", []):
        if isinstance(item, dict) and str(item.get("id", "")) == target_id:
            raw_item = item
            break
    if raw_item is None:
        raise NotFoundError("商品不存在")

    status = str(raw_item.get("status", "") or "")
    seller_id = str(raw_item.get("sellerId", "") or "")
    is_owner = bool(viewer_id) and str(viewer_id) == seller_id
    is_admin = str(viewer_role or "").upper() == "ADMIN"

    if not _is_visible_to_public(raw_item) and not is_owner and not is_admin:
        raise NotFoundError("商品不存在")

    bid_rows = _bids_for_item(db, target_id)
    bid_records: list[BidRecord] = []
    for row in bid_rows:
        bidder_id = str(row.get("bidderId", "") or "")
        bid_records.append(
            BidRecord(
                id=str(row.get("id", "") or ""),
                itemId=target_id,
                bidderId=bidder_id,
                bidderName=_user_name(users, bidder_id),
                amountCents=int(row.get("amountCents", 0) or 0),
                createdAt=str(row.get("createdAt", "") or ""),
            )
        )

    enriched = dict(raw_item)
    enriched["currentPriceCents"] = _item_current_price(raw_item)
    enriched["bidCount"] = _item_bid_count(raw_item, db)
    detail = build_item_detail(enriched, _user_name(users, seller_id), bid_rows)
    detail.bids = bid_records

    end_at = _parse_time(detail.endTime)
    now_at = _parse_time(current_time)
    not_ended = True
    if end_at is not None and now_at is not None:
        not_ended = now_at < end_at

    can_bid = (
        status == "BIDDING"
        and not_ended
        and not is_admin
        and bool(viewer_id)
        and not is_owner
    )

    response = ItemDetailResponse(
        item=detail,
        bids=bid_records,
        canBid=can_bid,
        viewerRole=str(viewer_role or "").upper(),
    )
    payload = response.to_dict()
    payload["item"] = detail.to_dict()
    payload["bids"] = [bid.to_dict() for bid in bid_records]
    payload["bidCount"] = int(detail.bidCount)
    payload["canBid"] = bool(can_bid)
    payload["minNextBidCents"] = _min_next_bid_cents(detail)
    payload["now"] = current_time
    return payload


def _min_next_bid_cents(detail: ItemDetail) -> int:
    """下一次合法出价的最小金额（整数分）。"""
    current = int(detail.currentPriceCents)
    increment = int(detail.minIncrementCents)
    if increment <= 0:
        increment = 1
    if detail.bidCount <= 0:
        return current
    return current + increment


def handle_list_items_request(
    query: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """GET /api/items 路由处理：返回 (状态码, 响应体)。"""
    params = query or {}
    try:
        payload = list_items(
            keyword=params.get("keyword"),
            category=params.get("category"),
            min_price_cents=params.get("minPriceCents"),
            max_price_cents=params.get("maxPriceCents"),
            status=params.get("status"),
            sort=params.get("sort", DEFAULT_SORT),
            page=params.get("page", 1),
            page_size=params.get("pageSize", DEFAULT_PAGE_SIZE),
            data_dir=data_dir,
            now=now,
        )
    except ValidationError as exc:
        return 400, {"error": "VALIDATION_ERROR", "message": exc.message}
    return 200, payload


def handle_get_item_request(
    item_id: str,
    viewer_id: str | None = None,
    viewer_role: str | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """GET /api/items/{id} 路由处理：返回 (状态码, 响应体)。"""
    try:
        payload = get_item_detail(
            item_id,
            viewer_id=viewer_id,
            viewer_role=viewer_role,
            data_dir=data_dir,
            now=now,
        )
    except ValidationError as exc:
        return 400, {"error": "VALIDATION_ERROR", "message": exc.message}
    except NotFoundError as exc:
        return 404, {"error": "NOT_FOUND", "message": exc.message}
    return 200, payload
