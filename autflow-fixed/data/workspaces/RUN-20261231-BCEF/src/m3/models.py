"""M3 商品浏览、筛选与详情：数据模型与校验。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

CATEGORIES = ("BOOK", "ELECTRONICS", "DAILY", "OTHER")

CATEGORY_LABELS = {
    "BOOK": "图书",
    "ELECTRONICS": "电子",
    "DAILY": "日用",
    "OTHER": "其他",
}

ITEM_STATUSES = (
    "PENDING",
    "BIDDING",
    "REJECTED",
    "CLOSED",
    "SOLD",
    "CANCELLED",
)

STATUS_LABELS = {
    "PENDING": "待审核",
    "BIDDING": "竞价中",
    "REJECTED": "已拒绝",
    "CLOSED": "已结束",
    "SOLD": "已成交",
    "CANCELLED": "已取消",
}

SORT_OPTIONS = (
    "endTimeAsc",
    "endTimeDesc",
    "priceAsc",
    "priceDesc",
    "newest",
    "bidCountDesc",
)

DEFAULT_SORT = "endTimeAsc"
DEFAULT_PAGE_SIZE = 12
MAX_PAGE_SIZE = 100


class ValidationError(ValueError):
    """参数校验失败，对应 HTTP 400。"""

    def __init__(self, message: str, field_name: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.field_name = field_name


class NotFoundError(LookupError):
    """资源不存在或对当前访问者不可见，对应 HTTP 404。"""

    def __init__(self, message: str = "资源不存在") -> None:
        super().__init__(message)
        self.message = message


def is_int(value: Any) -> bool:
    """严格整数判断：bool 不算整数，浮点不算整数。"""
    return isinstance(value, int) and not isinstance(value, bool)


def parse_int_param(value: Any, field_name: str) -> int:
    """把查询参数解析为整数，非法时抛 ValidationError。"""
    if is_int(value):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            raise ValidationError(f"{field_name} 不能为空", field_name)
        try:
            return int(text, 10)
        except ValueError:
            raise ValidationError(f"{field_name} 必须为整数", field_name) from None
    raise ValidationError(f"{field_name} 必须为整数", field_name)


def validate_category(category: Any) -> str | None:
    if category is None:
        return None
    if not isinstance(category, str):
        raise ValidationError("category 必须为字符串", "category")
    text = category.strip()
    if text == "":
        return None
    if text not in CATEGORIES:
        raise ValidationError(
            "category 必须为 BOOK/ELECTRONICS/DAILY/OTHER 之一", "category"
        )
    return text


def validate_status(status: Any) -> str | None:
    if status is None:
        return None
    if not isinstance(status, str):
        raise ValidationError("status 必须为字符串", "status")
    text = status.strip()
    if text == "":
        return None
    if text.upper() == "ALL":
        return None
    if text not in ITEM_STATUSES:
        raise ValidationError(
            "status 必须为 " + "/".join(ITEM_STATUSES) + " 之一", "status"
        )
    return text


def validate_sort(sort: Any) -> str:
    if sort is None:
        return DEFAULT_SORT
    if not isinstance(sort, str):
        raise ValidationError("sort 必须为字符串", "sort")
    text = sort.strip()
    if text == "":
        return DEFAULT_SORT
    if text not in SORT_OPTIONS:
        raise ValidationError(
            "sort 必须为 " + "/".join(SORT_OPTIONS) + " 之一", "sort"
        )
    return text


def validate_price_range(
    min_price_cents: Any, max_price_cents: Any
) -> tuple[int | None, int | None]:
    low: int | None = None
    high: int | None = None
    if min_price_cents is not None and not (
        isinstance(min_price_cents, str) and min_price_cents.strip() == ""
    ):
        low = parse_int_param(min_price_cents, "minPriceCents")
        if low < 0:
            raise ValidationError("minPriceCents 不能为负数", "minPriceCents")
    if max_price_cents is not None and not (
        isinstance(max_price_cents, str) and max_price_cents.strip() == ""
    ):
        high = parse_int_param(max_price_cents, "maxPriceCents")
        if high < 0:
            raise ValidationError("maxPriceCents 不能为负数", "maxPriceCents")
    if low is not None and high is not None and low > high:
        raise ValidationError(
            "minPriceCents 不能大于 maxPriceCents", "minPriceCents"
        )
    return low, high


def validate_pagination(page: Any, page_size: Any) -> tuple[int, int]:
    page_num = 1 if page is None or (isinstance(page, str) and page.strip() == "") else parse_int_param(page, "page")
    size = (
        DEFAULT_PAGE_SIZE
        if page_size is None or (isinstance(page_size, str) and page_size.strip() == "")
        else parse_int_param(page_size, "pageSize")
    )
    if page_num < 1:
        raise ValidationError("page 必须大于等于 1", "page")
    if size < 1:
        raise ValidationError("pageSize 必须大于等于 1", "pageSize")
    if size > MAX_PAGE_SIZE:
        raise ValidationError(f"pageSize 不能超过 {MAX_PAGE_SIZE}", "pageSize")
    return page_num, size


def validate_keyword(keyword: Any) -> str | None:
    if keyword is None:
        return None
    if not isinstance(keyword, str):
        raise ValidationError("keyword 必须为字符串", "keyword")
    text = keyword.strip()
    return text or None


@dataclass
class BidRecord:
    """出价记录（详情页展示用）。"""

    id: str
    itemId: str
    bidderId: str
    bidderName: str
    amountCents: int
    createdAt: str

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "itemId": self.itemId,
            "bidderId": self.bidderId,
            "bidderName": self.bidderName,
            "amountCents": int(self.amountCents),
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "BidRecord":
        return cls(
            id=str(raw.get("id", "")),
            itemId=str(raw.get("itemId", "")),
            bidderId=str(raw.get("bidderId", "")),
            bidderName=str(raw.get("bidderName", "") or ""),
            amountCents=int(raw.get("amountCents", 0) or 0),
            createdAt=str(raw.get("createdAt", "") or ""),
        )


@dataclass
class ItemCard:
    """商品卡片（列表页展示用）。"""

    id: str
    title: str
    category: str
    categoryLabel: str
    status: str
    statusLabel: str
    startPriceCents: int
    minIncrementCents: int
    currentPriceCents: int
    bidCount: int
    endTime: str
    sellerId: str
    sellerName: str
    createdAt: str
    coverText: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category,
            "categoryLabel": self.categoryLabel,
            "status": self.status,
            "statusLabel": self.statusLabel,
            "startPriceCents": int(self.startPriceCents),
            "minIncrementCents": int(self.minIncrementCents),
            "currentPriceCents": int(self.currentPriceCents),
            "bidCount": int(self.bidCount),
            "endTime": self.endTime,
            "sellerId": self.sellerId,
            "sellerName": self.sellerName,
            "createdAt": self.createdAt,
            "coverText": self.coverText,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "ItemCard":
        category = str(raw.get("category", "OTHER") or "OTHER")
        status = str(raw.get("status", "PENDING") or "PENDING")
        return cls(
            id=str(raw.get("id", "")),
            title=str(raw.get("title", "") or ""),
            category=category,
            categoryLabel=str(
                raw.get("categoryLabel") or CATEGORY_LABELS.get(category, category)
            ),
            status=status,
            statusLabel=str(
                raw.get("statusLabel") or STATUS_LABELS.get(status, status)
            ),
            startPriceCents=int(raw.get("startPriceCents", 0) or 0),
            minIncrementCents=int(raw.get("minIncrementCents", 0) or 0),
            currentPriceCents=int(raw.get("currentPriceCents", 0) or 0),
            bidCount=int(raw.get("bidCount", 0) or 0),
            endTime=str(raw.get("endTime", "") or ""),
            sellerId=str(raw.get("sellerId", "") or ""),
            sellerName=str(raw.get("sellerName", "") or ""),
            createdAt=str(raw.get("createdAt", "") or ""),
            coverText=str(raw.get("coverText", "") or ""),
        )


@dataclass
class ItemDetail:
    """商品详情。"""

    id: str
    title: str
    description: str
    category: str
    categoryLabel: str
    status: str
    statusLabel: str
    startPriceCents: int
    minIncrementCents: int
    currentPriceCents: int
    bidCount: int
    endTime: str
    sellerId: str
    sellerName: str
    createdAt: str
    updatedAt: str = ""
    rejectReason: str = ""
    highestBidderId: str = ""
    highestBidderName: str = ""
    coverText: str = ""
    bids: list[BidRecord] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "category": self.category,
            "categoryLabel": self.categoryLabel,
            "status": self.status,
            "statusLabel": self.statusLabel,
            "startPriceCents": int(self.startPriceCents),
            "minIncrementCents": int(self.minIncrementCents),
            "currentPriceCents": int(self.currentPriceCents),
            "bidCount": int(self.bidCount),
            "endTime": self.endTime,
            "sellerId": self.sellerId,
            "sellerName": self.sellerName,
            "createdAt": self.createdAt,
            "updatedAt": self.updatedAt,
            "rejectReason": self.rejectReason,
            "highestBidderId": self.highestBidderId,
            "highestBidderName": self.highestBidderName,
            "coverText": self.coverText,
            "bids": [bid.to_dict() for bid in self.bids],
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "ItemDetail":
        category = str(raw.get("category", "OTHER") or "OTHER")
        status = str(raw.get("status", "PENDING") or "PENDING")
        bids = [
            BidRecord.from_dict(b) for b in (raw.get("bids") or []) if isinstance(b, dict)
        ]
        return cls(
            id=str(raw.get("id", "")),
            title=str(raw.get("title", "") or ""),
            description=str(raw.get("description", "") or ""),
            category=category,
            categoryLabel=str(
                raw.get("categoryLabel") or CATEGORY_LABELS.get(category, category)
            ),
            status=status,
            statusLabel=str(
                raw.get("statusLabel") or STATUS_LABELS.get(status, status)
            ),
            startPriceCents=int(raw.get("startPriceCents", 0) or 0),
            minIncrementCents=int(raw.get("minIncrementCents", 0) or 0),
            currentPriceCents=int(raw.get("currentPriceCents", 0) or 0),
            bidCount=int(raw.get("bidCount", 0) or 0),
            endTime=str(raw.get("endTime", "") or ""),
            sellerId=str(raw.get("sellerId", "") or ""),
            sellerName=str(raw.get("sellerName", "") or ""),
            createdAt=str(raw.get("createdAt", "") or ""),
            updatedAt=str(raw.get("updatedAt", "") or ""),
            rejectReason=str(raw.get("rejectReason", "") or ""),
            highestBidderId=str(raw.get("highestBidderId", "") or ""),
            highestBidderName=str(raw.get("highestBidderName", "") or ""),
            coverText=str(raw.get("coverText", "") or ""),
            bids=bids,
        )


@dataclass
class ItemListResponse:
    """商品列表响应。"""

    items: list[ItemCard]
    total: int
    page: int
    pageSize: int
    totalPages: int
    filters: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "items": [item.to_dict() for item in self.items],
            "total": int(self.total),
            "page": int(self.page),
            "pageSize": int(self.pageSize),
            "totalPages": int(self.totalPages),
            "filters": dict(self.filters),
        }


@dataclass
class ItemDetailResponse:
    """商品详情响应。"""

    item: ItemDetail
    bids: list[BidRecord] = field(default_factory=list)
    canBid: bool = False
    viewerRole: str = ""

    def to_dict(self) -> dict:
        payload = self.item.to_dict()
        payload["bids"] = [bid.to_dict() for bid in self.bids]
        payload["canBid"] = bool(self.canBid)
        payload["viewerRole"] = self.viewerRole
        return payload


def build_item_card(raw: dict, seller_name: str = "") -> ItemCard:
    """从原始商品记录构造卡片模型。"""
    category = str(raw.get("category", "OTHER") or "OTHER")
    status = str(raw.get("status", "PENDING") or "PENDING")
    start_price = int(raw.get("startPriceCents", 0) or 0)
    current_price = int(raw.get("currentPriceCents", start_price) or start_price)
    return ItemCard(
        id=str(raw.get("id", "")),
        title=str(raw.get("title", "") or ""),
        category=category,
        categoryLabel=CATEGORY_LABELS.get(category, category),
        status=status,
        statusLabel=STATUS_LABELS.get(status, status),
        startPriceCents=start_price,
        minIncrementCents=int(raw.get("minIncrementCents", 0) or 0),
        currentPriceCents=current_price,
        bidCount=int(raw.get("bidCount", 0) or 0),
        endTime=str(raw.get("endTime", "") or ""),
        sellerId=str(raw.get("sellerId", "") or ""),
        sellerName=seller_name or str(raw.get("sellerName", "") or ""),
        createdAt=str(raw.get("createdAt", "") or ""),
        coverText=CATEGORY_LABELS.get(category, category),
    )


def build_item_detail(
    raw: dict, seller_name: str = "", bids: list[dict] | None = None
) -> ItemDetail:
    """从原始商品记录构造详情模型。"""
    category = str(raw.get("category", "OTHER") or "OTHER")
    status = str(raw.get("status", "PENDING") or "PENDING")
    start_price = int(raw.get("startPriceCents", 0) or 0)
    current_price = int(raw.get("currentPriceCents", start_price) or start_price)
    bid_records = [BidRecord.from_dict(b) for b in (bids or []) if isinstance(b, dict)]
    return ItemDetail(
        id=str(raw.get("id", "")),
        title=str(raw.get("title", "") or ""),
        description=str(raw.get("description", "") or ""),
        category=category,
        categoryLabel=CATEGORY_LABELS.get(category, category),
        status=status,
        statusLabel=STATUS_LABELS.get(status, status),
        startPriceCents=start_price,
        minIncrementCents=int(raw.get("minIncrementCents", 0) or 0),
        currentPriceCents=current_price,
        bidCount=int(raw.get("bidCount", 0) or len(bid_records)),
        endTime=str(raw.get("endTime", "") or ""),
        sellerId=str(raw.get("sellerId", "") or ""),
        sellerName=seller_name or str(raw.get("sellerName", "") or ""),
        createdAt=str(raw.get("createdAt", "") or ""),
        updatedAt=str(raw.get("updatedAt", "") or ""),
        rejectReason=str(raw.get("rejectReason", "") or ""),
        highestBidderId=str(raw.get("highestBidderId", "") or ""),
        highestBidderName=str(raw.get("highestBidderName", "") or ""),
        coverText=CATEGORY_LABELS.get(category, category),
        bids=bid_records,
    )
