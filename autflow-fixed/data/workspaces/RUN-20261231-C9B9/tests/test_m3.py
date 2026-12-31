"""M3「预约与取消」模块级验收测试（不启动应用服务）。

AC-1: M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

模块边界：只 import 本模块声明的实现文件（src.m3.models、src.m3.service、
src.api.m3），不 import 其他模块实现，不启动 HTTP 服务，不读写工作区共享数据文件。
数据目录统一使用 tmp_path 隔离，并通过 data_dir=str(tmp_path) 显式传参。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime

import pytest

from src.m3 import service as m3_service

# 固定业务时间（APP_NOW 口径，+08:00）
APP_NOW = "2030-03-05T08:00:00+08:00"
SCHEDULE_DATE = "2030-03-05"

PATIENT_A = "u-patient-1"
PATIENT_B = "u-patient-2"
ADMIN_ID = "admin"
DOCTOR_1 = "d1"
DOCTOR_2 = "d2"

_SCHEDULE_FIELDS = (
    "id",
    "doctorId",
    "departmentId",
    "date",
    "startTime",
    "endTime",
    "capacity",
    "bookedCount",
)

_APPOINTMENT_FIELDS = (
    "id",
    "patientId",
    "scheduleId",
    "status",
    "createdAt",
    "note",
)


def _as_mapping(obj):
    """兼容 dict / 带 to_dict() 的普通类 / pydantic / dataclass 的取值适配。"""
    if isinstance(obj, dict):
        return obj
    for attr in ("model_dump", "dict", "to_dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            data = fn()
            if isinstance(data, dict):
                return data
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    mapping = {}
    for name in _SCHEDULE_FIELDS + _APPOINTMENT_FIELDS:
        if hasattr(obj, name):
            mapping[name] = getattr(obj, name)
    return mapping


def _seed_schedules(data_dir, schedules=None):
    """在隔离数据目录中初始化 schedules.json（契约实体字段）。"""
    if schedules is None:
        schedules = [
            {
                "id": "s1",
                "doctorId": DOCTOR_1,
                "departmentId": "dept1",
                "date": SCHEDULE_DATE,
                "startTime": "09:00",
                "endTime": "09:30",
                "capacity": 1,
                "bookedCount": 0,
            },
            {
                "id": "s2",
                "doctorId": DOCTOR_2,
                "departmentId": "dept2",
                "date": SCHEDULE_DATE,
                "startTime": "09:15",
                "endTime": "09:45",
                "capacity": 2,
                "bookedCount": 0,
            },
        ]
    path = data_dir / "schedules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(schedules, ensure_ascii=False), encoding="utf-8")
    return schedules


def _read_schedules(data_dir):
    path = data_dir / "schedules.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _schedule_by_id(data_dir, schedule_id):
    for item in _read_schedules(data_dir):
        if item.get("id") == schedule_id:
            return item
    raise AssertionError(f"schedules.json 中未找到排班 {schedule_id}")


def _read_appointments(data_dir):
    path = data_dir / "appointments.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))


# acceptance: AC-1
def test_ac1_case(tmp_path):
    """M3 公开接口在独立测试中完成核心行为：预约成功 + 取消释放号源。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    # 1) 预约前号源为 0
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 0

    # 2) 公开入口：病人预约未来且开放的排班
    created = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )
    for name in _APPOINTMENT_FIELDS:
        assert name in created, f"预约响应缺少字段 {name}: {created!r}"
    assert created["status"] == "booked"
    assert created["patientId"] == PATIENT_A
    assert created["scheduleId"] == "s1"
    # 时间字段为 ISO 字符串，需解析后再校验
    assert datetime.fromisoformat(created["createdAt"]) is not None

    # 3) 预约后号源 +1
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1

    appointment_id = created["id"]

    # 4) 公开入口：病人本人取消自己的预约
    cancelled = _as_mapping(
        m3_service.cancel_appointment(
            appointment_id=appointment_id,
            actor_id=PATIENT_A,
            actor_role="patient",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["id"] == appointment_id

    # 5) 取消后号源释放
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 0

    # 6) 预约记录状态被持久化为 cancelled
    stored = [
        item
        for item in _read_appointments(data_dir)
        if item.get("id") == appointment_id
    ]
    assert stored, f"appointments.json 中未找到预约 {appointment_id}"
    assert stored[0]["status"] == "cancelled"


# acceptance: AC-1
def test_ac1_release_capacity_allows_new_booking(tmp_path):
    """取消释放号源后，另一位病人可以预约同一排班。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    first = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1

    m3_service.cancel_appointment(
        appointment_id=first["id"],
        actor_id=PATIENT_A,
        actor_role="patient",
        data_dir=str(data_dir),
        now=APP_NOW,
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 0

    second = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_B,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )
    assert second["status"] == "booked"
    assert second["patientId"] == PATIENT_B
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1


# acceptance: AC-1
def test_ac1_capacity_full_conflict(tmp_path):
    """容量已满时预约返回 409（状态冲突）。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    m3_service.create_appointment(
        patient_id=PATIENT_A,
        schedule_id="s1",
        data_dir=str(data_dir),
        now=APP_NOW,
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1

    with pytest.raises(Exception) as excinfo:
        m3_service.create_appointment(
            patient_id=PATIENT_B,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    err = excinfo.value
    assert getattr(err, "status", None) == 409, f"期望 409，实际: {err!r}"
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1


# acceptance: AC-1
def test_ac1_duplicate_booking_conflict(tmp_path):
    """同一病人重复预约同一排班返回 409。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    m3_service.create_appointment(
        patient_id=PATIENT_A,
        schedule_id="s1",
        data_dir=str(data_dir),
        now=APP_NOW,
    )

    with pytest.raises(Exception) as excinfo:
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    assert getattr(excinfo.value, "status", None) == 409, (
        f"期望 409，实际: {excinfo.value!r}"
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1


# acceptance: AC-1
def test_ac1_time_overlap_conflict(tmp_path):
    """同一病人预约时间重叠的不同医生排班返回 409。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    first = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )
    assert first["status"] == "booked"

    with pytest.raises(Exception) as excinfo:
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s2",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    assert getattr(excinfo.value, "status", None) == 409, (
        f"期望 409，实际: {excinfo.value!r}"
    )
    assert _schedule_by_id(data_dir, "s2")["bookedCount"] == 0


# acceptance: AC-1
def test_ac1_start_time_reached_conflict(tmp_path):
    """APP_NOW >= startTime 时不能预约，返回 409。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    with pytest.raises(Exception) as excinfo:
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now="2030-03-05T09:00:00+08:00",
        )
    assert getattr(excinfo.value, "status", None) == 409, (
        f"期望 409，实际: {excinfo.value!r}"
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 0


# acceptance: AC-1
def test_ac1_start_time_boundary_before_succeeds(tmp_path):
    """APP_NOW = startTime - 1s 时预约成功。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    created = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now="2030-03-05T08:59:59+08:00",
        )
    )
    assert created["status"] == "booked"
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1


# acceptance: AC-1
def test_ac1_cancel_by_admin_allowed(tmp_path):
    """管理员可取消任意预约并释放号源。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    created = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1

    cancelled = _as_mapping(
        m3_service.cancel_appointment(
            appointment_id=created["id"],
            actor_id=ADMIN_ID,
            actor_role="admin",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )
    assert cancelled["status"] == "cancelled"
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 0


# acceptance: AC-1
def test_ac1_cancel_by_doctor_forbidden(tmp_path):
    """医生取消预约返回 403。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    created = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )

    with pytest.raises(Exception) as excinfo:
        m3_service.cancel_appointment(
            appointment_id=created["id"],
            actor_id=DOCTOR_1,
            actor_role="doctor",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    assert getattr(excinfo.value, "status", None) == 403, (
        f"期望 403，实际: {excinfo.value!r}"
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1


# acceptance: AC-1
def test_ac1_cancel_by_other_patient_forbidden(tmp_path):
    """病人 B 取消病人 A 的预约返回 403。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    created = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )

    with pytest.raises(Exception) as excinfo:
        m3_service.cancel_appointment(
            appointment_id=created["id"],
            actor_id=PATIENT_B,
            actor_role="patient",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    assert getattr(excinfo.value, "status", None) == 403, (
        f"期望 403，实际: {excinfo.value!r}"
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 1


# acceptance: AC-1
def test_ac1_cancel_already_cancelled_conflict(tmp_path):
    """对已取消的预约重复取消返回 409。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    created = _as_mapping(
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="s1",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    )
    m3_service.cancel_appointment(
        appointment_id=created["id"],
        actor_id=PATIENT_A,
        actor_role="patient",
        data_dir=str(data_dir),
        now=APP_NOW,
    )

    with pytest.raises(Exception) as excinfo:
        m3_service.cancel_appointment(
            appointment_id=created["id"],
            actor_id=PATIENT_A,
            actor_role="patient",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    assert getattr(excinfo.value, "status", None) == 409, (
        f"期望 409，实际: {excinfo.value!r}"
    )
    assert _schedule_by_id(data_dir, "s1")["bookedCount"] == 0


# acceptance: AC-1
def test_ac1_cancel_not_found(tmp_path):
    """取消不存在的预约返回 404。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    with pytest.raises(Exception) as excinfo:
        m3_service.cancel_appointment(
            appointment_id="no-such-appointment",
            actor_id=ADMIN_ID,
            actor_role="admin",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    assert getattr(excinfo.value, "status", None) == 404, (
        f"期望 404，实际: {excinfo.value!r}"
    )


# acceptance: AC-1
def test_ac1_create_with_unknown_schedule(tmp_path):
    """预约不存在的排班返回 404。"""
    data_dir = tmp_path
    _seed_schedules(data_dir)

    with pytest.raises(Exception) as excinfo:
        m3_service.create_appointment(
            patient_id=PATIENT_A,
            schedule_id="no-such-schedule",
            data_dir=str(data_dir),
            now=APP_NOW,
        )
    assert getattr(excinfo.value, "status", None) == 404, (
        f"期望 404，实际: {excinfo.value!r}"
    )
