# acceptance: AC-1
"""M3「商品浏览、筛选与详情」模块级验收测试（不启动应用服务）。

只调用 docs/design-m3.md 的 public_api 声明的入口：
  - src.m3.service.list_items(...)
  - src.m3.service.get_item_detail(...)
  - src.api.m3.handle_request(method, path, query, body, session, data_dir, now)
  - src.m3.models.{ItemCard, ItemDetail, BidRecord, ItemListResponse, ItemDetailResponse}

数据隔离：所有用例使用 tmp_path 下的临时数据目录，绝不读写工作区 data/db.json。
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# 固定业务时间（APP_NOW）与种子数据
# ---------------------------------------------------------------------------
NOW = "2025-06-01T00:00:00.000Z"


def _iso(delta_hours: int) -> str:
    base = datetime(2025, 6, 1, 0, 0, 0, tzinfo=timezone.utc)
    return (base + timedelta(hours=delta_hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _seed_db() -> dict:
    """按项目数据文件格式构造隔离种子数据（临时目录，不触碰工作区 data/db.json）。"""
    return {
        "meta": {
            "schemaVersion": 1,
            "appName": "校园二手商品竞价交易平台",
            "currency": "CNY",
            "amountUnit": "cent",
            "timezone": "Asia/Shanghai",
            "createdAt": "2025-01-01T00:00:00.000Z",
            "updatedAt": "2025-01-01T00:00:00.000Z",
        },
        "users": [
            {
                "id": "u_admin",
                "username": "admin",
                "password": "admin123",
                "name": "平台管理员",
                "role": "ADMIN",
                "studentNo": None,
                "createdAt": "2025-01-01T00:00:00.000Z",
            },
            {
                "id": "u_student_a",
                "username": "studentA",
                "password": "student123",
                "name": "张小明",
                "role": "STUDENT",
                "studentNo": "2021010101",
                "createdAt": "2025-01-01T00:00:00.000Z",
            },
            {
                "id": "u_student_b",
                "username": "studentB",
                "password": "student123",
                "name": "李小红",
                "role": "STUDENT",
                "studentNo": "2021010102",
                "createdAt": "2025-01-01T00:00:00.000Z",
            },
        ],
        "items": [
            {
                "id": "i_book_1",
                "title": "高等数学（第七版）上册",
                "description": "同济版高等数学，九成新，无笔记。",
                "category": "BOOK",
                "sellerId": "u_student_a",
                "startPriceCents": 1000,
                "minIncrementCents": 100,
                "currentPriceCents": 1000,
                "bidCount": 0,
                "status": "BIDDING",
                "endTime": _iso(24),
                "rejectReason": None,
                "winnerId": None,
                "createdAt": _iso(-1),
                "updatedAt": _iso(-1),
            },
            {
                "id": "i_book_2",
                "title": "线性代数 同济版",
                "description": "线性代数教材，附习题册。",
                "category": "BOOK",
                "sellerId": "u_student_b",
                "startPriceCents": 2000,
                "minIncrementCents": 200,
                "currentPriceCents": 2000,
                "bidCount": 0,
                "status": "BIDDING",
                "endTime": _iso(48),
                "rejectReason": None,
                "winnerId": None,
                "createdAt": _iso(-2),
                "updatedAt": _iso(-2),
            },
            {
                "id": "i_phone_1",
                "title": "二手蓝牙耳机",
                "description": "使用半年，音质正常，配件齐全。",
                "category": "ELECTRONICS",
                "sellerId": "u_student_b",
                "startPriceCents": 5000,
                "minIncrementCents": 500,
                "currentPriceCents": 5000,
                "bidCount": 0,
                "status": "BIDDING",
                "endTime": _iso(12),
                "rejectReason": None,
                "winnerId": None,
                "createdAt": _iso(-3),
                "updatedAt": _iso(-3),
            },
            {
                "id": "i_lamp_1",
                "title": "宿舍小台灯",
                "description": "护眼台灯，三档亮度。",
                "category": "DAILY",
                "sellerId": "u_student_a",
                "startPriceCents": 3000,
                "minIncrementCents": 300,
                "currentPriceCents": 3000,
                "bidCount": 0,
                "status": "PENDING",
                "endTime": _iso(72),
                "rejectReason": None,
                "winnerId": None,
                "createdAt": _iso(-4),
                "updatedAt": _iso(-4),
            },
            {
                "id": "i_umbrella_1",
                "title": "破损的雨伞",
                "description": "伞骨断裂，仅作配件出售。",
                "category": "OTHER",
                "sellerId": "u_student_b",
                "startPriceCents": 500,
                "minIncrementCents": 100,
                "currentPriceCents": 500,
                "bidCount": 0,
                "status": "REJECTED",
                "endTime": _iso(72),
                "rejectReason": "图片与描述不符",
                "winnerId": None,
                "createdAt": _iso(-5),
                "updatedAt": _iso(-5),
            },
        ],
        "bids": [
            {
                "id": "b_1",
                "itemId": "i_book_1",
                "bidderId": "u_student_b",
                "bidderName": "李小红",
                "amountCents": 1100,
                "createdAt": _iso(-1),
            }
        ],
        "extensions": [],
        "orders": [],
        "reviews": [],
        "disputes": [],
        "audits": [],
        "sessions": [],
        "auctionScans": [],
    }


@pytest.fixture()
def data_dir(tmp_path: Path) -> str:
    """临时数据目录，写入契约格式的 db.json。"""
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    (root / "db.json").write_text(
        json.dumps(_seed_db(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return str(root)


def _as_mapping(obj):
    """兼容 dict / dataclass / pydantic / 带 to_dict 的普通类。"""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if hasattr(obj, "dict") and callable(getattr(obj, "dict")):
        return obj.dict()
    import dataclasses

    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    return {k: v for k, v in vars(obj).items() if not k.startswith("_")}


def _field(obj, name):
    """读取字段：优先属性访问，其次映射访问。"""
    if isinstance(obj, dict):
        return obj[name]
    if hasattr(obj, name):
        return getattr(obj, name)
    mapping = _as_mapping(obj)
    return mapping[name]


def _handle(method, path, query=None, session=None, data_dir=None, now=NOW):
    from src.api.m3 import handle_request

    result = handle_request(
        method=method,
        path=path,
        query=query,
        body=None,
        session=session,
        data_dir=data_dir,
        now=now,
    )
    assert isinstance(result, tuple) and len(result) == 2, (
        "handle_request 必须返回 (status, body) 二元组"
    )
    status, body = result
    return status, body


# ---------------------------------------------------------------------------
# AC-1: M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）
# ---------------------------------------------------------------------------


def test_ac1_list_items_filters_and_paginates(data_dir):
    """list_items 公开 service 入口：筛选 + 排序 + 分页返回契约字段。"""
    from src.m3.service import list_items

    resp = list_items(
        keyword="数学",
        category="BOOK",
        min_price_cents=0,
        max_price_cents=5000,
        status="BIDDING",
        sort="endTimeAsc",
        page=1,
        page_size=12,
        data_dir=data_dir,
        now=NOW,
    )
    payload = _as_mapping(resp)

    assert set(
        ["items", "page", "pageSize", "total", "totalPages"]
    ).issubset(payload.keys())
    assert payload["page"] == 1
    assert payload["pageSize"] == 12
    assert payload["total"] == 1
    assert payload["totalPages"] == 1

    items = payload["items"]
    assert len(items) == 1
    card = items[0]
    for field_name in (
        "id",
        "title",
        "category",
        "status",
        "startPriceCents",
        "currentPriceCents",
        "minIncrementCents",
        "bidCount",
        "endTime",
        "createdAt",
    ):
        assert field_name in _as_mapping(card), f"ItemCard 缺少字段 {field_name}"

    assert _field(card, "id") == "i_book_1"
    assert _field(card, "category") == "BOOK"
    assert _field(card, "status") == "BIDDING"
    assert isinstance(_field(card, "currentPriceCents"), int)
    assert 0 <= _field(card, "currentPriceCents") <= 5000


def test_ac1_list_items_rejects_invalid_page(data_dir):
    """非法分页 page=0 返回 400。"""
    from src.m3.service import list_items

    with pytest.raises(Exception):
        list_items(page=0, data_dir=data_dir, now=NOW)


def test_ac1_list_items_rejects_inverted_price_range(data_dir):
    """minPriceCents > maxPriceCents 返回 400。"""
    from src.m3.service import list_items

    with pytest.raises(Exception):
        list_items(
            min_price_cents=5000, max_price_cents=1000, data_dir=data_dir, now=NOW
        )


def test_ac1_handle_get_items_ok(data_dir):
    """handle_request GET /api/items 合法筛选返回 200 且结果满足条件。"""
    status, body = _handle(
        "GET",
        "/api/items",
        query={
            "keyword": "书",
            "category": "BOOK",
            "minPriceCents": 0,
            "maxPriceCents": 5000,
            "status": "BIDDING",
            "sort": "endTimeAsc",
            "page": 1,
            "pageSize": 12,
        },
        session={"userId": "u_student_a", "role": "STUDENT"},
        data_dir=data_dir,
    )

    assert status == 200
    payload = _as_mapping(body)
    assert set(
        ["items", "page", "pageSize", "total", "totalPages"]
    ).issubset(payload.keys())
    assert payload["page"] == 1
    assert payload["pageSize"] == 12

    for card in payload["items"]:
        assert _field(card, "category") == "BOOK"
        assert _field(card, "status") == "BIDDING"
        assert 0 <= _field(card, "currentPriceCents") <= 5000


def test_ac1_handle_get_items_invalid_page_returns_400(data_dir):
    """handle_request GET /api/items?page=0 返回 400。"""
    status, body = _handle(
        "GET",
        "/api/items",
        query={"page": 0},
        session={"userId": "u_student_a", "role": "STUDENT"},
        data_dir=data_dir,
    )
    assert status == 400
    assert isinstance(_as_mapping(body), dict)


def test_ac1_handle_get_items_invalid_price_range_returns_400(data_dir):
    """handle_request GET /api/items?minPriceCents=5000&maxPriceCents=1000 返回 400。"""
    status, body = _handle(
        "GET",
        "/api/items",
        query={"minPriceCents": 5000, "maxPriceCents": 1000},
        session={"userId": "u_student_a", "role": "STUDENT"},
        data_dir=data_dir,
    )
    assert status == 400
    assert isinstance(_as_mapping(body), dict)


def test_ac1_get_item_detail_service(data_dir):
    """get_item_detail 公开 service 入口返回商品详情、出价记录与可出价信息。"""
    from src.m3.service import get_item_detail

    resp = get_item_detail(
        item_id="i_book_1",
        viewer_id="u_student_b",
        viewer_role="STUDENT",
        data_dir=data_dir,
        now=NOW,
    )
    payload = _as_mapping(resp)

    assert set(
        ["item", "bids", "bidCount", "canBid", "minNextBidCents"]
    ).issubset(payload.keys())

    item = payload["item"]
    for field_name in (
        "id",
        "title",
        "description",
        "category",
        "status",
        "startPriceCents",
        "currentPriceCents",
        "minIncrementCents",
        "bidCount",
        "endTime",
        "createdAt",
        "sellerId",
        "sellerName",
        "rejectReason",
        "highestBidderId",
        "highestBidderName",
    ):
        assert field_name in _as_mapping(item), f"ItemDetail 缺少字段 {field_name}"

    assert _field(item, "id") == "i_book_1"
    assert _field(item, "status") == "BIDDING"
    assert isinstance(_field(item, "currentPriceCents"), int)
    assert payload["bidCount"] == 1
    assert len(payload["bids"]) == 1
    assert isinstance(payload["canBid"], bool)
    assert isinstance(payload["minNextBidCents"], int)
    assert payload["minNextBidCents"] > 0


def test_ac1_handle_get_item_detail_ok(data_dir):
    """handle_request GET /api/items/{id} 返回 200 及详情结构。"""
    status, body = _handle(
        "GET",
        "/api/items/i_book_1",
        session={"userId": "u_student_b", "role": "STUDENT"},
        data_dir=data_dir,
    )
    assert status == 200
    payload = _as_mapping(body)
    assert set(
        ["item", "bids", "bidCount", "canBid", "minNextBidCents"]
    ).issubset(payload.keys())
    assert _field(payload["item"], "id") == "i_book_1"


def test_ac1_handle_get_item_detail_not_found(data_dir):
    """handle_request GET /api/items/{id} 不存在返回 404。"""
    status, body = _handle(
        "GET",
        "/api/items/i_not_exists",
        session={"userId": "u_student_b", "role": "STUDENT"},
        data_dir=data_dir,
    )
    assert status == 404
    assert isinstance(_as_mapping(body), dict)
