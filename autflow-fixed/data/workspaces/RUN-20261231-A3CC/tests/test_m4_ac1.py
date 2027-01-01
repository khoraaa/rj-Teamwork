"""M4「履约流转、取消与并发控制」验收测试 —— AC-1。

# acceptance: AC-1
AC-1：M4 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

约束：
- 只 import 本模块声明的实现文件（src.m4.service / src.m4.models）。
- 不启动应用服务、不 import src.app、不使用 test_client。
- 通过设计公开接口清单声明的 service 函数与 models 模型直接调用，
  并用 tmp_path 作为 data_dir 隔离数据目录。
"""
from __future__ import annotations

import json

import pytest

from src.m4.models import OutboundOrderView
from src.m4.service import (
    allocate_outbound_order,
    cancel_outbound_order,
    pack_outbound_order,
    pick_outbound_order,
    ship_outbound_order,
)


# ---------------------------------------------------------------------------
# 通用读取 helper（兼容 dict / dataclass / pydantic / to_dict 模型）
# ---------------------------------------------------------------------------


def _as_mapping(obj):
    """把模型对象转成映射视图，兼容多种模型实现方式。"""
    if isinstance(obj, dict):
        return obj
    for attr in ("model_dump", "dict", "to_dict"):
        method = getattr(obj, attr, None)
        if callable(method):
            result = method()
            if isinstance(result, dict):
                return result
    if hasattr(obj, "__dataclass_fields__"):
        import dataclasses

        return dataclasses.asdict(obj)
    fields = getattr(obj, "__dict__", None)
    if isinstance(fields, dict):
        return fields
    raise AssertionError(f"无法把 {type(obj)!r} 转成映射视图")


def _field(obj, name):
    """按字段名读取模型值，兼容属性访问与映射访问。"""
    if isinstance(obj, dict):
        assert name in obj, f"响应缺少字段 {name!r}，实际字段={sorted(obj)}"
        return obj[name]
    if hasattr(obj, name):
        return getattr(obj, name)
    mapping = _as_mapping(obj)
    assert name in mapping, f"响应缺少字段 {name!r}，实际字段={sorted(mapping)}"
    return mapping[name]


OWNER_ACTOR = {"id": "owner-ac1", "role": "owner", "ownerId": "owner-ac1"}
KEEPER_ACTOR = {"id": "keeper-ac1", "role": "warehouse_keeper", "warehouseId": "wh-ac1"}


@pytest.fixture(autouse=True)
def _seed_outbound_store(tmp_path):
    """补齐 M4 独立测试所需的前置库存与已建出库单。"""
    orders = [
        {
            "id": order_id,
            "warehouseId": "wh-ac1",
            "ownerId": "owner-ac1",
            "skuId": "sku-ac1",
            "quantity": 10,
            "allocatedQuantity": 0,
            "status": "created",
            "allocations": [],
            "createdAt": "2026-01-01",
            "updatedAt": "2026-01-01",
        }
        for order_id in ("oo-ac1-001", "oo-ac1-002", "oo-ac1-003")
    ]
    db = {
        "outboundOrders": orders,
        "batches": [
            {
                "id": "batch-ac1",
                "warehouseId": "wh-ac1",
                "ownerId": "owner-ac1",
                "skuId": "sku-ac1",
                "quantity": 100,
                "reserved": 0,
                "expiryDate": "2099-01-01",
                "frozen": False,
            }
        ],
        "stockLedger": [],
        "auditLogs": [],
    }
    (tmp_path / "db.json").write_text(json.dumps(db), encoding="utf-8")
    yield


# ---------------------------------------------------------------------------
# AC-1：公开接口在独立测试中可完成核心行为
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_case(tmp_path):
    """不启动应用服务，仅用 M4 公开接口完成 分配→拣货→打包→发货 的核心链路。"""
    data_dir = str(tmp_path)
    owner = OWNER_ACTOR
    keeper = KEEPER_ACTOR

    # 1) allocate：公开接口可直接调用并返回 OutboundOrderView
    allocated = allocate_outbound_order(
        order_id="oo-ac1-001", actor=owner, data_dir=data_dir
    )
    assert isinstance(allocated, OutboundOrderView)
    assert _field(allocated, "id") == "oo-ac1-001"
    assert _field(allocated, "status") in {
        "created",
        "partially_allocated",
        "allocated",
    }
    assert isinstance(_field(allocated, "allocatedQuantity"), int)

    # 2) pick：状态推进为 picked
    picked = pick_outbound_order(
        order_id="oo-ac1-001", actor=keeper, data_dir=data_dir
    )
    assert isinstance(picked, OutboundOrderView)
    assert _field(picked, "status") == "picked"

    # 3) pack：状态推进为 packed
    packed = pack_outbound_order(
        order_id="oo-ac1-001", actor=keeper, data_dir=data_dir
    )
    assert isinstance(packed, OutboundOrderView)
    assert _field(packed, "status") == "packed"

    # 4) ship：状态推进为 shipped
    shipped = ship_outbound_order(
        order_id="oo-ac1-001", actor=keeper, data_dir=data_dir
    )
    assert isinstance(shipped, OutboundOrderView)
    assert _field(shipped, "status") == "shipped"


# acceptance: AC-1
def test_ac1_cancel_public_interface(tmp_path):
    """取消接口同样是可独立调用的公开入口，返回 cancelled 状态。"""
    data_dir = str(tmp_path)
    actor = OWNER_ACTOR

    allocate_outbound_order(order_id="oo-ac1-002", actor=actor, data_dir=data_dir)
    cancelled = cancel_outbound_order(
        order_id="oo-ac1-002", actor=actor, data_dir=data_dir
    )

    assert isinstance(cancelled, OutboundOrderView)
    assert _field(cancelled, "status") == "cancelled"


# acceptance: AC-1
def test_ac1_invalid_transition_raises_without_app_service(tmp_path):
    """非法流转在独立调用时以 ServiceError 形式暴露，而非需要 HTTP 服务。"""
    from src.m4.models import ServiceError

    data_dir = str(tmp_path)
    owner = OWNER_ACTOR
    keeper = KEEPER_ACTOR

    allocate_outbound_order(order_id="oo-ac1-003", actor=owner, data_dir=data_dir)
    pick_outbound_order(order_id="oo-ac1-003", actor=keeper, data_dir=data_dir)

    with pytest.raises(ServiceError):
        # picked → ship 属于跳级动作，必须被拒绝
        ship_outbound_order(order_id="oo-ac1-003", actor=keeper, data_dir=data_dir)
