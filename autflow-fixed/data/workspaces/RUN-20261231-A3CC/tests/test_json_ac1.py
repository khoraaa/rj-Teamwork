"""M10 本地 JSON 持久化与单进程并发安全 —— AC-1 模块级验收测试。

# acceptance: AC-1
M10 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

仅调用设计 public_api 中声明的公开入口：
    src.json.service.resolve_data_file / create_default_store / ensure_store /
        read_store / write_store / transaction / validate_store /
        atomic_write_json / read_json_file / list_batches
    src.json.models.BatchRecord / LedgerEntry / JsonStoreData / AllocationResult /
        JsonStoreError / JsonValidationError / JsonIntegrityError / JsonStorageError
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from src.json.models import (
    AllocationResult,
    BatchRecord,
    JsonIntegrityError,
    JsonStorageError,
    JsonStoreData,
    JsonStoreError,
    JsonValidationError,
    LedgerEntry,
)
from src.json.service import (
    atomic_write_json,
    create_default_store,
    ensure_store,
    list_batches,
    read_json_file,
    read_store,
    resolve_data_file,
    transaction,
    validate_store,
    write_store,
)


# ---------------------------------------------------------------------------
# 辅助：把任意模型/映射归一化为 dict（兼容 dict / to_dict / dataclass）
# ---------------------------------------------------------------------------
def _as_mapping(obj):
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    if hasattr(obj, "__dataclass_fields__"):
        import dataclasses

        return dataclasses.asdict(obj)
    raise AssertionError(f"无法归一化对象: {type(obj)!r}")


def _sample_batch(batch_id: str = "b-1", quantity: int = 10, reserved: int = 0) -> dict:
    return {
        "id": batch_id,
        "batchNo": "BN-001",
        "warehouseId": "wh-1",
        "ownerId": "own-1",
        "skuId": "sku-1",
        "quantity": quantity,
        "reserved": reserved,
        "expiryDate": "2030-01-01",
        "frozen": False,
        "receivedAt": "2025-03-10",
        "createdAt": "2025-03-10",
        "updatedAt": "2025-03-10",
    }


def _sample_ledger(batch_id: str = "b-1", delta: int = 10, entry_id: str = "l-1") -> dict:
    return {
        "id": entry_id,
        "batchId": batch_id,
        "delta": delta,
        "type": "receive",
        "occurredAt": "2025-03-10",
        "refType": "inbound",
        "refId": "in-1",
        "operatorId": "u-1",
        "warehouseId": "wh-1",
        "ownerId": "own-1",
        "note": "",
    }


# ---------------------------------------------------------------------------
# AC-1：正常路径 —— 默认存储 → 写入 → 读取 → 校验
# ---------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_case(tmp_path: Path) -> None:
    data_file = tmp_path / "app_data.json"

    # 1) resolve_data_file 支持显式路径
    assert resolve_data_file(str(data_file)) == str(data_file.resolve())

    # 2) create_default_store 生成契约根结构
    store = create_default_store("2025-03-10")
    assert store["version"] == 1
    assert store["updatedAt"] == "2025-03-10"
    for key in ("batches", "stockLedger", "allocations", "outboundOrders"):
        assert store[key] == []

    # 3) ensure_store 落盘并返回可读结构
    ensured = ensure_store(str(data_file), now="2025-03-10")
    assert isinstance(ensured, dict)
    assert data_file.exists()

    # 4) 写入一条自洽的批次 + 流水（delta 之和 == quantity）
    store = read_store(str(data_file))
    store["batches"] = [_sample_batch("b-1", quantity=10, reserved=0)]
    store["stockLedger"] = [_sample_ledger("b-1", delta=10)]
    validate_store(store)
    write_store(store, str(data_file))

    # 5) 重新读取，数据完整往返
    reloaded = read_store(str(data_file))
    assert len(reloaded["batches"]) == 1
    assert reloaded["batches"][0]["id"] == "b-1"
    assert reloaded["batches"][0]["quantity"] == 10
    assert reloaded["stockLedger"][0]["delta"] == 10

    # 6) 数据文件是合法 JSON
    raw = json.loads(data_file.read_text(encoding="utf-8"))
    assert raw["batches"][0]["skuId"] == "sku-1"

    # 7) 事务提交后可见
    def _mutate(current: dict) -> dict:
        current["batches"].append(_sample_batch("b-2", quantity=5, reserved=0))
        current["stockLedger"].append(_sample_ledger("b-2", delta=5, entry_id="l-2"))
        return current

    transaction(_mutate, str(data_file))
    after = read_store(str(data_file))
    assert {b["id"] for b in after["batches"]} == {"b-1", "b-2"}

    # 8) list_batches 能列出批次
    batches = list_batches(str(data_file))
    assert len(batches) == 2

    # 9) 无 .tmp 残留
    leftovers = [p.name for p in data_file.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


# ---------------------------------------------------------------------------
# AC-1：边界路径 —— 空存储、原子写入与模型序列化
# ---------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_atomic_write_and_models(tmp_path: Path) -> None:
    target = tmp_path / "atomic.json"

    atomic_write_json(str(target), {"hello": "世界", "n": 1})
    assert read_json_file(str(target)) == {"hello": "世界", "n": 1}
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []

    # 模型 to_dict / from_dict 往返
    batch = BatchRecord.from_dict(_sample_batch("b-9", quantity=7, reserved=2))
    assert _as_mapping(batch)["quantity"] == 7
    assert _as_mapping(batch)["reserved"] == 2

    entry = LedgerEntry.from_dict(_sample_ledger("b-9", delta=7, entry_id="l-9"))
    assert _as_mapping(entry)["delta"] == 7

    store_data = JsonStoreData()
    assert store_data.version == 1

    alloc = AllocationResult(batchId="b-9", quantity=3, released=0)
    alloc_mapping = _as_mapping(alloc)
    assert alloc_mapping["batchId"] == "b-9"
    assert alloc_mapping["quantity"] == 3
    assert alloc_mapping["released"] == 0


# ---------------------------------------------------------------------------
# AC-1：异常路径 —— 校验失败与存储错误均为 JsonStoreError 子类
# ---------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_validation_and_storage_errors(tmp_path: Path) -> None:
    # 批次 quantity < reserved 违反不变量
    bad = create_default_store("2025-03-10")
    bad["batches"] = [_sample_batch("b-1", quantity=1, reserved=5)]
    with pytest.raises(JsonIntegrityError):
        validate_store(bad)

    # 流水汇总与 quantity 不一致
    inconsistent = create_default_store("2025-03-10")
    inconsistent["batches"] = [_sample_batch("b-1", quantity=10, reserved=0)]
    inconsistent["stockLedger"] = [_sample_ledger("b-1", delta=4)]
    with pytest.raises(JsonIntegrityError):
        validate_store(inconsistent)

    # 异常类型层级与响应结构
    assert issubclass(JsonValidationError, JsonStoreError)
    assert issubclass(JsonIntegrityError, JsonStoreError)
    assert issubclass(JsonStorageError, JsonStoreError)

    err = JsonValidationError("参数非法")
    body = _as_mapping(err)
    assert body["code"] == "VALIDATION_ERROR"
    assert body["message"] == "参数非法"
    assert err.status == 400

    # 读取损坏的 JSON 文件应抛出 JsonStoreError 家族异常
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(JsonStoreError):
        read_json_file(str(broken))


# ---------------------------------------------------------------------------
# AC-1：单进程并发安全 —— 多线程事务不丢失更新
# ---------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_single_process_concurrency(tmp_path: Path) -> None:
    data_file = tmp_path / "concurrent.json"
    ensure_store(str(data_file), now="2025-03-10")

    def _worker(index: int) -> None:
        def _mutate(current: dict) -> dict:
            current["batches"].append(_sample_batch(f"b-{index}", quantity=1, reserved=0))
            current["stockLedger"].append(
                _sample_ledger(f"b-{index}", delta=1, entry_id=f"l-{index}")
            )
            return current

        transaction(_mutate, str(data_file))

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    final = read_store(str(data_file))
    assert len(final["batches"]) == 20
    assert len(final["stockLedger"]) == 20
    validate_store(final)

    # 数据文件仍是合法 JSON 且无 .tmp 残留
    json.loads(data_file.read_text(encoding="utf-8"))
    assert [p.name for p in data_file.parent.iterdir() if p.name.endswith(".tmp")] == []
