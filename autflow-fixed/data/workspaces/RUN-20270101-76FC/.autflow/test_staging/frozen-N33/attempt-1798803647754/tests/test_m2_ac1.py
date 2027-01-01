# acceptance: AC-1
"""M2 模块级验收测试：公开接口在独立测试中可完成核心行为（不启动应用服务）。

覆盖分析：
- AC-1 要求 M2 模块声明的公开接口（src.m2.service / src.m2.models）可以在不启动
  应用服务的前提下直接调用并完成核心行为。
- 所有数据均写入 pytest 临时目录（data_dir 参数），不读写工作区 data/。
- 时间基准使用规格的 APP_NOW=2025-01-06T09:00:00Z（周一），工作日 09:00-18:00、无节假日。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.m2.models import SlaPolicy, TicketCreateRequest
from src.m2.service import (
    ServiceError,
    calculate_due_times,
    create_ticket,
    list_sla_policies,
)

WORK_HOURS = {
    "weekdays": [1, 2, 3, 4, 5],
    "start": "09:00",
    "end": "18:00",
    "timezone": "UTC",
}

POLICIES = {
    "P1": {"first_response_minutes": 30, "resolution_minutes": 240},
    "P2": {"first_response_minutes": 60, "resolution_minutes": 480},
    "P3": {"first_response_minutes": 240, "resolution_minutes": 1440},
    "P4": {"first_response_minutes": 480, "resolution_minutes": 2880},
}

TENANT_ID = "tenant-m2"
NOW_ISO = "2025-01-06T09:00:00Z"


@pytest.fixture()
def data_dir(tmp_path: Path) -> str:
    """按契约格式准备隔离数据目录：共享 SLA 结构与空工单数组。"""
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    sla = {
        TENANT_ID: {
            "work_hours": WORK_HOURS,
            "holidays": [],
            "policies": POLICIES,
            "alerts": [],
        }
    }
    (root / "sla.json").write_text(
        json.dumps(sla, ensure_ascii=False), encoding="utf-8"
    )
    (root / "tickets.json").write_text("[]", encoding="utf-8")
    return str(root)


@pytest.fixture()
def employee_actor() -> dict:
    """M1 共享认证协议解析后的员工 actor（id 与 user_id 相同）。"""
    return {
        "id": "user-emp-1",
        "user_id": "user-emp-1",
        "tenant_id": TENANT_ID,
        "role": "employee",
    }


@pytest.fixture()
def tenant_admin_actor() -> dict:
    """M1 共享认证协议解析后的租户管理员 actor。"""
    return {
        "id": "user-admin-1",
        "user_id": "user-admin-1",
        "tenant_id": TENANT_ID,
        "role": "tenant_admin",
    }


def test_ac1_case(
    data_dir: str, employee_actor: dict
) -> None:
    """AC-1：不启动应用服务，直接调用 service.create_ticket 完成工单创建核心行为。"""
    ticket = create_ticket(
        title="printer-down",
        description="无法打印",
        priority="P1",
        actor=employee_actor,
        data_dir=data_dir,
        now=NOW_ISO,
    )

    assert isinstance(ticket, dict), "create_ticket 应直接返回工单对象 dict"
    assert ticket["id"], "工单对象必须包含非空 id"
    assert ticket["title"] == "printer-down"
    assert ticket["description"] == "无法打印"
    assert ticket["priority"] == "P1"
    assert ticket["tenant_id"] == TENANT_ID
    assert ticket["status"] == "new"
    assert ticket["created_by"] == "user-emp-1"
    assert isinstance(ticket["version"], int) and ticket["version"] >= 1
    assert ticket["first_response_due_at"] == "2025-01-06T09:30:00Z"
    assert ticket["resolution_due_at"] == "2025-01-06T13:00:00Z"

    stored = json.loads(
        (Path(data_dir) / "tickets.json").read_text(encoding="utf-8")
    )
    assert isinstance(stored, list) and len(stored) == 1
    assert stored[0]["id"] == ticket["id"]


def test_ac1_calculate_due_times_public_api() -> None:
    """AC-1：calculate_due_times 公开函数可独立完成期限计算核心行为。"""
    result = calculate_due_times(
        start_iso=NOW_ISO,
        priority="P1",
        work_hours=WORK_HOURS,
        holidays=[],
        policies=POLICIES,
    )

    assert isinstance(result, dict)
    assert result["first_response_due_at"] == "2025-01-06T09:30:00Z"
    assert result["resolution_due_at"] == "2025-01-06T13:00:00Z"


def test_ac1_list_sla_policies_public_api(
    data_dir: str, tenant_admin_actor: dict
) -> None:
    """AC-1：list_sla_policies 公开函数可独立读取本租户 SLA 策略。"""
    result = list_sla_policies(actor=tenant_admin_actor, data_dir=data_dir)

    assert isinstance(result, dict)
    assert "items" in result, "SLA 策略列表必须使用共享结构 {items: []}"
    items = result["items"]
    assert isinstance(items, list)
    by_priority = {item["priority"]: item for item in items}
    assert set(by_priority) >= {"P1", "P2", "P3", "P4"}
    assert by_priority["P1"]["first_response_minutes"] == 30
    assert by_priority["P1"]["resolution_minutes"] == 240


def test_ac1_models_public_api() -> None:
    """AC-1：M2 公开模型类可直接构造并承载契约字段。"""
    request = TicketCreateRequest(
        title="printer-down", description="无法打印", priority="P1"
    )
    assert request.title == "printer-down"
    assert request.description == "无法打印"
    assert request.priority == "P1"

    policy = SlaPolicy(
        priority="P1", first_response_minutes=30, resolution_minutes=240
    )
    assert policy.priority == "P1"
    assert policy.first_response_minutes == 30
    assert policy.resolution_minutes == 240


def test_ac1_invalid_priority_raises_service_error(
    data_dir: str, employee_actor: dict
) -> None:
    """AC-1（异常路径）：非法 priority 由服务层以 ServiceError 拒绝，不落盘。"""
    with pytest.raises(ServiceError):
        create_ticket(
            title="printer-down",
            description="无法打印",
            priority="P9",
            actor=employee_actor,
            data_dir=data_dir,
            now=NOW_ISO,
        )

    stored = json.loads(
        (Path(data_dir) / "tickets.json").read_text(encoding="utf-8")
    )
    assert stored == []
