"""M2「入库计划与多次收货上架」验收测试 —— AC-1。

# acceptance: AC-1
AC-1：M2 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本模块级测试只调用 M2 声明的公开入口（src.m2.service 的公开函数），
不构造应用、不启动 HTTP 服务、不读写工作区真实数据文件。
"""
from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from src.m2 import service as m2_service


# ---------------------------------------------------------------------------
# 通用映射化 helper（兼容 dict / to_dict() / model_dump() / dataclass）
# ---------------------------------------------------------------------------


def _as_mapping(obj: Any) -> dict[str, Any]:
    """把公开入口返回的对象统一转成 dict 视图，便于按字段断言。"""
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    model_dump = getattr(obj, "model_dump", None)
    if callable(model_dump):
        return model_dump()
    dict_method = getattr(obj, "dict", None)
    if callable(dict_method):
        return dict_method()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise AssertionError(f"无法把返回值转换为映射：{type(obj)!r}")


def _items_of(listing: Any) -> list[dict[str, Any]]:
    """从列表接口返回的分页外壳中取出 items 列表。"""
    payload = _as_mapping(listing)
    assert "items" in payload, f"分页外壳缺少 items 字段：{payload!r}"
    return [_as_mapping(item) for item in payload["items"]]


# ---------------------------------------------------------------------------
# 测试数据
# ---------------------------------------------------------------------------

OWNER_ACTOR = {
    "id": "user-owner-1",
    "userId": "user-owner-1",
    "role": "owner",
    "ownerId": "owner-1",
    "warehouseId": None,
}

KEEPER_ACTOR = {
    "id": "user-keeper-1",
    "userId": "user-keeper-1",
    "role": "warehouse_clerk",
    "ownerId": None,
    "warehouseId": "wh-1",
}

WAREHOUSE_ID = "wh-1"
SKU_ID = "sku-1"
EXPECTED_ARRIVAL_DATE = "2025-03-15"
PRODUCTION_DATE = "2025-03-01"
EXPIRY_DATE = "2025-09-01"


@pytest.fixture()
def data_dir(tmp_path):
    """隔离的数据目录，避免污染工作区真实数据文件。"""
    directory = tmp_path / "m2-data"
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory)


# ---------------------------------------------------------------------------
# AC-1：M2 公开接口可独立完成核心行为
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_core_behavior_without_app_service(data_dir):
    """不启动应用服务，仅用 M2 公开接口完成「创建→多次收货→查询」核心流程。"""
    # 1) 货主创建入库计划：plannedQuantity=10，状态应为 planned
    created = _as_mapping(
        m2_service.create_inbound_order(
            OWNER_ACTOR,
            WAREHOUSE_ID,
            SKU_ID,
            10,
            EXPECTED_ARRIVAL_DATE,
            data_dir=data_dir,
        )
    )
    order_id = created.get("id")
    assert order_id, f"创建入库计划应返回非空 id：{created!r}"
    assert created.get("status") == "planned"
    assert created.get("plannedQuantity") == 10
    assert created.get("receivedQuantity") == 0
    assert created.get("warehouseId") == WAREHOUSE_ID
    assert created.get("skuId") == SKU_ID
    assert created.get("ownerId") == OWNER_ACTOR["ownerId"]
    assert created.get("expectedArrivalDate") == EXPECTED_ARRIVAL_DATE

    # 2) GET 详情可读回同字段
    fetched = _as_mapping(
        m2_service.get_inbound_order(OWNER_ACTOR, order_id, data_dir=data_dir)
    )
    for field in (
        "id",
        "warehouseId",
        "skuId",
        "ownerId",
        "plannedQuantity",
        "receivedQuantity",
        "expectedArrivalDate",
        "status",
    ):
        assert fetched.get(field) == created.get(field), f"字段 {field} 读回不一致"

    # 3) 仓管员第一次收货 4 件 → 计划状态 partially_received
    first_receive = _as_mapping(
        m2_service.receive_inbound_order(
            KEEPER_ACTOR,
            order_id,
            4,
            PRODUCTION_DATE,
            EXPIRY_DATE,
            "A-01",
            data_dir=data_dir,
        )
    )
    first_order = _as_mapping(first_receive.get("order") or first_receive)
    assert first_order.get("status") == "partially_received"
    assert first_order.get("receivedQuantity") == 4

    # 4) 仓管员第二次收货 6 件 → 计划状态 received
    second_receive = _as_mapping(
        m2_service.receive_inbound_order(
            KEEPER_ACTOR,
            order_id,
            6,
            PRODUCTION_DATE,
            EXPIRY_DATE,
            "A-02",
            data_dir=data_dir,
        )
    )
    second_order = _as_mapping(second_receive.get("order") or second_receive)
    assert second_order.get("status") == "received"
    assert second_order.get("receivedQuantity") == 10

    # 5) 两次收货生成两个独立批次，数量分别为 4 和 6
    batches = _items_of(
        m2_service.list_batches(
            KEEPER_ACTOR, inbound_order_id=order_id, data_dir=data_dir
        )
    )
    assert len(batches) == 2, f"应有 2 个批次，实际 {len(batches)}"
    assert sorted(batch.get("quantity") for batch in batches) == [4, 6]

    # 6) 批次继承计划的 skuId / ownerId / warehouseId
    for batch in batches:
        assert batch.get("skuId") == SKU_ID
        assert batch.get("ownerId") == OWNER_ACTOR["ownerId"]
        assert batch.get("warehouseId") == WAREHOUSE_ID

    # 7) 第一批次存在 delta=4 的正库存流水
    first_batch = next(batch for batch in batches if batch.get("quantity") == 4)
    ledger = _items_of(
        m2_service.list_stock_ledger(
            KEEPER_ACTOR, batch_id=first_batch["id"], data_dir=data_dir
        )
    )
    assert any(entry.get("delta") == 4 for entry in ledger), (
        f"第一批次应存在 delta=4 的流水：{ledger!r}"
    )
