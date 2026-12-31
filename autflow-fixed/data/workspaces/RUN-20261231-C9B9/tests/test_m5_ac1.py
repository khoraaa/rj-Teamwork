"""M5 医生就诊完成与预约查询：模块级公开接口测试（不启动应用服务）。

AC-1：M5 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。
"""
from __future__ import annotations

import json

import pytest

from src.m5.service import (
    complete_appointment,
    list_appointments,
    list_my_appointments,
)

NOW = "2030-03-05T09:00:00+08:00"

SCHEDULES = [
    {
        "id": "s1",
        "doctorId": "d1",
        "departmentId": "dept1",
        "date": "2030-03-05",
        "startTime": "09:00",
        "endTime": "09:30",
        "capacity": 2,
        "bookedCount": 2,
    },
    {
        "id": "s2",
        "doctorId": "d2",
        "departmentId": "dept2",
        "date": "2030-03-05",
        "startTime": "10:00",
        "endTime": "10:30",
        "capacity": 2,
        "bookedCount": 1,
    },
]

APPOINTMENTS = [
    {
        "id": "a1",
        "scheduleId": "s1",
        "patientId": "p1",
        "doctorId": "d1",
        "departmentId": "dept1",
        "date": "2030-03-05",
        "startTime": "09:00",
        "endTime": "09:30",
        "status": "booked",
        "note": "",
        "createdAt": "2030-03-04T09:00:00+08:00",
        "updatedAt": "2030-03-04T09:00:00+08:00",
    },
    {
        "id": "a2",
        "scheduleId": "s2",
        "patientId": "p2",
        "doctorId": "d2",
        "departmentId": "dept2",
        "date": "2030-03-05",
        "startTime": "10:00",
        "endTime": "10:30",
        "status": "booked",
        "note": "",
        "createdAt": "2030-03-04T09:05:00+08:00",
        "updatedAt": "2030-03-04T09:05:00+08:00",
    },
]

DOCTOR_D1 = {"userId": "d1", "role": "doctor"}
PATIENT_P1 = {"userId": "p1", "role": "patient"}
ADMIN = {"userId": "admin1", "role": "admin"}


@pytest.fixture()
def data_dir(tmp_path):
    """在临时目录准备 appointments.json 与 schedules.json。"""
    (tmp_path / "schedules.json").write_text(
        json.dumps(SCHEDULES, ensure_ascii=False), encoding="utf-8"
    )
    (tmp_path / "appointments.json").write_text(
        json.dumps(APPOINTMENTS, ensure_ascii=False), encoding="utf-8"
    )
    return tmp_path


def _items(response):
    """从列表响应中取出 items（dict 或带 to_dict 的对象均支持）。"""
    if isinstance(response, dict):
        return response.get("items", [])
    if hasattr(response, "to_dict"):
        return response.to_dict().get("items", [])
    return list(response)


# acceptance: AC-1
def test_ac1_case(data_dir):
    """M5 公开接口在独立测试中可完成核心行为：完成就诊、重复完成冲突、查询预约。"""
    # 1) 医生完成自己排班上的预约
    completed = complete_appointment(
        appointment_id="a1",
        note="已就诊",
        actor=DOCTOR_D1,
        data_dir=str(data_dir),
        now=NOW,
    )
    assert completed["status"] == "completed"
    assert completed["note"] == "已就诊"

    # 2) 重复完成同一预约 -> 409 冲突
    with pytest.raises(Exception) as exc_info:
        complete_appointment(
            appointment_id="a1",
            note="已就诊",
            actor=DOCTOR_D1,
            data_dir=str(data_dir),
            now=NOW,
        )
    assert getattr(exc_info.value, "status", None) == 409

    # 3) 医生按日期查看自己排班的预约
    doctor_items = _items(
        list_appointments(
            actor=DOCTOR_D1, date="2030-03-05", data_dir=str(data_dir), now=NOW
        )
    )
    assert [item["id"] for item in doctor_items] == ["a1"]
    assert all(item["doctorId"] == "d1" for item in doctor_items)

    # 4) 管理员可查看全部预约（含不同医生、不同病人）
    admin_items = _items(list_appointments(actor=ADMIN, data_dir=str(data_dir), now=NOW))
    assert {item["id"] for item in admin_items} == {"a1", "a2"}
    assert {item["doctorId"] for item in admin_items} == {"d1", "d2"}

    # 5) 病人只能查看自己的预约
    mine = _items(list_my_appointments(actor=PATIENT_P1, data_dir=str(data_dir), now=NOW))
    assert [item["id"] for item in mine] == ["a1"]
    assert all(item["patientId"] == "p1" for item in mine)
