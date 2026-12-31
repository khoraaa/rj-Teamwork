"""M6「统计与审计」模块级验收测试（不启动应用服务）。

AC-1: M6 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

模块边界：只 import 本模块声明的实现文件（src.m6.models、src.m6.service），
不 import 其他模块实现，不启动 HTTP 服务，不读写工作区共享数据文件。
数据目录统一使用 tmp_path 隔离。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime

from src.m6 import service as m6_service

# 固定业务时间（APP_NOW 口径，+08:00）
APP_NOW = "2030-03-05T08:00:00+08:00"
SCHEDULE_DATE = "2030-03-05"

ADMIN = {"userId": "admin1", "role": "admin"}
DOCTOR = {"userId": "d1", "role": "doctor"}
PATIENT = {"userId": "p1", "role": "patient"}

_STATS_FIELDS = (
    "bookedCount",
    "cancelledCount",
    "completedCount",
    "waitingCount",
    "scheduleCount",
)

_AUDIT_FIELDS = (
    "id",
    "action",
    "actorId",
    "actorRole",
    "targetType",
    "targetId",
    "createdAt",
    "detail",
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
    for name in _STATS_FIELDS + _AUDIT_FIELDS:
        if hasattr(obj, name):
            mapping[name] = getattr(obj, name)
    return mapping


def _items_of(payload):
    """从列表响应中取出记录数组（兼容 dict 外壳 items / 直接数组）。"""
    if isinstance(payload, (list, tuple)):
        return list(payload)
    mapping = _as_mapping(payload)
    for key in ("items", "records", "logs", "auditLogs"):
        value = mapping.get(key)
        if isinstance(value, list):
            return value
    raise AssertionError(f"响应中缺少记录数组: {mapping!r}")


def _seed_appointments(data_dir):
    """按契约实体字段，在隔离数据目录中预置预约记录。"""
    appointments = [
        {
            "id": "a1",
            "patientId": "p1",
            "scheduleId": "s1",
            "doctorId": "d1",
            "departmentId": "dept1",
            "date": SCHEDULE_DATE,
            "startTime": "09:00",
            "endTime": "09:30",
            "status": "booked",
            "note": "",
            "createdAt": APP_NOW,
            "updatedAt": APP_NOW,
            "completedAt": "",
            "cancelledAt": "",
        },
        {
            "id": "a2",
            "patientId": "p2",
            "scheduleId": "s2",
            "doctorId": "d2",
            "departmentId": "dept1",
            "date": SCHEDULE_DATE,
            "startTime": "10:00",
            "endTime": "10:30",
            "status": "cancelled",
            "note": "",
            "createdAt": APP_NOW,
            "updatedAt": APP_NOW,
            "completedAt": "",
            "cancelledAt": APP_NOW,
        },
        {
            "id": "a3",
            "patientId": "p3",
            "scheduleId": "s3",
            "doctorId": "d1",
            "departmentId": "dept1",
            "date": SCHEDULE_DATE,
            "startTime": "11:00",
            "endTime": "11:30",
            "status": "completed",
            "note": "已就诊",
            "createdAt": APP_NOW,
            "updatedAt": APP_NOW,
            "completedAt": APP_NOW,
            "cancelledAt": "",
        },
    ]
    path = data_dir / "appointments.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(appointments, ensure_ascii=False), encoding="utf-8")
    return appointments


def _seed_schedules(data_dir):
    """按契约实体字段，在隔离数据目录中预置排班记录。"""
    schedules = [
        {
            "id": "s1",
            "doctorId": "d1",
            "departmentId": "dept1",
            "date": SCHEDULE_DATE,
            "startTime": "09:00",
            "endTime": "09:30",
            "capacity": 2,
            "bookedCount": 1,
        },
        {
            "id": "s2",
            "doctorId": "d2",
            "departmentId": "dept1",
            "date": SCHEDULE_DATE,
            "startTime": "10:00",
            "endTime": "10:30",
            "capacity": 1,
            "bookedCount": 0,
        },
    ]
    path = data_dir / "schedules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(schedules, ensure_ascii=False), encoding="utf-8")
    return schedules


def _seed_waitlist(data_dir):
    """预置候补记录（至少一条 waiting，用于统计 waitingCount）。"""
    waitlist = [
        {
            "id": "w1",
            "scheduleId": "s2",
            "patientId": "p9",
            "status": "waiting",
            "position": 1,
            "joinedAt": APP_NOW,
        }
    ]
    path = data_dir / "waitlist.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(waitlist, ensure_ascii=False), encoding="utf-8")
    return waitlist


# acceptance: AC-1
def test_ac1_case(tmp_path):
    """M6 公开接口在独立测试中完成核心行为：统计汇总 + 审计日志。"""
    data_dir = tmp_path / "m6_data"
    _seed_appointments(data_dir)
    _seed_schedules(data_dir)
    _seed_waitlist(data_dir)
    data_dir_str = str(data_dir)

    # 1) service 公开入口：管理员获取统计汇总
    stats = _as_mapping(
        m6_service.get_stats(actor=ADMIN, data_dir=data_dir_str, now=APP_NOW)
    )
    for name in _STATS_FIELDS:
        assert name in stats, f"统计汇总缺少字段 {name}: {stats!r}"
        assert isinstance(stats[name], int), f"统计字段 {name} 应为数值: {stats!r}"
    assert stats["bookedCount"] == 1
    assert stats["cancelledCount"] == 1
    assert stats["completedCount"] == 1
    assert stats["waitingCount"] == 1
    assert stats["scheduleCount"] == 2

    # 2) service 公开入口：管理员查看审计日志（记录列表）
    logs = _items_of(
        m6_service.list_audit_logs(actor=ADMIN, data_dir=data_dir_str, now=APP_NOW)
    )
    assert isinstance(logs, list)

    # 3) service 公开入口：记录一条审计日志后仍可查询到
    recorded = _as_mapping(
        m6_service.record_audit_log(
            action="appointment.complete",
            actor=DOCTOR,
            target_type="appointment",
            target_id="a3",
            detail={"note": "已就诊"},
            data_dir=data_dir_str,
            now=APP_NOW,
        )
    )
    assert recorded["action"] == "appointment.complete"
    assert recorded["targetId"] == "a3"
    if recorded.get("createdAt"):
        # 时间字段为 ISO 字符串，需解析后再比较
        assert datetime.fromisoformat(recorded["createdAt"]) is not None

    logs_after = _items_of(
        m6_service.list_audit_logs(actor=ADMIN, data_dir=data_dir_str, now=APP_NOW)
    )
    actions = [_as_mapping(item).get("action") for item in logs_after]
    assert "appointment.complete" in actions, f"审计日志中未找到新记录: {actions!r}"

    # 4) handler 公开入口：管理员 GET /api/stats 返回 200 且字段齐全
    status, body = m6_service.handle_stats_request(
        actor=ADMIN, data_dir=data_dir_str, now=APP_NOW
    )
    assert status == 200
    stats_body = _as_mapping(body)
    for name in _STATS_FIELDS:
        assert name in stats_body, f"HTTP 统计响应缺少字段 {name}: {stats_body!r}"
        assert isinstance(stats_body[name], int)
    assert stats_body["scheduleCount"] == 2

    # 5) handler 公开入口：管理员 GET /api/audit-logs 返回 200
    logs_status, logs_body = m6_service.handle_audit_logs_request(
        actor=ADMIN, data_dir=data_dir_str, now=APP_NOW
    )
    assert logs_status == 200
    logs_items = _items_of(logs_body)
    assert any(
        _as_mapping(item).get("action") == "appointment.complete" for item in logs_items
    ), f"HTTP 审计响应中未找到 appointment.complete: {logs_body!r}"
