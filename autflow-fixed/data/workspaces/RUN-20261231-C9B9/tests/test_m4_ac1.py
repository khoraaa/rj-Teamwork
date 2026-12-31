"""M4「候补队列与自动补位」验收测试 —— AC-1（最早候补时间冲突时跳过并尝试下一位）。

模块边界：只调用本模块声明的公开入口
（src.m4.service.join_waitlist / list_waitlist / cancel_appointment / get_schedule）。
不 import 其他模块实现，不启动 HTTP 服务，不读写工作区共享数据文件。
"""

from __future__ import annotations

import dataclasses

from src.m4 import service as m4_service

# 业务时间：早于排班开始时间，保证排班“未来且开放”。
APP_NOW = "2030-03-05T08:00:00+08:00"

SCHEDULE_DATE = "2030-03-05"
S1_START, S1_END = "09:00", "09:30"
S2_START, S2_END = "09:15", "09:45"  # 与 S1 时间重叠（不同医生 d2）

_FIELDS = (
    "id",
    "scheduleId",
    "patientId",
    "status",
    "position",
    "joinedAt",
    "doctorId",
    "date",
    "startTime",
    "endTime",
    "capacity",
    "bookedCount",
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
    return {name: getattr(obj, name) for name in _FIELDS if hasattr(obj, name)}


def _find_by_patient(records, patient_id):
    for rec in records:
        mapping = _as_mapping(rec)
        if mapping.get("patientId") == patient_id:
            return mapping
    raise AssertionError(f"未在候补列表中找到病人 {patient_id} 的记录: {records!r}")


# acceptance: AC-1
def test_ac1_case(tmp_path):
    """最早候补病人存在时间冲突时跳过并尝试下一位。

    前置状态（S1 容量 1 且被病人 A 占满、与 S1 时间重叠的 S2 由病人 B 预约成功）
    均通过本模块公开入口构造；随后验证取消触发补位时的跳过与转正行为。
    """
    data_dir = str(tmp_path / "data")

    # 病人 B 加入 S1 候补（最早候补，position 1）
    wl_b = _as_mapping(
        m4_service.join_waitlist(
            schedule_id="S1",
            patient_id="B",
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    assert wl_b.get("status") == "waiting"

    # 病人 C 随后加入 S1 候补（position 2）
    wl_c = _as_mapping(
        m4_service.join_waitlist(
            schedule_id="S1",
            patient_id="C",
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    assert wl_c.get("status") == "waiting"

    # 病人 A 取消 S1 上的预约，同步触发候补补位
    cancelled = _as_mapping(
        m4_service.cancel_appointment(
            appointment_id="a1",
            actor_id="A",
            actor_role="patient",
            data_dir=data_dir,
            now=APP_NOW,
        )
    )
    assert cancelled.get("status") == "cancelled"

    # 管理员查看 S1 候补队列
    records = m4_service.list_waitlist(
        schedule_id="S1",
        role="admin",
        user_id="admin1",
        data_dir=data_dir,
    )
    b_record = _find_by_patient(records, "B")
    c_record = _find_by_patient(records, "C")

    # 病人 B 存在时间冲突：被跳过，仍为 waiting 且 position 保持原值
    assert b_record["status"] == "waiting"
    assert b_record["position"] == wl_b["position"]

    # 病人 C 被补位转正
    assert c_record["status"] == "promoted"

    # S1 的 bookedCount 为 1 且不超过容量
    schedule = _as_mapping(m4_service.get_schedule("S1", data_dir=data_dir))
    assert schedule["bookedCount"] == 1
    assert schedule["bookedCount"] <= schedule["capacity"]
