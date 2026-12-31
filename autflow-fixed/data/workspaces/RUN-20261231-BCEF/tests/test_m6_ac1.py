"""AC-1：M6 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只调用设计文档 public_api 中声明的公开入口：
  - src.m6.service.create_order(user_id, item_id, data_dir=None, now=None)
  - src.m6.service.get_order(user_id, order_id, data_dir=None)
  - src.m6.service.list_orders(user_id, status=None, page=1, page_size=20, data_dir=None)
  - src.m6.service.pay_order(user_id, order_id, payment_method="SIMULATED", data_dir=None, now=None)
  - src.m6.service.cancel_expired_orders(data_dir=None, now=None)
  - src.m6.models.Order / OrderListResponse / OrderCreateRequest / OrderPayRequest

不 import src.app，不启动 HTTP 服务；数据隔离在 tmp_path 临时目录，
不读写工作区 data/db.json。
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from datetime import datetime, timedelta

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.m6 import models as m6_models
from src.m6 import service as m6_service

SELLER_ID = "u_student_a"
BUYER_ID = "u_student_b"
OTHER_ID = "u_student_c"
ITEM_ID = "i_2001"
ITEM_ID_2 = "i_2002"

# 业务时间统一使用 APP_NOW（通过 now 参数注入），避免依赖真实系统时间。
NOW = "2030-01-01T00:00:00.000Z"
END_TIME = "2030-01-02T00:00:00.000Z"
WIN_AMOUNT_CENTS = 3000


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


def _payload_of(result):
    """取出响应体：dict 时优先 body/data/payload，其次自身。"""
    if isinstance(result, dict):
        for key in ("body", "data", "payload"):
            value = result.get(key)
            if isinstance(value, dict):
                return value
        return result
    return result


def _order_of(result):
    """从 create_order / get_order / pay_order 的返回值中取出 Order 字段容器。"""
    payload = _payload_of(result)
    if isinstance(payload, dict) and payload.get("order") is not None:
        return payload["order"]
    return payload


def _orders_of(list_result):
    """从 list_orders 返回值中取出 items 数组。"""
    payload = _payload_of(list_result)
    assert isinstance(payload, dict), f"list_orders 返回值不是映射: {list_result!r}"
    assert "items" in payload, (
        f"list_orders 返回值缺少 items 字段，实际键: {sorted(payload)}"
    )
    return payload["items"]


def _parse_time(text):
    assert isinstance(text, str) and text.strip(), f"时间字段不是非空字符串: {text!r}"
    normalized = text.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    return datetime.fromisoformat(normalized)


# --------------------------------------------------------------------------
# 隔离数据目录：按契约字段格式写入临时数据文件（不触碰工作区 data/db.json）
# --------------------------------------------------------------------------
def _user(user_id, username, name, role="STUDENT", student_no=None):
    return {
        "id": user_id,
        "username": username,
        "password": "student123",
        "name": name,
        "role": role,
        "studentNo": student_no,
        "createdAt": NOW,
    }


def _closed_item(
    item_id=ITEM_ID,
    seller_id=SELLER_ID,
    winner_id=BUYER_ID,
    current_price_cents=WIN_AMOUNT_CENTS,
    bid_count=2,
):
    """已结束（CLOSED）且存在中标者的商品，可下订单。"""
    return {
        "id": item_id,
        "title": "高等数学（第七版）上册",
        "description": "同济大学版高等数学上册，九成新，无笔记。",
        "category": "BOOK",
        "sellerId": seller_id,
        "startPriceCents": 1000,
        "minIncrementCents": 100,
        "currentPriceCents": current_price_cents,
        "bidCount": bid_count,
        "status": "CLOSED",
        "endTime": END_TIME,
        "rejectReason": None,
        "winnerId": winner_id,
        "createdAt": NOW,
        "updatedAt": NOW,
    }


def _bid(bid_id, item_id, bidder_id, bidder_name, amount_cents, created_at):
    return {
        "id": bid_id,
        "itemId": item_id,
        "bidderId": bidder_id,
        "bidderName": bidder_name,
        "amountCents": amount_cents,
        "createdAt": created_at,
    }


def _write_db(data_dir, items, bids=None):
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
            _user("u_admin", "admin", "平台管理员", role="ADMIN"),
            _user(SELLER_ID, "studentA", "张小明", student_no="2021010101"),
            _user(BUYER_ID, "studentB", "李小红", student_no="2021010102"),
            _user(OTHER_ID, "studentC", "王小刚", student_no="2021010103"),
        ],
        "items": list(items),
        "bids": list(bids or []),
        "extensions": [],
        "orders": [],
        "reviews": [],
        "disputes": [],
        "audits": [],
        "sessions": [],
        "auctionScans": [],
    }
    with open(os.path.join(str(data_dir), "db.json"), "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=2)
    return str(data_dir)


@pytest.fixture
def data_dir(tmp_path):
    """临时数据目录：含一个已关闭且有中标者的商品及其出价记录。"""
    item = _closed_item()
    bids = [
        _bid("b_1", ITEM_ID, OTHER_ID, "王小刚", 2000, "2030-01-01T10:00:00.000Z"),
        _bid(
            "b_2",
            ITEM_ID,
            BUYER_ID,
            "李小红",
            WIN_AMOUNT_CENTS,
            "2030-01-01T11:00:00.000Z",
        ),
    ]
    return _write_db(tmp_path / "m6_data", [item], bids)


@pytest.fixture
def two_items_dir(tmp_path):
    """临时数据目录：两个已关闭且有中标者的商品，用于列表与分页断言。"""
    items = [
        _closed_item(item_id=ITEM_ID),
        _closed_item(item_id=ITEM_ID_2, current_price_cents=5000, bid_count=1),
    ]
    return _write_db(tmp_path / "m6_data_two", items)


# --------------------------------------------------------------------------
# AC-1：公开接口可完成核心行为
# --------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_case(data_dir):
    """M6 公开接口（下单 → 查询 → 列表 → 支付 → 过期扫描）在独立测试中可完成核心行为。"""
    created = m6_service.create_order(BUYER_ID, ITEM_ID, data_dir=data_dir, now=NOW)
    order = _order_of(created)

    order_id = _field(order, "id")
    assert isinstance(order_id, str) and order_id.strip(), f"订单 ID 非法: {order_id!r}"
    assert _field(order, "itemId") == ITEM_ID
    assert _field(order, "buyerId") == BUYER_ID
    assert _field(order, "sellerId") == SELLER_ID
    assert _field(order, "amountCents") == WIN_AMOUNT_CENTS
    assert _field(order, "status") == "PENDING_PAYMENT"

    # paymentDeadline = 创建时 APP_NOW + 24 小时
    deadline = _parse_time(_field(order, "paymentDeadline"))
    created_at = _parse_time(_field(order, "createdAt"))
    assert deadline - created_at == timedelta(hours=24)
    assert _field(order, "paidAt") is None

    # 公开查询接口能读回同一订单
    fetched = _order_of(m6_service.get_order(BUYER_ID, order_id, data_dir=data_dir))
    assert _field(fetched, "id") == order_id
    assert _field(fetched, "status") == "PENDING_PAYMENT"

    # 公开列表接口返回该买家订单
    listed = m6_service.list_orders(BUYER_ID, data_dir=data_dir)
    items = _orders_of(listed)
    assert [_field(o, "id") for o in items] == [order_id]
    assert _field(listed, "total") == 1
    assert _field(listed, "page") == 1
    assert _field(listed, "pageSize") == 20

    # 模拟支付：订单变为 PAID，paidAt 等于支付时 APP_NOW
    pay_now = "2030-01-01T06:00:00.000Z"
    paid = _order_of(
        m6_service.pay_order(BUYER_ID, order_id, data_dir=data_dir, now=pay_now)
    )
    assert _field(paid, "status") == "PAID"
    assert _field(paid, "paidAt") == pay_now

    after_pay = _order_of(m6_service.get_order(BUYER_ID, order_id, data_dir=data_dir))
    assert _field(after_pay, "status") == "PAID"

    # 过期扫描：已支付订单不会被取消
    scan = m6_service.cancel_expired_orders(
        data_dir=data_dir, now="2030-01-05T00:00:00.000Z"
    )
    assert isinstance(scan, dict)
    still_paid = _order_of(m6_service.get_order(BUYER_ID, order_id, data_dir=data_dir))
    assert _field(still_paid, "status") == "PAID"


# acceptance: AC-1
def test_ac1_public_models_expose_contract_fields():
    """公开模型 Order / OrderListResponse / OrderCreateRequest / OrderPayRequest 可用。"""
    order = m6_models.Order(
        id="o_1",
        itemId=ITEM_ID,
        buyerId=BUYER_ID,
        sellerId=SELLER_ID,
        amountCents=WIN_AMOUNT_CENTS,
        status="PENDING_PAYMENT",
        paymentDeadline="2030-01-02T00:00:00.000Z",
        createdAt=NOW,
        paidAt=None,
    )
    assert _field(order, "id") == "o_1"
    assert _field(order, "amountCents") == WIN_AMOUNT_CENTS
    assert _field(order, "paidAt") is None

    listing = m6_models.OrderListResponse(items=[order], total=1, page=1, pageSize=20)
    assert _field(listing, "total") == 1
    assert len(_field(listing, "items")) == 1

    create_req = m6_models.OrderCreateRequest(itemId=ITEM_ID)
    assert _field(create_req, "itemId") == ITEM_ID

    pay_req = m6_models.OrderPayRequest(paymentMethod="SIMULATED")
    assert _field(pay_req, "paymentMethod") == "SIMULATED"


# acceptance: AC-1
def test_ac1_create_order_rejects_second_order_for_same_item(data_dir):
    """同一商品重复下单通过公开接口被拒绝，且不会生成第二张订单。"""
    first = _order_of(
        m6_service.create_order(BUYER_ID, ITEM_ID, data_dir=data_dir, now=NOW)
    )
    first_id = _field(first, "id")

    with pytest.raises(Exception):
        m6_service.create_order(BUYER_ID, ITEM_ID, data_dir=data_dir, now=NOW)

    items = _orders_of(m6_service.list_orders(BUYER_ID, data_dir=data_dir))
    assert [_field(o, "id") for o in items] == [first_id]


# acceptance: AC-1
def test_ac1_pay_order_twice_raises_conflict(data_dir):
    """重复支付通过公开接口被拒绝（409 语义）。"""
    order = _order_of(
        m6_service.create_order(BUYER_ID, ITEM_ID, data_dir=data_dir, now=NOW)
    )
    order_id = _field(order, "id")

    paid = _order_of(
        m6_service.pay_order(
            BUYER_ID, order_id, data_dir=data_dir, now="2030-01-01T06:00:00.000Z"
        )
    )
    assert _field(paid, "status") == "PAID"

    with pytest.raises(Exception):
        m6_service.pay_order(
            BUYER_ID, order_id, data_dir=data_dir, now="2030-01-01T07:00:00.000Z"
        )


# acceptance: AC-1
def test_ac1_cancel_expired_orders_cancels_pending_payment(data_dir):
    """付款期限到期未支付：公开扫描接口把订单置为 CANCELLED。"""
    order = _order_of(
        m6_service.create_order(BUYER_ID, ITEM_ID, data_dir=data_dir, now=NOW)
    )
    order_id = _field(order, "id")

    # 期限为 NOW + 24h，取期限之后的时间扫描
    m6_service.cancel_expired_orders(data_dir=data_dir, now="2030-01-02T00:00:01.000Z")

    after = _order_of(m6_service.get_order(BUYER_ID, order_id, data_dir=data_dir))
    assert _field(after, "status") == "CANCELLED"


# acceptance: AC-1
def test_ac1_list_orders_filters_by_status(two_items_dir):
    """list_orders 支持 status 筛选与分页参数。"""
    first = _order_of(
        m6_service.create_order(BUYER_ID, ITEM_ID, data_dir=two_items_dir, now=NOW)
    )
    second = _order_of(
        m6_service.create_order(
            BUYER_ID,
            ITEM_ID_2,
            data_dir=two_items_dir,
            now="2030-01-01T01:00:00.000Z",
        )
    )
    m6_service.pay_order(
        BUYER_ID,
        _field(first, "id"),
        data_dir=two_items_dir,
        now="2030-01-01T02:00:00.000Z",
    )

    paid_items = _orders_of(
        m6_service.list_orders(BUYER_ID, status="PAID", data_dir=two_items_dir)
    )
    assert [_field(o, "id") for o in paid_items] == [_field(first, "id")]

    pending_items = _orders_of(
        m6_service.list_orders(
            BUYER_ID, status="PENDING_PAYMENT", data_dir=two_items_dir
        )
    )
    assert [_field(o, "id") for o in pending_items] == [_field(second, "id")]

    page = m6_service.list_orders(BUYER_ID, page=1, page_size=1, data_dir=two_items_dir)
    assert _field(page, "total") == 2
    assert len(_orders_of(page)) == 1
