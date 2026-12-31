"""AC-1：M8 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只调用 M8 声明的实现文件（src/m8/models.py、src/m8/service.py、src/api/m8.py）
中设计/契约声明的公开入口；不 import src.app，不启动 HTTP 服务，
不读写工作区 data/db.json（数据隔离在 tmp_path 临时目录）。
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

from src.m8 import service as m8_service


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
    if isinstance(obj, dict):
        assert name in obj, f"响应缺少字段 {name!r}，实际字段: {sorted(obj)}"
        return obj[name]
    if hasattr(obj, name):
        return getattr(obj, name)
    mapping = _as_mapping(obj)
    assert name in mapping, f"响应缺少字段 {name!r}，实际字段: {sorted(mapping)}"
    return mapping[name]


def _parse_time(text):
    assert isinstance(text, str) and text.strip(), f"时间字段不是非空字符串: {text!r}"
    normalized = text.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    return datetime.fromisoformat(normalized)


# --------------------------------------------------------------------------
# 隔离数据：按契约字段格式写入临时数据文件（不触碰工作区 data/db.json）
# --------------------------------------------------------------------------
NOW = "2030-01-01T00:00:00.000Z"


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


def _item(item_id, status, seller_id="u_student_a"):
    return {
        "id": item_id,
        "title": f"商品 {item_id}",
        "description": "测试用商品描述",
        "category": "BOOK",
        "sellerId": seller_id,
        "startPriceCents": 1000,
        "minIncrementCents": 100,
        "currentPriceCents": 1000,
        "bidCount": 0,
        "status": status,
        "endTime": "2030-01-02T00:00:00.000Z",
        "rejectReason": None,
        "winnerId": None,
        "createdAt": NOW,
        "updatedAt": NOW,
    }


def _order(order_id, status, buyer_id="u_student_b"):
    return {
        "id": order_id,
        "itemId": "i_1001",
        "sellerId": "u_student_a",
        "buyerId": buyer_id,
        "amountCents": 3000,
        "status": status,
        "createdAt": NOW,
        "updatedAt": NOW,
    }


def _dispute(dispute_id, status, order_id="o_1"):
    return {
        "id": dispute_id,
        "orderId": order_id,
        "initiatorId": "u_student_b",
        "reason": "商品与描述不符",
        "status": status,
        "createdAt": NOW,
        "updatedAt": NOW,
    }


def _audit(audit_id, action, created_at, actor_id="u_admin"):
    return {
        "id": audit_id,
        "actorId": actor_id,
        "actorName": "平台管理员",
        "action": action,
        "targetType": "ITEM",
        "targetId": "i_1001",
        "detail": action,
        "createdAt": created_at,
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
            _user("u_admin", "admin", "平台管理员", role="ADMIN"),
            _user("u_student_a", "studentA", "张小明", student_no="2021010101"),
            _user("u_student_b", "studentB", "李小红", student_no="2021010102"),
            _user("u_student_c", "studentC", "王小刚", student_no="2021010103"),
        ],
        "items": [
            _item("i_1001", "BIDDING"),
            _item("i_1002", "BIDDING", seller_id="u_student_b"),
            _item("i_1003", "PENDING", seller_id="u_student_c"),
            _item("i_1004", "REJECTED"),
        ],
        "bids": [],
        "extensions": [],
        "orders": [
            _order("o_1", "PENDING_PAYMENT"),
            _order("o_2", "PAID"),
            _order("o_3", "COMPLETED"),
        ],
        "reviews": [],
        "disputes": [
            _dispute("d_1", "OPEN", order_id="o_2"),
            _dispute("d_2", "RESOLVED", order_id="o_3"),
        ],
        "audits": [
            _audit("a_1", "ITEM_APPROVED", "2030-01-01T03:00:00.000Z"),
            _audit("a_2", "ITEM_REJECTED", "2030-01-01T01:00:00.000Z"),
            _audit("a_3", "ORDER_PAID", "2030-01-01T02:00:00.000Z"),
        ],
        "sessions": [],
        "auctionScans": [],
    }
    with open(os.path.join(str(data_dir), "db.json"), "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False)
    return db


@pytest.fixture()
def data_dir(tmp_path):
    d = tmp_path / "data"
    _write_db(d)
    return str(d)


# --------------------------------------------------------------------------
# AC-1：M8 公开接口核心行为（统计与审计）
# --------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_case(data_dir):
    """M8 公开接口在独立测试中可完成统计与审计核心行为。"""
    stats = m8_service.get_stats(data_dir=data_dir)
    mapping = _as_mapping(stats)

    # 冻结契约响应模型必须包含的字段
    for field_name in (
        "userCount",
        "itemStatusDistribution",
        "orderStatusDistribution",
        "openDisputeCount",
        "activeAuctionCount",
    ):
        assert field_name in mapping, (
            f"统计响应缺少契约字段 {field_name!r}，实际字段: {sorted(mapping)}"
        )

    # 用户总数与临时数据一致
    assert _field(stats, "userCount") == 4
    # 竞价中商品数量 = 2（i_1001、i_1002）
    assert _field(stats, "activeAuctionCount") == 2
    # 未关闭争议数量 = 1（d_1 OPEN）
    assert _field(stats, "openDisputeCount") == 1

    # 商品状态分布按临时数据统计
    item_dist = _field(stats, "itemStatusDistribution")
    assert isinstance(item_dist, dict)
    assert item_dist.get("BIDDING") == 2
    assert item_dist.get("PENDING") == 1
    assert item_dist.get("REJECTED") == 1

    # 订单状态分布按临时数据统计
    order_dist = _field(stats, "orderStatusDistribution")
    assert isinstance(order_dist, dict)
    assert order_dist.get("PENDING_PAYMENT") == 1
    assert order_dist.get("PAID") == 1
    assert order_dist.get("COMPLETED") == 1

    # 审计列表按时间倒序返回（首行时间不早于第二行）
    audits = m8_service.list_audits(data_dir=data_dir)
    audit_payload = _as_mapping(audits)
    assert "items" in audit_payload, (
        f"审计列表缺少 items 字段，实际键: {sorted(audit_payload)}"
    )
    rows = audit_payload["items"]
    assert len(rows) == 3
    times = [_parse_time(_field(row, "createdAt")) for row in rows]
    assert times[0] >= times[1] >= times[2]
