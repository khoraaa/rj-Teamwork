# acceptance: AC-1
"""AC-1：M4 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只覆盖 AC-1 这一条验收条件：通过设计文档声明的公开入口
（src.m4.service 的 get_my_reservations / get_reservation / cancel_reservation，
src.api.m4 的 handle_request，src.m4.models 的错误类型）
在隔离的临时数据目录上完成「我的预约 → 详情 → 取消 → 重复取消/越权/未登录」的核心链路，
不启动任何 HTTP 服务，也不 import 其它模块的实现文件。
时间基准统一使用全局约束 T=2030-05-20 09:50:00。
"""

import json
import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# 统一时间基准（全局约束）：T=2030-05-20 09:50:00，D+1 为 2030-05-21。
BASE_TIME = "2030-05-20 09:50:00"
BASE_DATE = "2030-05-20"
NEXT_DATE = "2030-05-21"

STUDENT_A = "2025001"
STUDENT_B = "2025002"

# 设计文档 Reservation 实体的完整字段集合
RESERVATION_FIELDS = ("id", "studentId", "classroomId", "date", "start", "end", "status")


@pytest.fixture()
def data_dir(tmp_path):
    """隔离数据目录：按契约格式写入临时数据文件，不触碰工作区 data/。"""
    d = tmp_path / "data"
    d.mkdir()
    (d / "students.json").write_text(
        json.dumps(
            [
                {"studentId": STUDENT_A, "name": "张三"},
                {"studentId": STUDENT_B, "name": "李四"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    classrooms = [
        {"id": "A-101", "capacity": 50, "multimedia": True},
        {"id": "A-102", "capacity": 40, "multimedia": True},
        {"id": "A-103", "capacity": 40, "multimedia": False},
        {"id": "A-104", "capacity": 40, "multimedia": False},
        {"id": "A-105", "capacity": 40, "multimedia": True},
        {"id": "A-106", "capacity": 40, "multimedia": False},
        {"id": "A-107", "capacity": 40, "multimedia": False},
        {"id": "A-108", "capacity": 40, "multimedia": False},
        {"id": "A-109", "capacity": 40, "multimedia": False},
        {"id": "A-110", "capacity": 40, "multimedia": False},
    ]
    (d / "classrooms.json").write_text(
        json.dumps(classrooms, ensure_ascii=False), encoding="utf-8"
    )
    (d / "timetable.json").write_text(
        json.dumps(
            [
                {
                    "classroomId": "A-102",
                    "date": NEXT_DATE,
                    "start": "10:00",
                    "end": "12:00",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (d / "reservations.json").write_text("[]", encoding="utf-8")
    return str(d)


def _write_reservations(data_dir, records):
    """按契约格式把预约记录写入隔离数据目录（测试数据准备）。"""
    path = os.path.join(data_dir, "reservations.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(records, fh, ensure_ascii=False)


def _record(reservation_id, student_id, start="10:00", end="11:00", status="reserved"):
    return {
        "id": reservation_id,
        "studentId": student_id,
        "classroomId": "A-105",
        "date": BASE_DATE,
        "start": start,
        "end": end,
        "status": status,
    }


def _as_dict(obj):
    """把公开接口返回的模型对象归一化为 dict。"""
    if isinstance(obj, dict):
        return obj
    for attr in ("to_dict", "model_dump", "dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            return fn()
    raise AssertionError("无法把返回对象转换为映射: %r" % (type(obj),))


def _status_and_body(result):
    """handle_request 按设计返回 (status, body, headers) 三元组。"""
    assert isinstance(result, tuple) and len(result) == 3, (
        "handle_request 应返回 (status, body, headers) 三元组，实际: %r" % (result,)
    )
    status, body, headers = result
    return status, body, headers


def test_ac1_case(data_dir):
    """AC-1：M4 模块公开接口在不启动应用服务时可完成核心行为。"""
    from src.api.m4 import handle_request
    from src.m4.models import NotFoundError
    from src.m4.service import (
        cancel_reservation,
        get_my_reservations,
        get_reservation,
    )

    # 1) 准备两条分属不同学生的预约记录（隔离数据目录）
    _write_reservations(
        data_dir,
        [
            _record("R-A", STUDENT_A, start="10:00", end="11:00"),
            _record("R-B", STUDENT_B, start="11:00", end="12:00"),
        ],
    )

    # 2) service 层：我的预约只包含本人记录，且字段完整
    mine = get_my_reservations(STUDENT_A, data_dir=data_dir, now=BASE_TIME)
    assert isinstance(mine, list)
    mine_dicts = [_as_dict(item) for item in mine]
    assert [d["id"] for d in mine_dicts] == ["R-A"]
    assert all(d["studentId"] == STUDENT_A for d in mine_dicts)
    for field in RESERVATION_FIELDS:
        assert field in mine_dicts[0]

    # 3) service 层：本人可读取完整详情
    detail = _as_dict(get_reservation(STUDENT_A, "R-A", data_dir=data_dir, now=BASE_TIME))
    assert detail["id"] == "R-A"
    assert detail["studentId"] == STUDENT_A
    assert detail["status"] == "reserved"
    for field in RESERVATION_FIELDS:
        assert field in detail

    # 4) handler 层：GET /api/reservations/mine 返回 200 且只含本人记录
    status, body, _headers = _status_and_body(
        handle_request(
            "GET",
            "/api/reservations/mine",
            student_id=STUDENT_A,
            data_dir=data_dir,
            now=BASE_TIME,
        )
    )
    assert status == 200
    assert isinstance(body, list)
    assert [item["id"] for item in body] == ["R-A"]
    assert all(item["studentId"] == STUDENT_A for item in body)

    # 5) handler 层：取消本人未开始的预约返回 200 且 status=canceled
    status, body, _headers = _status_and_body(
        handle_request(
            "POST",
            "/api/reservations/R-A/cancel",
            student_id=STUDENT_A,
            data_dir=data_dir,
            now=BASE_TIME,
        )
    )
    assert status == 200
    assert body["status"] == "canceled"

    # 6) 取消后立即查询详情，状态已持久化为 canceled
    detail = _as_dict(get_reservation(STUDENT_A, "R-A", data_dir=data_dir, now=BASE_TIME))
    assert detail["status"] == "canceled"

    # 7) 重复取消返回 409 且错误体含非空 error
    status, body, _headers = _status_and_body(
        handle_request(
            "POST",
            "/api/reservations/R-A/cancel",
            student_id=STUDENT_A,
            data_dir=data_dir,
            now=BASE_TIME,
        )
    )
    assert status == 409
    assert body.get("error")

    # 8) 非本人取消返回 403
    status, _body, _headers = _status_and_body(
        handle_request(
            "POST",
            "/api/reservations/R-B/cancel",
            student_id=STUDENT_A,
            data_dir=data_dir,
            now=BASE_TIME,
        )
    )
    assert status == 403

    # 9) 未登录调用返回 401
    status, _body, _headers = _status_and_body(
        handle_request(
            "GET",
            "/api/reservations/mine",
            student_id=None,
            data_dir=data_dir,
            now=BASE_TIME,
        )
    )
    assert status == 401

    # 10) service 层：取消不存在的预约抛出 NotFoundError
    with pytest.raises(NotFoundError):
        cancel_reservation(STUDENT_A, "NO_SUCH_ID", data_dir=data_dir, now=BASE_TIME)
