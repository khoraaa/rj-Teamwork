"""M2 排班管理 —— AC-1：M2 模块公开接口在独立测试中可完成核心行为（不启动应用服务）。

仅使用设计文档 docs/design-m2.md 的 public_api 清单：
- src.m2.models.Schedule
- src.m2.service.create_schedule / list_schedules / get_schedule
- src.api.m2.handle_request
不 import src.app，不启动任何 HTTP 服务。
"""

import json

import pytest

from src.m2 import service as m2_service
from src.api import m2 as m2_api


ADMIN_SESSION = {"role": "admin", "userId": "admin1"}
PATIENT_SESSION = {"role": "patient", "userId": "p1"}

NOW = "2030-03-05T08:00:00+08:00"


def _as_mapping(obj):
    """通用映射转换：dict / to_dict() / model_dump() / dataclass 均兼容。"""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return obj.model_dump()
    if hasattr(obj, "dict") and callable(obj.dict):
        return obj.dict()
    import dataclasses

    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    raise AssertionError(f"无法将返回值转换为映射: {type(obj)!r}")


@pytest.fixture
def data_dir(tmp_path):
    d = tmp_path / "m2_data"
    d.mkdir()
    return str(d)


# acceptance: AC-1
def test_ac1_case(data_dir):
    """M2 公开接口可直接完成创建/查询排班的核心行为，无需启动应用服务。"""
    created = m2_service.create_schedule(
        doctor_id="d1",
        date="2030-03-05",
        start_time="09:00",
        end_time="09:30",
        capacity=1,
        department_id="dept1",
        data_dir=data_dir,
        now=NOW,
    )
    created_map = _as_mapping(created)
    for field in ("id", "doctorId", "departmentId", "date", "startTime", "endTime", "capacity"):
        assert field in created_map, f"create_schedule 返回缺少字段 {field}"
    assert created_map["doctorId"] == "d1"
    assert created_map["date"] == "2030-03-05"
    assert created_map["startTime"] == "09:00"
    assert created_map["endTime"] == "09:30"
    assert created_map["capacity"] == 1

    schedule_id = created_map["id"]

    fetched = _as_mapping(m2_service.get_schedule(schedule_id, data_dir=data_dir))
    assert fetched["id"] == schedule_id
    assert fetched["doctorId"] == "d1"

    listed = _as_mapping(
        m2_service.list_schedules(
            doctor_id="d1",
            department_id="dept1",
            date="2030-03-05",
            data_dir=data_dir,
        )
    )
    items = listed["items"]
    assert len(items) == 1
    assert items[0]["id"] == schedule_id

    status, body = m2_api.handle_request(
        "POST",
        "/api/schedules",
        body={
            "doctorId": "d2",
            "departmentId": "dept1",
            "date": "2030-03-05",
            "startTime": "09:00",
            "endTime": "09:30",
            "capacity": 2,
        },
        session=ADMIN_SESSION,
        data_dir=data_dir,
        now=NOW,
    )
    assert status == 201
    assert body["doctorId"] == "d2"
    assert body["capacity"] == 2

    status2, body2 = m2_api.handle_request(
        "GET",
        "/api/schedules",
        query={"doctorId": "d1", "departmentId": "dept1", "date": "2030-03-05"},
        session=PATIENT_SESSION,
        data_dir=data_dir,
    )
    assert status2 == 200
    assert len(body2["items"]) == 1
    assert body2["items"][0]["doctorId"] == "d1"

    # 响应可被序列化为 JSON（接口统一 JSON）
    json.dumps(body2)
