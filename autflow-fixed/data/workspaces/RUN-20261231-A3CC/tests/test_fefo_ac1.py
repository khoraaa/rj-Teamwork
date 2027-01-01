"""M3「出库单与 FEFO 分配」模块级验收测试（AC-1）。

# acceptance: AC-1
AC-1：M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只导入本模块声明的实现文件：
    src.fefo.service（create_outbound_order / list_outbound_orders /
                      get_outbound_order / allocate_outbound_order）
    src.fefo.models（FefoError）
    src.api.fefo（handle_request）
不导入 src.app 或任何应用装配入口，不启动 HTTP 服务器。
"""
from __future__ import annotations

import json

import pytest

from src.api.fefo import handle_request
from src.fefo.models import FefoError
from src.fefo.service import (
    allocate_outbound_order,
    create_outbound_order,
    get_outbound_order,
    list_outbound_orders,
)


OWNER_ACTOR = {"id": "owner-1", "role": "owner", "ownerId": "owner-1"}
WAREHOUSE_ID = "wh-1"
SKU_ID = "sku-1"


@pytest.fixture(autouse=True)
def _seed_master_data(tmp_path):
    """为独立 FEFO 测试补齐主数据，避免把不存在的仓库当作 400 校验失败。"""
    (tmp_path / "fefo_state.json").write_text(
        json.dumps(
            {
                "warehouses": [{"id": WAREHOUSE_ID}],
                "owners": [{"id": OWNER_ACTOR["ownerId"]}],
                "skus": [{"id": SKU_ID}],
                "batches": [],
                "outboundOrders": [],
                "allocationRecords": [],
                "sequences": {},
            }
        ),
        encoding="utf-8",
    )
    yield


def _as_mapping(obj):
    """把公开接口返回的模型对象统一转成 dict。"""
    if isinstance(obj, dict):
        return obj
    for attr in ("model_dump", "dict", "to_dict"):
        method = getattr(obj, attr, None)
        if callable(method):
            return method()
    raise AssertionError(f"无法将 {type(obj)!r} 转换为映射")


def _assert_error_response(resp, expected_status: int, expected_code: str) -> None:
    """断言统一错误响应结构：{status, body:{code,message}}。"""
    assert isinstance(resp, dict), f"handle_request 应返回 dict，实际 {type(resp)!r}"
    assert resp["status"] == expected_status
    body = resp["body"]
    assert body["code"] == expected_code
    assert isinstance(body.get("message"), str) and body["message"].strip() != ""


def test_ac1_service_create_outbound_order_returns_created_order(tmp_path) -> None:
    """service 层公开入口可在独立测试中创建出库单（不启动应用服务）。"""
    order = _as_mapping(
        create_outbound_order(
            OWNER_ACTOR,
            WAREHOUSE_ID,
            SKU_ID,
            5,
            data_dir=str(tmp_path),
            now="2025-03-10",
        )
    )

    assert order["status"] == "created"
    assert order["quantity"] == 5
    assert order["allocatedQuantity"] == 0
    assert order["warehouseId"] == WAREHOUSE_ID
    assert order["skuId"] == SKU_ID
    assert isinstance(order["id"], str) and order["id"] != ""


def test_ac1_service_get_and_list_outbound_order_round_trip(tmp_path) -> None:
    """创建后可通过 get/list 公开入口读回同一张出库单。"""
    created = _as_mapping(
        create_outbound_order(
            OWNER_ACTOR,
            WAREHOUSE_ID,
            SKU_ID,
            3,
            data_dir=str(tmp_path),
            now="2025-03-10",
        )
    )

    fetched = _as_mapping(
        get_outbound_order(created["id"], OWNER_ACTOR, data_dir=str(tmp_path), now="2025-03-10")
    )
    assert fetched["id"] == created["id"]
    assert fetched["quantity"] == 3

    listed = _as_mapping(
        list_outbound_orders(OWNER_ACTOR, data_dir=str(tmp_path), now="2025-03-10")
    )
    items = listed.get("items", listed.get("data", []))
    assert [item["id"] for item in items] == [created["id"]]


def test_ac1_service_allocate_without_stock_keeps_created_status(tmp_path) -> None:
    """无可用库存时分配仍成功，状态保持 created 且 allocatedQuantity=0。"""
    created = _as_mapping(
        create_outbound_order(
            OWNER_ACTOR,
            WAREHOUSE_ID,
            SKU_ID,
            5,
            data_dir=str(tmp_path),
            now="2025-03-10",
        )
    )

    allocated = _as_mapping(
        allocate_outbound_order(created["id"], OWNER_ACTOR, data_dir=str(tmp_path), now="2025-03-10")
    )

    assert allocated["status"] == "created"
    assert allocated["allocatedQuantity"] == 0


def test_ac1_service_allocate_unknown_order_raises_fefo_error(tmp_path) -> None:
    """对不存在的出库单分配应抛出本模块声明的 FefoError。"""
    with pytest.raises(FefoError):
        allocate_outbound_order(
            "no-such-order", OWNER_ACTOR, data_dir=str(tmp_path), now="2025-03-10"
        )


def test_ac1_handle_request_create_outbound_order_returns_201(tmp_path) -> None:
    """handle_request 公开入口可独立完成创建出库单，返回 201。"""
    resp = handle_request(
        {
            "method": "POST",
            "path": "/api/outbound-orders",
            "actor": OWNER_ACTOR,
            "body": {"warehouseId": WAREHOUSE_ID, "skuId": SKU_ID, "quantity": 5},
        },
        data_dir=str(tmp_path),
        now="2025-03-10",
    )

    assert isinstance(resp, dict), f"handle_request 应返回 dict，实际 {type(resp)!r}"
    assert resp["status"] == 201
    body = resp["body"]
    assert body["status"] == "created"
    assert body["quantity"] == 5
    assert body["allocatedQuantity"] == 0


def test_ac1_handle_request_allocate_outbound_order_returns_200(tmp_path) -> None:
    """handle_request 公开入口可独立完成分配动作，返回 200 且含 status/allocatedQuantity。"""
    created = handle_request(
        {
            "method": "POST",
            "path": "/api/outbound-orders",
            "actor": OWNER_ACTOR,
            "body": {"warehouseId": WAREHOUSE_ID, "skuId": SKU_ID, "quantity": 5},
        },
        data_dir=str(tmp_path),
        now="2025-03-10",
    )
    order_id = created["body"]["id"]

    resp = handle_request(
        {
            "method": "POST",
            "path": f"/api/outbound-orders/{order_id}/allocate",
            "actor": OWNER_ACTOR,
            "body": {},
        },
        data_dir=str(tmp_path),
        now="2025-03-10",
    )

    assert resp["status"] == 200
    body = resp["body"]
    assert body["status"] in {"created", "partially_allocated", "allocated"}
    assert isinstance(body["allocatedQuantity"], int)


def test_ac1_handle_request_get_outbound_order_returns_200(tmp_path) -> None:
    """handle_request 公开入口可独立读取出库单详情。"""
    created = handle_request(
        {
            "method": "POST",
            "path": "/api/outbound-orders",
            "actor": OWNER_ACTOR,
            "body": {"warehouseId": WAREHOUSE_ID, "skuId": SKU_ID, "quantity": 2},
        },
        data_dir=str(tmp_path),
        now="2025-03-10",
    )
    order_id = created["body"]["id"]

    resp = handle_request(
        {
            "method": "GET",
            "path": f"/api/outbound-orders/{order_id}",
            "actor": OWNER_ACTOR,
        },
        data_dir=str(tmp_path),
        now="2025-03-10",
    )

    assert resp["status"] == 200
    assert resp["body"]["id"] == order_id
    assert resp["body"]["quantity"] == 2


def test_ac1_handle_request_unknown_outbound_order_returns_404_not_found(tmp_path) -> None:
    """访问不存在的出库单返回 404 且 code=NOT_FOUND。"""
    resp = handle_request(
        {
            "method": "GET",
            "path": "/api/outbound-orders/no-such-order",
            "actor": OWNER_ACTOR,
        },
        data_dir=str(tmp_path),
        now="2025-03-10",
    )

    _assert_error_response(resp, 404, "NOT_FOUND")


def test_ac1_handle_request_invalid_quantity_returns_400_validation_error(tmp_path) -> None:
    """创建出库单数量非法返回 400 且 code=VALIDATION_ERROR。"""
    resp = handle_request(
        {
            "method": "POST",
            "path": "/api/outbound-orders",
            "actor": OWNER_ACTOR,
            "body": {"warehouseId": WAREHOUSE_ID, "skuId": SKU_ID, "quantity": 0},
        },
        data_dir=str(tmp_path),
        now="2025-03-10",
    )

    _assert_error_response(resp, 400, "VALIDATION_ERROR")
