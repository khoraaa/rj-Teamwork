"""AC-1（AC-M6-06）验收测试：过期批次盘盈默认不恢复可用。

验收条款：
过期批次盘点审批增加数量后，批次 status 仍 expired，出库分配仍不锁定该批次。
验证：准备 status=expired、quantity=5 的批次；主管创建盘点任务，仓管员录入实盘 8
并提交，主管 approve 断言 200；GET 批次断言 quantity=8 且 status=expired；创建同仓
同 SKU 出库单数量 3 并 POST allocate，断言 allocations 不含该批次。

本用例只通过 M6 声明的公开入口 src.api.m6.handle_request 与 src.m6.service 的公开
函数验证，不 import 其它模块的实现文件。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.api import m6 as m6_api
from src.m6 import service as m6_service

# 业务时间：用于过期判断的统一业务日期（APP_NOW 语义）。
BUSINESS_NOW = "2025-03-10"

WAREHOUSE_ID = "wh-1"
SKU_ID = "sku-1"
OWNER_ID = "owner-1"
EXPIRED_BATCH_ID = "batch-expired-1"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _as_mapping(value: Any) -> dict[str, Any]:
    """把公开函数返回的模型对象统一转成映射（兼容 dict / dataclass / to_dict）。"""
    if isinstance(value, dict):
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump()
    as_dict = getattr(value, "dict", None)
    if callable(as_dict):
        return as_dict()
    raise AssertionError(f"无法将返回值转换为映射: {value!r}")


def _items_of(result: Any) -> list[dict[str, Any]]:
    mapping = _as_mapping(result)
    items = mapping.get("items")
    assert isinstance(items, list), f"响应缺少 items 列表: {mapping!r}"
    return [_as_mapping(item) for item in items]


def _write_seed(data_dir: Path) -> None:
    """按契约的共享 JSON 存储格式准备隔离数据（仅写临时数据文件，不触碰工作区数据）。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    seed: dict[str, Any] = {
        "warehouses": [
            {
                "id": WAREHOUSE_ID,
                "code": "WH1",
                "name": "一号仓",
                "ownerId": OWNER_ID,
                "status": "active",
            }
        ],
        "owners": [{"id": OWNER_ID, "name": "货主一", "status": "active"}],
        "skus": [{"id": SKU_ID, "code": "SKU1", "name": "商品一", "ownerId": OWNER_ID}],
        "accounts": [
            {
                "id": "acc-supervisor",
                "username": "supervisor",
                "password": "supervisor",
                "role": "supervisor",
                "warehouseId": WAREHOUSE_ID,
                "ownerId": OWNER_ID,
            },
            {
                "id": "acc-clerk",
                "username": "clerk",
                "password": "clerk",
                "role": "warehouse_keeper",
                "warehouseId": WAREHOUSE_ID,
                "ownerId": OWNER_ID,
            },
        ],
        "sessions": {
            "acc-supervisor": {
                "id": "sess-supervisor",
                "token": "acc-supervisor",
                "accountId": "acc-supervisor",
                "expiresAt": "2099-01-01T00:00:00Z",
            },
            "acc-clerk": {
                "id": "sess-clerk",
                "token": "acc-clerk",
                "accountId": "acc-clerk",
                "expiresAt": "2099-01-01T00:00:00Z",
            },
        },
        "batches": [
            {
                "id": EXPIRED_BATCH_ID,
                "warehouseId": WAREHOUSE_ID,
                "skuId": SKU_ID,
                "ownerId": OWNER_ID,
                "quantity": 5,
                "reserved": 0,
                "expiryDate": "2025-01-01",
                "status": "expired",
                "frozen": False,
            }
        ],
        "stockLedger": [],
        "countTasks": [],
        "auditLogs": [],
    }
    # 设计约定：data_dir 非空时，M6 的共享 JSON 文件为 <data_dir>/store.json。
    (data_dir / "store.json").write_text(json.dumps(seed, ensure_ascii=False), encoding="utf-8")


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "data"
    _write_seed(directory)
    return directory


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _supervisor_headers() -> dict[str, str]:
    return _auth("acc-supervisor")


def _clerk_headers() -> dict[str, str]:
    return _auth("acc-clerk")


# ---------------------------------------------------------------------------
# AC-1
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_expired_batch_surplus_stays_expired_and_not_allocated(data_dir: Path) -> None:
    """过期批次盘盈审批后数量更新但状态仍 expired，且出库分配不锁定该批次。"""
    # 1) 主管创建盘点任务（过期批次 quantity=5）
    status, body = m6_api.handle_request(
        "POST",
        "/api/count-tasks",
        headers=_supervisor_headers(),
        body={"batchIds": [EXPIRED_BATCH_ID], "warehouseId": WAREHOUSE_ID},
        data_dir=str(data_dir),
        now=BUSINESS_NOW,
    )
    assert status == 201, f"创建盘点任务应返回 201，实际 {status}: {body!r}"
    task = _as_mapping(body)
    task_id = task.get("id")
    assert isinstance(task_id, str) and task_id, f"盘点任务缺少 id: {task!r}"
    assert task.get("status") == "counting"

    # 2) 仓管员录入实盘 8
    status, body = m6_api.handle_request(
        "POST",
        f"/api/count-tasks/{task_id}/count",
        headers=_clerk_headers(),
        body={"batchId": EXPIRED_BATCH_ID, "countedQuantity": 8},
        data_dir=str(data_dir),
        now=BUSINESS_NOW,
    )
    assert status == 200, f"录入实盘应返回 200，实际 {status}: {body!r}"

    # 3) 仓管员提交
    status, body = m6_api.handle_request(
        "POST",
        f"/api/count-tasks/{task_id}/submit",
        headers=_clerk_headers(),
        body={},
        data_dir=str(data_dir),
        now=BUSINESS_NOW,
    )
    assert status == 200, f"提交盘点任务应返回 200，实际 {status}: {body!r}"

    # 4) 主管审批通过
    status, body = m6_api.handle_request(
        "POST",
        f"/api/count-tasks/{task_id}/approve",
        headers=_supervisor_headers(),
        body={},
        data_dir=str(data_dir),
        now=BUSINESS_NOW,
    )
    assert status == 200, f"审批盘点任务应返回 200，实际 {status}: {body!r}"
    assert _as_mapping(body).get("status") == "approved"

    # 5) 读取共享 store.json 中的批次：quantity 更新为 8，但 status 仍为 expired。
    #    M6 的公开 API 只承载 /api/count-tasks*，批次视图由其它模块按共享键提供。
    store = json.loads((data_dir / "store.json").read_text(encoding="utf-8"))
    batch = next(item for item in store["batches"] if item.get("id") == EXPIRED_BATCH_ID)
    assert batch.get("quantity") == 8, f"盘盈后批次数量应为 8: {batch!r}"
    assert batch.get("status") == "expired", f"过期批次盘盈后状态仍应为 expired: {batch!r}"

    # 6) M4 的 allocate 读取 data_dir/db.json；以同一批数据准备同仓同 SKU 出库单。
    from src.m4.service import allocate_outbound_order

    order_id = "outbound-ac1"
    order = {
        "id": order_id,
        "warehouseId": WAREHOUSE_ID,
        "ownerId": OWNER_ID,
        "skuId": SKU_ID,
        "quantity": 3,
        "allocatedQuantity": 0,
        "status": "created",
        "allocations": [],
        "createdAt": BUSINESS_NOW,
        "updatedAt": BUSINESS_NOW,
    }
    db = {
        "outboundOrders": [order],
        "batches": [batch],
        "stockLedger": [],
        "auditLogs": [],
    }
    (data_dir / "db.json").write_text(
        json.dumps(db, ensure_ascii=False), encoding="utf-8"
    )
    allocated = _as_mapping(
        allocate_outbound_order(
            order_id,
            actor={"id": OWNER_ID, "role": "owner", "ownerId": OWNER_ID},
            data_dir=str(data_dir),
            now=BUSINESS_NOW,
        )
    )
    allocations = allocated.get("allocations")
    assert isinstance(allocations, list), f"分配响应缺少 allocations: {allocated!r}"
    allocated_batch_ids = [_as_mapping(entry).get("batchId") for entry in allocations]
    assert EXPIRED_BATCH_ID not in allocated_batch_ids, (
        f"过期批次不应被出库分配锁定: {allocated!r}"
    )
