"""M7（库存流水与库存不变量）模块级验收测试。

只调用 docs/design-m7.md 冻结的公开接口：
  src.m7.service.resolve_business_date / resolve_actor / list_stock_ledger /
  list_batches / get_batch / record_ledger_entry
  src.m7.models.Batch / StockLedgerEntry / AllocationItem / StockLedgerError

不启动应用服务，不导入其它模块的实现文件。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.m7.models import Batch, StockLedgerEntry
from src.m7.service import (
    get_batch,
    list_batches,
    list_stock_ledger,
    record_ledger_entry,
    resolve_business_date,
)

BUSINESS_DATE = "2030-05-20"


def _write_store(data_dir: Path, store: dict) -> None:
    """按设计文档的存储契约准备隔离的临时数据文件（<data_dir>/store.json）。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "store.json").write_text(
        json.dumps(store, ensure_ascii=False), encoding="utf-8"
    )


def _admin_actor() -> dict:
    return {"id": 1, "role": "admin", "username": "admin", "warehouseId": None, "ownerId": None}


def _seed_store() -> dict:
    return {
        "warehouses": [{"id": 1, "name": "W1"}],
        "owners": [{"id": 7, "name": "O1"}],
        "skus": [{"id": 3, "name": "SKU-3"}],
        "accounts": [],
        "sessions": [],
        "inboundOrders": [],
        "outboundOrders": [],
        "countTasks": [],
        "auditLogs": [],
        "batches": [
            {
                "id": 101,
                "warehouseId": 1,
                "ownerId": 7,
                "skuId": 3,
                "quantity": 0,
                "reserved": 0,
                "availableQuantity": 0,
                "expiryDate": "2031-01-01",
                "status": "available",
                "frozen": False,
            }
        ],
        "stockLedger": [],
    }


# acceptance: AC-1
def test_ac1_case(tmp_path: Path) -> None:
    """M7 公开接口在独立测试（不启动应用服务）中完成核心行为：
    记账（record_ledger_entry）→ 查流水（list_stock_ledger）→ 查批次（list_batches/get_batch），
    并保持「同批次流水 delta 之和等于批次 quantity」的库存不变量。
    """
    data_dir = tmp_path / "m7_data"
    _write_store(data_dir, _seed_store())
    actor = _admin_actor()

    # 业务日期解析：显式 now 优先，格式 YYYY-MM-DD
    assert resolve_business_date(BUSINESS_DATE) == BUSINESS_DATE

    # 记账：收货 +10（批次由 0 起账，最终 quantity 应为 10）
    entry = record_ledger_entry(
        101,
        10,
        1,
        "receive",
        "INB-1",
        now=BUSINESS_DATE,
        data_dir=str(data_dir),
    )
    assert isinstance(entry, dict)
    assert entry["batchId"] == 101
    assert entry["delta"] == 10
    assert entry["beforeQuantity"] == 0
    assert entry["afterQuantity"] == 10
    assert entry["operatorId"] == 1
    assert entry["refType"] == "receive"
    assert entry["refId"] == "INB-1"
    assert str(entry["occurredAt"])[:10] == BUSINESS_DATE

    # 公开模型可直接构造并序列化
    ledger_model = StockLedgerEntry(**entry)
    assert ledger_model.to_dict()["delta"] == 10

    # 查流水：按 batchId 过滤，返回分页结构
    ledger_page = list_stock_ledger(
        actor,
        batch_id=101,
        page=1,
        page_size=100,
        data_dir=str(data_dir),
        now=BUSINESS_DATE,
    )
    assert isinstance(ledger_page, dict)
    items = ledger_page["items"]
    assert len(items) >= 1
    assert sum(item["delta"] for item in items) == 10
    assert ledger_page["total"] >= 1

    # 查批次列表：分页结构 + 库存不变量
    batches_page = list_batches(
        actor, page=1, page_size=500, data_dir=str(data_dir), now=BUSINESS_DATE
    )
    assert isinstance(batches_page, dict)
    batch_rows = batches_page["items"]
    assert len(batch_rows) == 1
    row = batch_rows[0]
    assert row["id"] == 101
    assert row["quantity"] >= row["reserved"] >= 0
    assert row["quantity"] - row["reserved"] >= 0

    # 查单个批次：流水 delta 之和等于批次 quantity
    detail = get_batch(actor, 101, data_dir=str(data_dir), now=BUSINESS_DATE)
    assert isinstance(detail, dict)
    assert detail["quantity"] == 10
    assert sum(item["delta"] for item in items) == detail["quantity"]

    # 公开模型可直接构造
    batch_model = Batch(
        id=101,
        warehouseId=1,
        ownerId=7,
        skuId=3,
        quantity=10,
        reserved=0,
        availableQuantity=10,
        expiryDate="2031-01-01",
        frozen=False,
    )
    assert batch_model.to_dict()["quantity"] == 10
