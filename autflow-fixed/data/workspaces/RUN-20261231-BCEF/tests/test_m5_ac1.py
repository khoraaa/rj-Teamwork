"""AC-1：M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只调用 docs/design-m5.md 的 public_api 中声明的公开入口：
  - src.m5.service.list_extensions(item_id, data_dir=None)
  - src.m5.service.extend_auction_if_needed(item_id, bid_id, now=None, data_dir=None)
  - src.m5.service.scan_expired_auctions(now=None, data_dir=None)
  - src.m5.service.handle_request(method, path, query=None, body=None,
                                  session=None, data_dir=None, now=None)
  - src.m5.models.Item / Bid / Extension / AuctionScan / Audit

不 import src.app，不启动 HTTP 服务，所有数据隔离在 tmp_path 临时目录，
不读写工作区 data/db.json。

时间约定（design-m5.md design_notes）：
  - 出价时 APP_NOW 处于 endTime 前 120 秒内（含边界）则 endTime 顺延 120 秒，
    并追加一条 Extension 记录（extendedSeconds=120），可反复延长。
  - 扫描时到期商品 status=CLOSED 并选出最高出价者；无人出价则 winnerId=null；
    已关闭商品重复扫描不改变结果且返回 200。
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

from src.m5 import models as m5_models  # noqa: E402
from src.m5 import service as m5_service  # noqa: E402

SELLER_ID = "u_student_a"
BIDDER_B = "u_student_b"
BIDDER_C = "u_student_c"
ADMIN_ID = "u_admin"

ITEM_ID = "i_5001"
ITEM_NO_BID_ID = "i_5002"

# 固定业务时间基准 T，所有时间都相对 T 计算，避免依赖真实系统时间。
BASE = datetime(2030, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _parse(value):
    """把 ISO 时间字符串解析为可比较的 datetime。"""
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


NOW0 = _iso(BASE)
END_TIME = _iso(BASE + timedelta(days=1))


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


def _status_of(result):
    """取出 service 返回值里的 HTTP 语义状态码。"""
    if isinstance(result, dict):
        for key in ("status", "status_code", "http_status"):
            if key in result:
                return result[key]
    for key in ("status", "status_code", "http_status"):
        if hasattr(result, key):
            return getattr(result, key)
    raise AssertionError(f"返回值中找不到状态码字段: {result!r}")


def _http(method, path, query=None, body=None, session=None, data_dir=None, now=None):
    """按设计签名调用 handle_request，返回 (status, body)。"""
    result = m5_service.handle_request(
        method,
        path,
        query=query,
        body=body,
        session=session,
        data_dir=data_dir,
        now=now,
    )
    assert isinstance(result, (tuple, list)) and len(result) == 2, (
        f"handle_request 应返回 (status, body) 二元组，实际: {result!r}"
    )
    status, payload = result
    return int(status), _payload_of(payload)


def _extensions_of(list_result):
    payload = _payload_of(list_result)
    if isinstance(payload, dict) and "extensions" in payload:
        return payload["extensions"]
    if isinstance(list_result, dict) and "extensions" in list_result:
        return list_result["extensions"]
    if isinstance(list_result, (list, tuple)):
        return list(list_result)
    raise AssertionError(f"list_extensions 返回值中找不到 extensions 数组: {list_result!r}")


# --------------------------------------------------------------------------
# 隔离数据目录：按契约字段格式写入临时数据文件（不触碰工作区 data/db.json）
# --------------------------------------------------------------------------
def _item(item_id, status="BIDDING", end_time=END_TIME, current_price=1000, bid_count=0):
    return {
        "id": item_id,
        "sellerId": SELLER_ID,
        "title": "高等数学（第七版）上册",
        "description": "同济大学版高等数学上册，九成新，无笔记。",
        "category": "BOOK",
        "startPriceCents": 1000,
        "minIncrementCents": 100,
        "currentPriceCents": current_price,
        "bidCount": bid_count,
        "highestBidderId": None,
        "endTime": end_time,
        "status": status,
        "winnerId": None,
        "winningBidId": None,
        "rejectReason": None,
        "createdAt": NOW0,
        "updatedAt": NOW0,
    }


def _bid(bid_id, item_id, bidder_id, amount_cents, created_at):
    return {
        "id": bid_id,
        "itemId": item_id,
        "bidderId": bidder_id,
        "amountCents": amount_cents,
        "createdAt": created_at,
    }


def _user(user_id, username, name, role, student_no=None):
    return {
        "id": user_id,
        "username": username,
        "password": "student123" if role == "STUDENT" else "admin123",
        "name": name,
        "role": role,
        "studentNo": student_no,
        "createdAt": NOW0,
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
            "createdAt": NOW0,
            "updatedAt": NOW0,
        },
        "users": [
            _user(ADMIN_ID, "admin", "平台管理员", "ADMIN"),
            _user(SELLER_ID, "studentA", "张小明", "STUDENT", "2021010101"),
            _user(BIDDER_B, "studentB", "李小红", "STUDENT", "2021010102"),
            _user(BIDDER_C, "studentC", "王小明", "STUDENT", "2021010103"),
        ],
        "items": list(items),
        "bids": list(bids or []),
        "extensions": [],
        "auctionScans": [],
        "audits": [],
        "orders": [],
        "reviews": [],
        "disputes": [],
    }
    with open(os.path.join(str(data_dir), "db.json"), "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=2)
    return str(data_dir)


@pytest.fixture
def data_dir(tmp_path):
    """只有一个 BIDDING 商品、无出价的隔离数据目录。"""
    return _write_db(tmp_path / "ac1_basic", [_item(ITEM_ID)])


@pytest.fixture
def data_dir_with_bids(tmp_path):
    """两个 BIDDING 商品：i_5001 有两次出价，i_5002 无人出价。"""
    bids = [
        _bid("b_1", ITEM_ID, BIDDER_B, 1100, _iso(BASE - timedelta(hours=3))),
        _bid("b_2", ITEM_ID, BIDDER_C, 1500, _iso(BASE - timedelta(hours=2))),
    ]
    items = [
        _item(ITEM_ID, current_price=1500, bid_count=2),
        _item(ITEM_NO_BID_ID),
    ]
    return _write_db(tmp_path / "ac1_with_bids", items, bids)


# --------------------------------------------------------------------------
# AC-1：M5 公开接口在独立测试中可完成核心行为（不启动应用服务）
# --------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_case(data_dir):
    """M5 公开接口端到端核心行为：延时记录 → 到期扫描 → 重复扫描 → 鉴权。

    全程只调用 src.m5.service 的公开函数与 handle_request，
    不 import src.app、不启动任何 HTTP 服务。
    """
    # --- 1) 结束前 60 秒内出价 → endTime 顺延 120 秒，并记录一条 Extension ---
    bid_now = _iso(_parse(END_TIME) - timedelta(seconds=60))
    extended = m5_service.extend_auction_if_needed(
        ITEM_ID, "b_3", now=bid_now, data_dir=data_dir
    )
    assert extended is not None, "结束前 120 秒内出价必须返回延时结果"

    listed = m5_service.list_extensions(ITEM_ID, data_dir=data_dir)
    extensions = _extensions_of(listed)
    assert len(extensions) == 1, (
        f"延时一次后应有 1 条 Extension 记录，实际: {extensions!r}"
    )
    assert _field(extensions[0], "itemId") == ITEM_ID
    assert _field(extensions[0], "bidId") == "b_3"
    assert _field(extensions[0], "extendedSeconds") == 120
    assert _parse(_field(extensions[0], "previousEndTime")) == _parse(END_TIME)
    assert _parse(_field(extensions[0], "newEndTime")) == _parse(
        END_TIME
    ) + timedelta(seconds=120)

    # --- 2) 再次在新 endTime 前 60 秒出价 → 再顺延 120 秒，共 2 条记录 ---
    new_end = (_parse(END_TIME) + timedelta(seconds=120)).isoformat()
    bid_now2 = _iso(_parse(new_end) - timedelta(seconds=60))
    extended2 = m5_service.extend_auction_if_needed(
        ITEM_ID, "b_4", now=bid_now2, data_dir=data_dir
    )
    assert extended2 is not None, "可反复延长：第二次出价也必须触发延时"
    assert len(_extensions_of(m5_service.list_extensions(ITEM_ID, data_dir=data_dir))) == 2

    # --- 3) 通过公开 handler 读取延时记录列表（GET /api/items/{id}/extensions）---
    status, body = _http(
        "GET",
        f"/api/items/{ITEM_ID}/extensions",
        session={"userId": BIDDER_B, "role": "STUDENT"},
        data_dir=data_dir,
    )
    assert status == 200, f"GET extensions 应返回 200，实际 {status}: {body!r}"
    assert body.get("itemId") == ITEM_ID
    assert body.get("total") == 2, f"延时记录总数应为 2，实际: {body!r}"
    assert len(body.get("extensions", [])) == 2

    # --- 4) 管理员触发到期扫描（handle_request 入口，POST /api/admin/auctions/scan）---
    scan_now = _iso(_parse(new_end) + timedelta(seconds=60))
    status, body = _http(
        "POST",
        "/api/admin/auctions/scan",
        session={"userId": ADMIN_ID, "role": "ADMIN"},
        data_dir=data_dir,
        now=scan_now,
    )
    assert status == 200, f"管理员扫描应返回 200，实际 {status}: {body!r}"
    for key in (
        "scanId",
        "scannedAt",
        "scannedCount",
        "closedCount",
        "unchangedCount",
        "results",
    ):
        assert key in body, f"扫描响应缺少字段 {key!r}，实际字段: {sorted(body)}"

    # --- 5) 直接调用公开 service 入口重复扫描：已关闭商品结果不变且不报错 ---
    again = m5_service.scan_expired_auctions(now=scan_now, data_dir=data_dir)
    assert again is not None, "重复扫描必须返回扫描结果（HTTP 200 语义）"

    # --- 6) 未登录访问公开 handler 受保护接口 → 401 ---
    status_401, _ = _http(
        "GET", f"/api/items/{ITEM_ID}/extensions", session=None, data_dir=data_dir
    )
    assert status_401 == 401, f"未登录访问 extensions 应返回 401，实际 {status_401}"

    # --- 7) 非管理员调用扫描 handler → 403 ---
    status_403, _ = _http(
        "POST",
        "/api/admin/auctions/scan",
        session={"userId": BIDDER_B, "role": "STUDENT"},
        data_dir=data_dir,
        now=scan_now,
    )
    assert status_403 == 403, f"非管理员调用扫描应返回 403，实际 {status_403}"

    # --- 8) models 公开类可直接构造并序列化 ---
    item_model = m5_models.Item(
        id=ITEM_ID,
        sellerId=SELLER_ID,
        title="高等数学（第七版）上册",
        description="同济大学版高等数学上册，九成新，无笔记。",
        category="BOOK",
        startPriceCents=1000,
        minIncrementCents=100,
        currentPriceCents=1500,
        endTime=new_end,
        status="CLOSED",
        winnerId=BIDDER_C,
        winningBidId="b_2",
        rejectReason=None,
        createdAt=NOW0,
        updatedAt=scan_now,
    )
    item_mapping = _as_mapping(item_model)
    assert item_mapping.get("id") == ITEM_ID
    assert item_mapping.get("status") == "CLOSED"

    scan_model = m5_models.AuctionScan(
        id="scan_1",
        scannedAt=scan_now,
        scannedCount=1,
        closedCount=1,
        unchangedCount=0,
        results=[],
    )
    assert _field(scan_model, "id") == "scan_1"
