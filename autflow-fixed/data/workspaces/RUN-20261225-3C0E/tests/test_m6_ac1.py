"""M6 本地启动与运行入口 —— AC-1 种子数据验收测试。

AC-1（AC-M6-02）：启动后 data/students.json、data/classrooms.json、
data/timetable.json、data/reservations.json 四个文件存在且为合法 JSON，
种子数据符合约定。

模块边界：本文件只 import 本模块声明的实现文件 src/m6/service.py；
不 import src.app 或任何其它模块实现，不启动 HTTP 服务器。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.m6.service import ensure_data_files

# 冻结契约：四个持久化数据文件
DATA_FILES = (
    "students.json",
    "classrooms.json",
    "timetable.json",
    "reservations.json",
)

# 冻结契约：教室编号集合恰为 A-101 至 A-110
EXPECTED_CLASSROOM_IDS = {f"A-{n}" for n in range(101, 111)}

# 冻结契约：允许的预约状态枚举（本轮不产生 expired）
ALLOWED_STATUSES = {"reserved", "checked_in", "canceled", "released", "expired"}


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    """在临时目录中通过公开入口 ensure_data_files 准备种子数据文件。"""
    target = tmp_path / "data"
    ensure_data_files(str(target))
    return target


def _load_json(path: Path):
    """读取并解析 JSON 文件（非法 JSON 直接让断言失败）。"""
    assert path.is_file(), f"数据文件不存在: {path}"
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


# acceptance: AC-1
def test_ac1_four_data_files_exist_and_are_valid_json(data_dir: Path) -> None:
    """四个持久化数据文件存在且可被 JSON 解析器成功解析。"""
    for name in DATA_FILES:
        path = data_dir / name
        assert path.is_file(), f"数据文件不存在: {path}"
        parsed = _load_json(path)
        assert isinstance(parsed, list), f"{name} 顶层应为 JSON 数组"


# acceptance: AC-1
def test_ac1_students_seed_contains_whitelist(data_dir: Path) -> None:
    """students.json 含 2025001=张三 与 2025002=李四。"""
    students = _load_json(data_dir / "students.json")
    assert isinstance(students, list)
    for record in students:
        assert isinstance(record, dict), "students.json 元素应为对象"

    mapping = {str(item.get("studentId")): item.get("name") for item in students}
    assert mapping.get("2025001") == "张三"
    assert mapping.get("2025002") == "李四"


# acceptance: AC-1
def test_ac1_classrooms_seed_ids_are_exactly_a101_to_a110(data_dir: Path) -> None:
    """classrooms.json 恰含 A-101 至 A-110 共 10 间教室。"""
    classrooms = _load_json(data_dir / "classrooms.json")
    assert isinstance(classrooms, list)
    for record in classrooms:
        assert isinstance(record, dict), "classrooms.json 元素应为对象"

    ids = [item.get("id") for item in classrooms]
    assert len(ids) == 10, f"教室数量应为 10，实际 {len(ids)}"
    assert set(ids) == EXPECTED_CLASSROOM_IDS


# acceptance: AC-1
def test_ac1_classroom_a101_capacity_50_and_multimedia_true(data_dir: Path) -> None:
    """A-101 的 capacity=50 且 multimedia=true。"""
    classrooms = _load_json(data_dir / "classrooms.json")
    by_id = {item.get("id"): item for item in classrooms}

    assert "A-101" in by_id, "classrooms.json 缺少 A-101"
    room = by_id["A-101"]
    assert room.get("capacity") == 50
    assert room.get("multimedia") is True


# acceptance: AC-1
def test_ac1_other_classrooms_capacity_at_most_40(data_dir: Path) -> None:
    """其余教室的 capacity 不得超过 40。"""
    classrooms = _load_json(data_dir / "classrooms.json")
    for room in classrooms:
        if room.get("id") == "A-101":
            continue
        capacity = room.get("capacity")
        assert isinstance(capacity, int) and not isinstance(capacity, bool), (
            f"教室 {room.get('id')} 的 capacity 应为整数，实际 {capacity!r}"
        )
        assert capacity <= 40, f"教室 {room.get('id')} 的 capacity 超过 40: {capacity}"


# acceptance: AC-1
def test_ac1_timetable_seed_contains_a102_2030_05_21_10_to_12(data_dir: Path) -> None:
    """timetable.json 含 classroomId=A-102、date=2030-05-21、start=10:00、end=12:00 的记录。"""
    timetable = _load_json(data_dir / "timetable.json")
    assert isinstance(timetable, list)
    for record in timetable:
        assert isinstance(record, dict), "timetable.json 元素应为对象"

    expected = {
        "classroomId": "A-102",
        "date": "2030-05-21",
        "start": "10:00",
        "end": "12:00",
    }
    matched = [
        entry
        for entry in timetable
        if all(str(entry.get(key)) == value for key, value in expected.items())
    ]
    assert matched, f"timetable.json 缺少记录 {expected}，实际内容: {timetable}"


# acceptance: AC-1
def test_ac1_reservations_seed_is_valid_json_array_with_allowed_statuses(
    data_dir: Path,
) -> None:
    """reservations.json 为合法 JSON 数组，且其中 status 取值均属于冻结枚举。"""
    reservations = _load_json(data_dir / "reservations.json")
    assert isinstance(reservations, list)
    for record in reservations:
        assert isinstance(record, dict), "reservations.json 元素应为对象"
        status = record.get("status")
        assert status in ALLOWED_STATUSES, f"非法预约状态: {status!r}"
