"""AC-1：M4 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只调用设计文档 public_api 中声明的公开入口：
  - src.m4.service.place_bid(item_id, bidder_id, amount_cents, data_dir=None, now=None)
  - src.m4.service.list_bids(item_id, data_dir=None, now=None)
  - src.m4.models.Bid / Item / BidListResponse / BidCreateResponse
不 import src.app，不启动 HTTP 服务，数据隔离在 tmp_path 临时目录。
"""

import dataclasses
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.m4 import models as m4_models
from src.m4 import service as m4_service

SELLER_ID = "u_student_a"
BIDDER_B = "u_student_b"
BIDDER_C = "u_student_c"
ITEM_ID = "i_1001"

# 业务时间固定为 T；商品结束时间取 T + 1 天，避免依赖真实系统时间。
NOW = "2030-01-01T00:00:00.000Z"
END_TIME = "2030-01-02T00:00:00.000Z"


# --------------------------------------------------------------------------
# 通用辅助：兼容 dict / dataclass / 普通类 / pydantic 的映射转换
# --------------------------------------------------------------------------
def _as_mapping(obj):
    if isinstance(obj, dict):
        return obj
    for attr in ("model_dump", "to_dict", "dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                value = fn()
            except TypeError:
                continue
            if isinstance(value, dict):
                return value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise AssertionError(f"无法把 {type(obj)!r} 转换为映射，实际值: {obj!r}")


def _field(obj, name):
    """读取字段：优先属性访问，其次映射访问。"""
    if isinstance(obj, dict):
        assert name in obj, f"响应缺少字段 {name!r}，实际字段: {sorted(obj)}"
        return obj[name]
    if hasattr(obj, name):
        return getattr(obj, name)
    mapping = _as_mapping(obj)
    assert name in mapping, f"响应缺少字段 {name!r}，实际字段: {sorted(mapping)}"
    return mapping[name]


def _status_of(result):
    """从 place_bid 返回值中取出 HTTP 语义状态码。

    设计约定 service 返回 dict；若实现返回带 status 属性的对象也兼容。
    """
    if isinstance(result, dict):
        for key in ("status", "status_code", "http_status"):
            if key in result:
                return result[key]
        raise AssertionError(f"place_bid 返回值缺少状态码字段，实际键: {sorted(result)}")
    for key in ("status", "status_code", "http_status"):
        if hasattr(result, key):
            return getattr(result, key)
    raise AssertionError(f"place_bid 返回值无法取出状态码: {result!r}")


def _payload_of(result):
    """取出响应体：dict 时优先 body/data，其次自身。"""
    if isinstance(result, dict):
        for key in ("body", "data", "payload"):
            value = result.get(key)
            if isinstance(value, dict) or value is not None and not isinstance(
                value, (int, str, bool)
            ):
                return value
        return result
    return result


def _bids_of(list_result):
    """从 list_bids 返回值中取出 bids 数组。"""
    payload = _payload_of(list_result)
    if isinstance(payload, dict) and "bids" in payload:
        return payload["bids"]
    if isinstance(list_result, dict) and "bids" in list_result:
        return list_result["bids"]
    if isinstance(list_result, (list, tuple)):
        return list(list_result)
    raise AssertionError(f"list_bids 返回值中找不到 bids 数组: {list_result!r}")


def _amount_of(bid):
    return _field(bid, "amountCents")


# --------------------------------------------------------------------------
# 隔离数据目录：按契约字段格式写入临时数据文件（不触碰工作区 data/db.json）
# --------------------------------------------------------------------------
def _item(
    item_id=ITEM_ID,
    seller_id=SELLER_ID,
    status="BIDDING",
    start_price_cents=1000,
    min_increment_cents=100,
    end_time=END_TIME,
):
    return {
        "id": item_id,
        "sellerId": seller_id,
        "title": "高等数学（第七版）上册",
        "description": "同济大学版高等数学上册，九成新，无笔记。",
        "category": "BOOK",
        "startPriceCents": start_price_cents,
        "minIncrementCents": min_increment_cents,
        "currentPriceCents": start_price_cents,
        "bidCount": 0,
        "highestBidderId": None,
        "endTime": end_time,
        "status": status,
        "rejectReason": None,
        "createdAt": NOW,
        "updatedAt": NOW,
    }


def _write_db(data_dir, items):
    os.makedirs(str(data_dir), exist_ok=True)
    db = {
        "meta": {
            "schemaVersion": 1,
            "appName": "校园二手商品竞价交易平台",
            "currency": "CNY",
            "amountUnit": "cent",
            "timezone": "Asia/Shanghai",
            "createdAt": NOW,
            "updatedAt": NOW,
        },
        "users": [
            {
                "id": "u_admin",
                "username": "admin",
                "password": "admin123",
                "name": "平台管理员",
                "role": "ADMIN",
                "studentNo": None,
                "createdAt": NOW,
            },
            {
                "id": SELLER_ID,
                "username": "studentA",
                "password": "student123",
                "name": "张小明",
                "role": "STUDENT",
                "studentNo": "2021010101",
                "createdAt": NOW,
            },
            {
                "id": BIDDER_B,
                "username": "studentB",
                "password": "student123",
                "name": "李小红",
                "role": "STUDENT",
                "studentNo": "2021010102",
                "createdAt": NOW,
            },
            {
                "id": BIDDER_C,
                "username": "studentC",
                "password": "student123",
                "name": "王小刚",
                "role": "STUDENT",
                "studentNo": "2021010103",
                "createdAt": NOW,
            },
        ],
        "items": list(items),
        "bids": [],
        "extensions": [],
        "orders": [],
        "reviews": [],
        "disputes": [],
        "audits": [],
        "sessions": [],
        "auctionScans": [],
    }
    path = os.path.join(str(data_dir), "db.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=2)
    return str(data_dir)


@pytest.fixture()
def data_dir(tmp_path):
    """隔离的数据目录，含一个可出价的 BIDDING 商品。"""
    return _write_db(tmp_path, [_item()])


# --------------------------------------------------------------------------
# AC-1：核心行为（不启动应用服务）
# --------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_case(data_dir):
    """首次出价可等于起拍价，之后至少为当前价加最小加价幅度；列表按金额升序返回。"""
    # 首次出价等于起拍价 1000 分 -> 201
    first = m4_service.place_bid(
        ITEM_ID, BIDDER_B, 1000, data_dir=data_dir, now=NOW
    )
    assert _status_of(first) == 201

    created = _field(_payload_of(first), "bid")
    assert _amount_of(created) == 1000
    assert _field(created, "itemId") == ITEM_ID
    assert _field(created, "bidderId") == BIDDER_B
    assert isinstance(_field(created, "createdAt"), str) and _field(created, "createdAt")

    # 出价后的商品：当前价 1000、出价次数 1、最高出价者为 B
    item_after_first = _field(_payload_of(first), "item")
    assert _field(item_after_first, "currentPriceCents") == 1000
    assert _field(item_after_first, "bidCount") == 1
    assert _field(item_after_first, "highestBidderId") == BIDDER_B

    # 1050 分 < 1000 + 100 -> 409
    too_low = m4_service.place_bid(
        ITEM_ID, BIDDER_C, 1050, data_dir=data_dir, now=NOW
    )
    assert _status_of(too_low) == 409

    # 1100 分 = 1000 + 100 -> 201
    second = m4_service.place_bid(
        ITEM_ID, BIDDER_C, 1100, data_dir=data_dir, now=NOW
    )
    assert _status_of(second) == 201
    assert _amount_of(_field(_payload_of(second), "bid")) == 1100
    item_after_second = _field(_payload_of(second), "item")
    assert _field(item_after_second, "currentPriceCents") == 1100
    assert _field(item_after_second, "bidCount") == 2
    assert _field(item_after_second, "highestBidderId") == BIDDER_C

    # 查询出价记录：两条，金额分别为 1000、1100，按 amountCents 升序
    listed = m4_service.list_bids(ITEM_ID, data_dir=data_dir, now=NOW)
    bids = _bids_of(listed)
    assert [_amount_of(b) for b in bids] == [1000, 1100]
    payload = _payload_of(listed)
    if isinstance(payload, dict) and "itemId" in payload:
        assert payload["itemId"] == ITEM_ID
    assert all(isinstance(_amount_of(b), int) for b in bids)


# acceptance: AC-1
def test_ac1_public_models_expose_contract_fields():
    """公开模型类可独立使用，字段名与设计契约一致（不启动应用服务）。"""
    bid = m4_models.Bid(
        id="b_1",
        itemId=ITEM_ID,
        bidderId=BIDDER_B,
        amountCents=1000,
        createdAt=NOW,
    )
    assert _field(bid, "id") == "b_1"
    assert _field(bid, "itemId") == ITEM_ID
    assert _field(bid, "bidderId") == BIDDER_B
    assert _field(bid, "amountCents") == 1000
    assert _field(bid, "createdAt") == NOW

    item = m4_models.Item(**_item())
    assert _field(item, "id") == ITEM_ID
    assert _field(item, "sellerId") == SELLER_ID
    assert _field(item, "startPriceCents") == 1000
    assert _field(item, "minIncrementCents") == 100
    assert _field(item, "currentPriceCents") == 1000
    assert _field(item, "bidCount") == 0
    assert _field(item, "highestBidderId") is None
    assert _field(item, "status") == "BIDDING"
    assert _field(item, "endTime") == END_TIME

    list_resp = m4_models.BidListResponse(itemId=ITEM_ID, bids=[bid])
    assert _field(list_resp, "itemId") == ITEM_ID
    assert [_amount_of(b) for b in _field(list_resp, "bids")] == [1000]

    create_resp = m4_models.BidCreateResponse(bid=bid, item=item)
    assert _amount_of(_field(create_resp, "bid")) == 1000
    assert _field(_field(create_resp, "item"), "id") == ITEM_ID


# acceptance: AC-1
def test_ac1_seller_cannot_bid_on_own_item(tmp_path):
    """卖家对自己的商品出价返回 403（核心异常分支，独立调用 service）。"""
    data_dir = _write_db(tmp_path, [_item()])
    result = m4_service.place_bid(
        ITEM_ID, SELLER_ID, 1000, data_dir=data_dir, now=NOW
    )
    assert _status_of(result) == 403


# acceptance: AC-1
def test_ac1_item_not_biddable_status_returns_409(tmp_path):
    """未审核（PENDING）商品不能出价，返回 409。"""
    data_dir = _write_db(tmp_path, [_item(status="PENDING")])
    result = m4_service.place_bid(
        ITEM_ID, BIDDER_B, 1000, data_dir=data_dir, now=NOW
    )
    assert _status_of(result) == 409


# acceptance: AC-1
def test_ac1_bid_after_end_time_returns_409(tmp_path):
    """业务时间到达结束时间（now == endTime）视为已结束，出价返回 409。"""
    data_dir = _write_db(tmp_path, [_item()])
    result = m4_service.place_bid(
        ITEM_ID, BIDDER_B, 1000, data_dir=data_dir, now=END_TIME
    )
    assert _status_of(result) == 409


# acceptance: AC-1
def test_ac1_list_bids_empty_and_ordered(tmp_path):
    """list_bids 返回 BidListResponse 结构，bids 按 amountCents 升序。"""
    data_dir = _write_db(tmp_path, [_item()])

    empty = m4_service.list_bids(ITEM_ID, data_dir=data_dir, now=NOW)
    assert _bids_of(empty) == []

    assert _status_of(
        m4_service.place_bid(ITEM_ID, BIDDER_B, 1000, data_dir=data_dir, now=NOW)
    ) == 201
    later = (datetime.fromisoformat(NOW.replace("Z", "+00:00")) + timedelta(seconds=30))
    later_iso = later.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    assert _status_of(
        m4_service.place_bid(
            ITEM_ID, BIDDER_C, 1200, data_dir=data_dir, now=later_iso
        )
    ) == 201

    listed = m4_service.list_bids(ITEM_ID, data_dir=data_dir, now=later_iso)
    bids = _bids_of(listed)
    assert [_amount_of(b) for b in bids] == [1000, 1200]
    # createdAt 为 ISO 8601 字符串，解析后应非递减
    parsed = [
        datetime.fromisoformat(_field(b, "createdAt").replace("Z", "+00:00"))
        for b in bids
    ]
    assert parsed[0] <= parsed[1]
