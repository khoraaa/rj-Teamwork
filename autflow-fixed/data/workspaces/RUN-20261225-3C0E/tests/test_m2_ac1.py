"""M2 空教室查询 —— AC-1 模块级验收测试。

# acceptance: AC-1
判定：M2 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

约束：
- 只 import 本模块声明的实现文件（src.m2.models / src.m2.service / src.api.m2）。
- 不 import src.app，不启动 HTTP 服务，全部通过公开函数 / handler 直接调用。
- 数据目录全部使用临时目录，不读写工作区 data/*.json。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.api.m2 import handle_request as m2_handle_request
from src.m2.models import Classroom, ClassroomsQueryError
from src.m2.service import list_classrooms, query_classrooms

# 统一时间基准 T=2030-05-20 09:50:00，D+1 为 2030-05-21
BASE_NOW = "2030-05-20T09:50:00"
QUERY_DATE = "2030-05-21"

# 固定种子数据：教室编号恰为 A-101..A-110（10 间）
SEED_CLASSROOMS = [
    {"id": "A-101", "capacity": 50, "multimedia": True},
    {"id": "A-102", "capacity": 40, "multimedia": False},
    {"id": "A-103", "capacity": 40, "multimedia": False},
    {"id": "A-104", "capacity": 30, "multimedia": False},
    {"id": "A-105", "capacity": 35, "multimedia": False},
    {"id": "A-106", "capacity": 25, "multimedia": False},
    {"id": "A-107", "capacity": 20, "multimedia": False},
    {"id": "A-108", "capacity": 40, "multimedia": False},
    {"id": "A-109", "capacity": 30, "multimedia": False},
    {"id": "A-110", "capacity": 40, "multimedia": False},
]

# 固定种子课表：A-102 在 2030-05-21 10:00–12:00 被排课占用
SEED_TIMETABLE = [
    {
        "classroomId": "A-102",
        "date": QUERY_DATE,
        "start": "10:00",
        "end": "12:00",
    }
]


@pytest.fixture()
def data_dir(tmp_path: Path) -> str:
    """在临时目录写出隔离的种子数据文件，返回目录路径字符串。"""
    root = tmp_path / "data"
    root.mkdir(parents=True, exist_ok=True)
    (root / "classrooms.json").write_text(
        json.dumps(SEED_CLASSROOMS, ensure_ascii=False), encoding="utf-8"
    )
    (root / "timetable.json").write_text(
        json.dumps(SEED_TIMETABLE, ensure_ascii=False), encoding="utf-8"
    )
    (root / "reservations.json").write_text("[]", encoding="utf-8")
    return str(root)


@pytest.fixture()
def session() -> dict:
    """已登录会话（M2 只读取 session 中的 studentId，不构造其他模块的会话存储）。"""
    return {"studentId": "2025001", "name": "张三"}


def _ids(items: list[dict]) -> set[str]:
    return {item["id"] for item in items}


# acceptance: AC-1
def test_ac1_case(data_dir: str, session: dict) -> None:
    """M2 公开接口（service + handler）在独立测试中完成核心查询行为。"""
    # 1) service 层公开入口 list_classrooms 直接调用
    rooms = list_classrooms(
        "A", QUERY_DATE, "10:00", "12:00", data_dir=data_dir, now=BASE_NOW
    )
    ids = _ids(rooms)
    assert "A-105" in ids
    assert "A-102" not in ids
    assert all(room_id.startswith("A-") for room_id in ids)

    # 2) service 层公开入口 query_classrooms 直接调用
    queried = query_classrooms(
        {
            "building": "A",
            "date": QUERY_DATE,
            "start": "10:00",
            "end": "12:00",
        },
        data_dir=data_dir,
        now=BASE_NOW,
    )
    assert _ids(queried) == ids

    # 3) 接口层公开入口 handle_request 直接调用（不启动应用服务）
    status, body = m2_handle_request(
        "GET",
        "/api/classrooms",
        query={
            "building": "A",
            "date": QUERY_DATE,
            "start": "10:00",
            "end": "12:00",
        },
        session=session,
        data_dir=data_dir,
        now=BASE_NOW,
    )
    assert status == 200
    assert isinstance(body, list)
    assert _ids(body) == ids
    assert all(set(item) == {"id", "capacity", "multimedia"} for item in body)

    # 4) 公开模型 Classroom 的字段集合与序列化
    model = Classroom(id="A-101", capacity=50, multimedia=True)
    assert model.to_dict() == {"id": "A-101", "capacity": 50, "multimedia": True}

    # 5) 公开异常类型 ClassroomsQueryError 可被抛出并被识别
    with pytest.raises(ClassroomsQueryError) as excinfo:
        list_classrooms(
            "A", QUERY_DATE, "10:00", None, data_dir=data_dir, now=BASE_NOW
        )
    assert str(excinfo.value).strip() != ""
