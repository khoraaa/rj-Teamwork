"""AC-1：M7 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只调用设计文档 public_api 中声明的公开入口：
  - src.m7.service.create_review(order_id, actor_id, actor_role, rating, content,
                                 data_dir=None, now=None)
  - src.m7.service.create_dispute(order_id, actor_id, actor_role, reason,
                                  data_dir=None, now=None)
  - src.m7.service.list_disputes(actor_role, status=None, data_dir=None)
  - src.m7.service.get_dispute(dispute_id, actor_role, data_dir=None)
  - src.m7.service.resolve_dispute(dispute_id, actor_id, actor_role, decision,
                                   data_dir=None, now=None)
  - src.api.m7.handle_request(method, path, body=None, session=None,
                              data_dir=None, now=None) -> tuple[int, dict]

不 import src.app，不启动 HTTP 服务；数据隔离在 tmp_path 临时目录，
不读写工作区 data/db.json。
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from datetime import datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.m7 import models as m7_models
from src.m7 import service as m7_service
from src.api.m7 import handle_request as m7_handle_request

ADMIN_ID = "u_admin"
SELLER_ID = "u_student_a"
BUYER_ID = "u_student_b"
OTHER_ID = "u_student_c"

ORDER_PAID = "o_paid_1"
ORDER_PAID_2 = "o_paid_2"
ORDER_PAID_3 = "o_paid_3"
ORDER_PENDING = "o_pending_1"
ITEM_ID = "i_7001"

# 业务时间统一使用 APP_NOW（通过 now 参数注入），避免依赖真实系统时间。
NOW = "2030-01-01T00:00:00.000Z"
NOW_LATER = "2030-01-01T01:00:00.000Z"
AMOUNT_CENTS = 3000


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


def _item(item_id=ITEM_ID, seller_id=SELLER_ID, winner_id=BUYER_ID):
    return {
        "id": item_id,
        "title": "高等数学（第七版）上册",
        "description": "同济大学版高等数学上册，九成新，无笔记。",
        "category": "BOOK",
        "sellerId": seller_id,
        "startPriceCents": 1000,
        "minIncrementCents": 100,
        "currentPriceCents": AMOUNT_CENTS,
        "bidCount": 2,
        "status": "SOLD",
        "endTime": "2029-12-31T00:00:00.000Z",
        "rejectReason": None,
        "winnerId": winner_id,
        "createdAt": NOW,
        "updatedAt": NOW,
    }


def _order(order_id, status, item_id=ITEM_ID):
    return {
        "id": order_id,
        "itemId": item_id,
        "buyerId": BUYER_ID,
        "sellerId": SELLER_ID,
        "amountCents": AMOUNT_CENTS,
        "status": status,
        "createdAt": NOW,
        "paidAt": NOW if status in ("PAID", "REFUNDED", "COMPLETED") else None,
    }


def _write_db(data_dir):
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
            _user(ADMIN_ID, "admin", "平台管理员", role="ADMIN"),
            _user(SELLER_ID, "studentA", "张小明", student_no="2021010101"),
            _user(BUYER_ID, "studentB", "李小红", student_no="2021010102"),
            _user(OTHER_ID, "studentC", "王小刚", student_no="2021010103"),
        ],
        "items": [_item()],
        "bids": [],
        "extensions": [],
        "orders": [
            _order(ORDER_PAID, "PAID"),
            _order(ORDER_PAID_2, "PAID"),
            _order(ORDER_PAID_3, "PAID"),
            _order(ORDER_PENDING, "PENDING_PAYMENT"),
        ],
        "reviews": [],
        "disputes": [],
        "audits": [],
        "sessions": [],
        "auctionScans": [],
    }
    path = os.path.join(str(data_dir), "db.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=2)
    return path


def _read_db(data_dir):
    path = os.path.join(str(data_dir), "db.json")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


@pytest.fixture()
def data_dir(tmp_path):
    _write_db(tmp_path)
    return str(tmp_path)


# --------------------------------------------------------------------------
# AC-1：M7 公开接口在独立测试中可完成核心行为（不启动应用服务）
# --------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_case(data_dir):
    assert m7_models is not None

    # 1) 买家对已支付订单评价：rating=5、content="很好" -> 成功且落盘
    review = m7_service.create_review(
        ORDER_PAID,
        BUYER_ID,
        "STUDENT",
        5,
        "很好",
        data_dir=data_dir,
        now=NOW,
    )
    review_payload = _payload_of(review)
    if isinstance(review_payload, dict) and review_payload.get("review") is not None:
        review_payload = review_payload["review"]
    assert _field(review_payload, "orderId") == ORDER_PAID
    assert _field(review_payload, "rating") == 5
    assert _field(review_payload, "content") == "很好"

    # 2) 买家对已支付订单发起争议 -> status=OPEN
    dispute = m7_service.create_dispute(
        ORDER_PAID,
        BUYER_ID,
        "STUDENT",
        "商品与描述不符",
        data_dir=data_dir,
        now=NOW,
    )
    dispute_payload = _payload_of(dispute)
    if isinstance(dispute_payload, dict) and dispute_payload.get("dispute") is not None:
        dispute_payload = dispute_payload["dispute"]
    dispute_id = _field(dispute_payload, "id")
    assert _field(dispute_payload, "status") == "OPEN"
    assert _field(dispute_payload, "orderId") == ORDER_PAID

    # 3) 管理员查询争议列表与单条详情
    listed = m7_service.list_disputes("ADMIN", data_dir=data_dir)
    listed_payload = _payload_of(listed)
    assert "disputes" in listed_payload, (
        f"list_disputes 返回值缺少 disputes 字段，实际键: {sorted(listed_payload)}"
    )
    assert any(
        _field(d, "id") == dispute_id for d in listed_payload["disputes"]
    )

    detail = m7_service.get_dispute(dispute_id, "ADMIN", data_dir=data_dir)
    detail_payload = _payload_of(detail)
    assert _field(detail_payload, "id") == dispute_id

    # 4) 管理员裁决 REFUND -> 争议 RESOLVED、订单 REFUNDED
    resolved = m7_service.resolve_dispute(
        dispute_id,
        ADMIN_ID,
        "ADMIN",
        "REFUND",
        data_dir=data_dir,
        now=NOW_LATER,
    )
    resolved_payload = _payload_of(resolved)
    resolved_dispute = resolved_payload["dispute"]
    resolved_order = resolved_payload["order"]
    assert _field(resolved_dispute, "status") == "RESOLVED"
    assert _field(resolved_order, "status") == "REFUNDED"

    # 5) 数据落盘校验（隔离临时数据文件）
    db = _read_db(data_dir)
    assert len(db["reviews"]) == 1
    assert len(db["disputes"]) == 1
    stored_order = next(o for o in db["orders"] if o["id"] == ORDER_PAID)
    assert stored_order["status"] == "REFUNDED"
    assert isinstance(stored_order["amountCents"], int)

    # 6) HTTP 层公开 handler：非买家评价返回 403
    status, body = m7_handle_request(
        "POST",
        f"/api/orders/{ORDER_PAID_2}/reviews",
        body={"rating": 5, "content": "很好"},
        session={"userId": OTHER_ID, "role": "STUDENT"},
        data_dir=data_dir,
        now=NOW,
    )
    assert status == 403, f"非买家评价应返回 403，实际 {status}，响应体: {body!r}"
