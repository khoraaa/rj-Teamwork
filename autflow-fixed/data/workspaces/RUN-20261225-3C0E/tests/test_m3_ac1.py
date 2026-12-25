"""M3 预约与冲突检测 —— 模块级验收测试（不启动应用服务）。

仅调用冻结接口清单中声明的 M3 公开入口：
  - src.api.m3.handle_request
  - src.m3.service.create_reservation / validate_reservation_payload /
    find_conflict / load_reservations / load_classrooms / load_timetable
  - src.m3.models.ReservationValidationError / ReservationConflictError
"""

from datetime import datetime

import pytest

from src.api.m3 import handle_request
from src.m3.models import ReservationConflictError, ReservationValidationError
from src.m3.service import (
    create_reservation,
    find_conflict,
    load_classrooms,
    load_reservations,
    load_timetable,
    validate_reservation_payload,
)

# 统一时间基准（全局约束）
NOW = datetime(2030, 5, 20, 9, 50, 0)
D1 = "2030-05-21"

CLASSROOM_IDS = [
    "A-101", "A-102", "A-103", "A-104", "A-105",
    "A-106", "A-107", "A-108", "A-109", "A-110",
]

REQUIRED_FIELDS = [
    "id", "studentId", "classroomId", "date", "start", "end",
    "purpose", "headcount", "contact", "code", "status",
]


def _classrooms_data():
    return [{"id": cid, "capacity": 50 if cid == "A-101" else 40,
             "multimedia": cid == "A-101"} for cid in CLASSROOM_IDS]


def _students_data():
    return [
        {"studentId": "2025001", "name": "张三"},
        {"studentId": "2025002", "name": "李四"},
    ]


def _timetable_data():
    # 固定数据要求：课表必须包含 A-102 / 2030-05-21 / 10:00-12:00
    return [{
        "classroomId": "A-102",
        "date": D1,
        "start": "10:00",
        "end": "12:00",
    }]


@pytest.fixture()
def data_dir(tmp_path):
    """在临时目录构造隔离的 M3 数据文件（不触碰工作区 data/*.json）。"""
    import json

    (tmp_path / "classrooms.json").write_text(
        json.dumps(_classrooms_data(), ensure_ascii=False), encoding="utf-8")
    (tmp_path / "students.json").write_text(
        json.dumps(_students_data(), ensure_ascii=False), encoding="utf-8")
    (tmp_path / "timetable.json").write_text(
        json.dumps(_timetable_data(), ensure_ascii=False), encoding="utf-8")
    (tmp_path / "reservations.json").write_text("[]", encoding="utf-8")
    return str(tmp_path)


def _valid_body(**overrides):
    body = {
        "classroomId": "A-105",
        "date": D1,
        "start": "10:00",
        "end": "12:00",
        "purpose": "小组讨论",
        "headcount": 5,
        "contact": "13800000000",
    }
    body.update(overrides)
    return body


def _session(student_id="2025001"):
    return {"studentId": student_id}


def _as_mapping(obj):
    """兼容 dict / 带 to_dict / model_dump / dataclass 的返回模型。"""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "dict"):
        return obj.dict()
    import dataclasses

    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    raise AssertionError(f"无法将返回值转为映射：{obj!r}")


# acceptance: AC-1
def test_ac1_case(data_dir):
    """AC-1：M3 公开接口在独立测试中可完成核心行为（不启动应用服务）。

    覆盖：数据加载、payload 校验、冲突检测、创建预约、handler 分发。
    """
    # 1) 公开加载接口可读取隔离数据
    classrooms = load_classrooms(data_dir=data_dir)
    assert {c["id"] for c in classrooms} == set(CLASSROOM_IDS)
    timetable = load_timetable(data_dir=data_dir)
    assert any(
        t.get("classroomId") == "A-102" and t.get("date") == D1
        for t in timetable
    )
    assert load_reservations(data_dir=data_dir) == []

    # 2) 公开校验接口接受合法 payload
    validated = validate_reservation_payload(_valid_body(), now=NOW)
    assert validated["classroomId"] == "A-105"
    assert validated["headcount"] == 5

    # 3) 公开校验接口拒绝非法 payload（异常类型来自契约）
    with pytest.raises(ReservationValidationError):
        validate_reservation_payload(_valid_body(headcount=0), now=NOW)

    # 4) 冲突检测：课表冲突可被识别
    conflict = find_conflict("A-102", D1, "10:00", "11:00", data_dir=data_dir)
    assert conflict is not None
    assert find_conflict("A-105", D1, "10:00", "11:00", data_dir=data_dir) is None

    # 5) 公开 service 入口可创建预约
    record = _as_mapping(
        create_reservation("2025001", _valid_body(), data_dir=data_dir, now=NOW)
    )
    for field in REQUIRED_FIELDS:
        assert field in record, f"缺少字段 {field}"
    assert record["studentId"] == "2025001"
    assert record["status"] == "reserved"
    assert isinstance(record["code"], str) and len(record["code"]) == 6
    assert record["code"].isdigit()

    # 6) 创建后记录可被公开加载接口读回
    persisted = load_reservations(data_dir=data_dir)
    assert any(r.get("id") == record["id"] for r in persisted)

    # 7) 公开 handler 入口可完成同一核心行为（返回 (status, body) 元组）
    status, body = handle_request(
        "POST",
        "/api/reservations",
        _valid_body(classroomId="A-106", start="10:00", end="11:00"),
        data_dir=data_dir,
        now=NOW,
        session=_session("2025001"),
    )
    assert status == 201
    body_map = _as_mapping(body)
    assert body_map["status"] == "reserved"
    assert body_map["studentId"] == "2025001"
    for field in REQUIRED_FIELDS:
        assert field in body_map, f"缺少字段 {field}"

    # 8) handler 对冲突返回 409（半开区间重叠）
    status2, _ = handle_request(
        "POST",
        "/api/reservations",
        _valid_body(classroomId="A-106", start="10:00", end="11:00"),
        data_dir=data_dir,
        now=NOW,
        session=_session("2025002"),
    )
    assert status2 == 409

    # 9) 公开 service 在冲突时抛出契约异常类型
    with pytest.raises(ReservationConflictError):
        create_reservation(
            "2025002",
            _valid_body(classroomId="A-106", start="10:00", end="11:00"),
            data_dir=data_dir,
            now=NOW,
        )
