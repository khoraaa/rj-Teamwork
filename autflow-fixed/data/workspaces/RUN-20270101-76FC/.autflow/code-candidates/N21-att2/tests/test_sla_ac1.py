"""M5「SLA 工作日历、节假日与扫描告警」模块级验收测试。

AC-1：M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只调用设计公开接口：
- src.sla.service.get_work_hours / update_work_hours
- src.sla.service.list_holidays / add_holiday
- src.sla.service.compute_due_times
- src.sla.service.scan_sla / list_alerts
- src.sla.service.get_sla_state

数据准备全部落在 pytest 提供的临时目录（data_dir=tmp_path），按冻结契约的
共享存储格式写入临时 JSON 文件，不读写工作区 data/ 下的真实文件，
也不 import 应用装配入口（src.app）或其它模块实现。
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from src.sla.service import (
    add_holiday,
    compute_due_times,
    get_sla_state,
    get_work_hours,
    list_alerts,
    list_holidays,
    scan_sla,
    update_work_hours,
)

TENANT_ID = "tenant-m5-ac1"
ADMIN_ID = "user-admin-m5"
EMPLOYEE_ID = "user-employee-m5"
TICKET_ID = "ticket-m5-ac1-0001"

# 2025-01-06 是周一（全局约束 AC-M2-01 已固定该业务时间）。
TICKET_CREATED_AT = "2025-01-06T09:00:00Z"
TICKET_FIRST_RESPONSE_DUE_AT = "2025-01-06T09:30:00Z"
TICKET_RESOLUTION_DUE_AT = "2025-01-06T13:00:00Z"
SCAN_NOW = "2025-01-06T10:00:00Z"


def _as_mapping(obj: Any) -> dict:
    """兼容 dict / Pydantic / dataclass / 带 to_dict 的普通模型对象。"""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return obj.model_dump()
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if hasattr(obj, "dict") and callable(obj.dict):
        return obj.dict()
    raise TypeError(f"无法把 {type(obj)!r} 转为映射：公开接口应返回可 JSON 化的对象")


def _as_list(value: Any) -> list:
    if isinstance(value, (list, tuple)):
        return list(value)
    raise TypeError(f"期望数组，实际得到 {type(value)!r}")


def _holiday_dates(payload: Any) -> set[str]:
    """把 HolidayList 归一化为日期字符串集合（兼容 str 与 {date: ...} 两种条目）。"""
    items = _as_list(_as_mapping(payload)["holidays"])
    dates: set[str] = set()
    for item in items:
        if isinstance(item, str):
            dates.add(item)
        else:
            dates.add(str(_as_mapping(item)["date"]))
    return dates


def _alert_entries(payload: Any) -> list[dict]:
    return [_as_mapping(item) for item in _as_list(_as_mapping(payload)["alerts"])]


def _admin_actor() -> dict:
    return {
        "id": ADMIN_ID,
        "user_id": ADMIN_ID,
        "tenant_id": TENANT_ID,
        "role": "tenant_admin",
    }


def _employee_actor() -> dict:
    return {
        "id": EMPLOYEE_ID,
        "user_id": EMPLOYEE_ID,
        "tenant_id": TENANT_ID,
        "role": "employee",
    }


@pytest.fixture()
def data_dir(tmp_path: Path) -> str:
    """按冻结契约的共享存储格式准备隔离数据目录：sla.json + tickets.json。"""
    sla_state = {
        TENANT_ID: {
            "work_hours": {
                "weekdays": [1, 2, 3, 4, 5],
                "start": "09:00",
                "end": "18:00",
                "timezone": "UTC",
            },
            "holidays": [],
            "policies": {
                "P1": {
                    "priority": "P1",
                    "first_response_minutes": 30,
                    "resolution_minutes": 240,
                },
                "P2": {
                    "priority": "P2",
                    "first_response_minutes": 60,
                    "resolution_minutes": 480,
                },
                "P3": {
                    "priority": "P3",
                    "first_response_minutes": 120,
                    "resolution_minutes": 1440,
                },
                "P4": {
                    "priority": "P4",
                    "first_response_minutes": 240,
                    "resolution_minutes": 2880,
                },
            },
            "alerts": [],
        }
    }
    (tmp_path / "sla.json").write_text(
        json.dumps(sla_state, ensure_ascii=False), encoding="utf-8"
    )

    ticket = {
        "id": TICKET_ID,
        "tenant_id": TENANT_ID,
        "title": "printer-down",
        "description": "无法打印",
        "priority": "P1",
        "status": "open",
        "created_by": EMPLOYEE_ID,
        "assignee_id": None,
        "first_response_due_at": TICKET_FIRST_RESPONSE_DUE_AT,
        "resolution_due_at": TICKET_RESOLUTION_DUE_AT,
        "first_response_at": None,
        "resolved_at": None,
        "closed_at": None,
        "version": 1,
        "created_at": TICKET_CREATED_AT,
        "updated_at": TICKET_CREATED_AT,
    }
    (tmp_path / "tickets.json").write_text(
        json.dumps([ticket], ensure_ascii=False), encoding="utf-8"
    )
    return str(tmp_path)


# acceptance: AC-1
def test_ac1_case(data_dir: str) -> None:
    """M5 公开接口在不启动应用服务的情况下完成「工作日历 → 节假日 → 期限计算 → 扫描告警」核心行为。"""
    # 1) 读取工作日历：默认周一至周五 09:00-18:00 UTC。
    work_hours = _as_mapping(get_work_hours(_admin_actor(), data_dir=data_dir))
    assert [int(day) for day in _as_list(work_hours["weekdays"])] == [1, 2, 3, 4, 5]
    assert work_hours["start"] == "09:00"
    assert work_hours["end"] == "18:00"
    assert work_hours["timezone"] == "UTC"

    # 2) 更新工作日历：返回更新后的 WorkHours。
    updated = _as_mapping(
        update_work_hours(
            _admin_actor(),
            {
                "weekdays": [1, 2, 3, 4, 5],
                "start": "09:00",
                "end": "18:00",
                "timezone": "UTC",
            },
            data_dir=data_dir,
        )
    )
    assert [int(day) for day in _as_list(updated["weekdays"])] == [1, 2, 3, 4, 5]
    assert updated["start"] == "09:00"
    assert updated["end"] == "18:00"

    # 3) 新增节假日并回读列表。
    holiday = _as_mapping(
        add_holiday(_admin_actor(), {"date": "2025-01-07"}, data_dir=data_dir)
    )
    assert holiday["date"] == "2025-01-07"
    assert "2025-01-07" in _holiday_dates(
        list_holidays(_admin_actor(), data_dir=data_dir)
    )

    # 4) 期限计算：2025-01-06（周一）17:45 创建 P1，跨过 18:00 收工与 01-07 节假日，
    #    首次响应 30 分钟 -> 2025-01-08T09:15:00Z；解决 240 分钟 -> 2025-01-08T12:45:00Z。
    due = _as_mapping(
        compute_due_times(
            TENANT_ID, "P1", "2025-01-06T17:45:00Z", data_dir=data_dir
        )
    )
    assert due["first_response_due_at"] == "2025-01-08T09:15:00Z"
    assert due["resolution_due_at"] == "2025-01-08T12:45:00Z"
    assert str(due["first_response_due_at"]).endswith("Z")
    assert str(due["resolution_due_at"]).endswith("Z")

    # 5) 扫描 SLA：APP_NOW=10:00 时 09:30 到期的 P1 工单已超期，产生 OVERDUE 告警。
    scan_result = _as_mapping(
        scan_sla(_admin_actor(), now=SCAN_NOW, data_dir=data_dir)
    )
    scanned_alerts = _alert_entries(scan_result)
    assert any(
        alert["ticket_id"] == TICKET_ID and alert["alert_type"] == "OVERDUE"
        for alert in scanned_alerts
    ), f"扫描结果中应包含 {TICKET_ID} 的 OVERDUE 告警，实际为 {scanned_alerts!r}"
    assert scan_result["first_response_minutes"] == 30
    assert scan_result["resolution_minutes"] == 240

    # 6) 告警列表：持久化后的告警可通过 list_alerts 读取，且时间以 Z 结尾。
    stored_alerts = _alert_entries(list_alerts(_admin_actor(), data_dir=data_dir))
    matches = [
        alert
        for alert in stored_alerts
        if alert["ticket_id"] == TICKET_ID and alert["alert_type"] == "OVERDUE"
    ]
    assert matches, f"告警列表应包含 {TICKET_ID} 的 OVERDUE 告警，实际为 {stored_alerts!r}"
    assert str(matches[0]["due_at"]).endswith("Z")
    assert str(matches[0]["created_at"]).endswith("Z")

    # 7) 租户 SLA 状态聚合了契约约定的四段结构。
    state = _as_mapping(get_sla_state(TENANT_ID, data_dir=data_dir))
    for key in ("work_hours", "holidays", "policies", "alerts"):
        assert key in state, f"SLA 状态缺少字段 {key}，实际键为 {sorted(state)!r}"


# acceptance: AC-1
def test_ac1_weekend_and_holiday_boundary(data_dir: str) -> None:
    """边界：周五收工前创建、周末与周一节假日连续跳过时，期限推进到下一个工作日。"""
    update_work_hours(
        _admin_actor(),
        {"weekdays": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00"},
        data_dir=data_dir,
    )
    add_holiday(_admin_actor(), {"date": "2025-01-13"}, data_dir=data_dir)

    # 2025-01-10 周五 17:45 创建 P1：15 分钟后收工，剩余 15 分钟顺延；
    # 01-11/01-12 为周末、01-13 为节假日 -> 01-14（周二）09:15。
    due = _as_mapping(
        compute_due_times(
            TENANT_ID, "P1", "2025-01-10T17:45:00Z", data_dir=data_dir
        )
    )
    assert due["first_response_due_at"] == "2025-01-14T09:15:00Z"


# acceptance: AC-1
def test_ac1_employee_cannot_update_work_hours(data_dir: str) -> None:
    """异常：非租户管理员调用 update_work_hours 应被拒绝（设计错误状态 403）。"""
    with pytest.raises(Exception):
        update_work_hours(
            _employee_actor(),
            {"weekdays": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00"},
            data_dir=data_dir,
        )
