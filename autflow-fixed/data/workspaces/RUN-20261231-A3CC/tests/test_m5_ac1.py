"""M5「统一业务时间与过期检查」模块级验收测试（不启动应用服务）。

只调用设计文档 docs/design-m5.md 公开接口清单中声明的 src.m5.service 入口。
"""
from __future__ import annotations

import pytest

from src.m5 import service as m5_service


# acceptance: AC-1
def test_ac1_case(tmp_path):
    """M5 公开接口在独立测试中可完成核心行为（不启动应用服务）。

    仅验证：统一业务时间解析 + 过期判断 + 过滤可分配批次 + 过期检查动作
    通过公开入口即可完成，且不依赖应用服务。
    """
    data_dir = str(tmp_path)

    # 1) 统一业务时间：显式 now 优先，返回 YYYY-MM-DD
    business_date = m5_service.resolve_business_date("2025-03-10")
    assert business_date == "2025-03-10"

    # 2) 过期判断：业务日期晚于 expiryDate 才过期，当天仍可用
    assert m5_service.is_expired("2025-01-31", "2025-02-01") is True
    assert m5_service.is_expired("2025-01-31", "2025-01-31") is False

    # 3) 批次可分配性：过期批次不可分配
    expired_batch = {
        "id": "b-expired",
        "warehouseId": "wh-a",
        "skuId": "sku-1",
        "quantity": 10,
        "reserved": 0,
        "expiryDate": "2025-01-31",
        "status": "available",
        "frozen": False,
    }
    fresh_batch = {
        "id": "b-fresh",
        "warehouseId": "wh-a",
        "skuId": "sku-1",
        "quantity": 10,
        "reserved": 0,
        "expiryDate": "2025-12-31",
        "status": "available",
        "frozen": False,
    }
    assert m5_service.is_batch_expired(expired_batch, "2025-02-01") is True
    assert m5_service.is_batch_allocatable(expired_batch, "2025-02-01") is False
    assert m5_service.is_batch_allocatable(fresh_batch, "2025-02-01") is True

    # 4) 过滤可分配批次：只保留未过期批次
    allocatable = m5_service.filter_allocatable_batches(
        [expired_batch, fresh_batch], "2025-02-01"
    )
    assert [b["id"] for b in allocatable] == ["b-fresh"]

    # 5) 过期检查动作：公开入口可独立执行并返回响应结构
    result = m5_service.expire_check(
        data_dir,
        "supervisor",
        "sup-1",
        "wh-a",
        "wh-a",
        now="2025-02-01",
    )
    assert isinstance(result, dict)
    assert isinstance(result.get("expired"), int)
    assert result.get("businessDate") == "2025-02-01"
