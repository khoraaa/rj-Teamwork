"""M6 本地启动与运行入口 —— 数据文件准备、校验与健康检查。

本模块只依赖 Python 标准库，导出设计文档声明的 public_api：
- ensure_data_files(data_dir, seed_dir=None) -> dict
- validate_data_files(data_dir) -> dict
- health_payload() -> dict

职责：
1. 保证 data/students.json、data/classrooms.json、data/timetable.json、
   data/reservations.json 四个持久化文件存在且为合法 JSON；
2. 首次启动时写入符合冻结契约的种子数据（白名单学生、A-101~A-110 教室、
   含 A-102/2030-05-21/10:00-12:00 的课表、空预约数组）；
3. 已存在的数据文件一律保留（服务重启后预约数据仍可查询）；
4. 提供 GET /api/health 的响应体。
"""

from __future__ import annotations

import json
import os
import tempfile
from typing import Any, Dict, List, Optional

from src.m6.models import (
    CLASSROOM_IDS,
    CLASSROOMS_FILE,
    DATA_FILE_NAMES,
    HEALTH_STATUS_OK,
    RESERVATIONS_FILE,
    STUDENTS_FILE,
    TIMETABLE_FILE,
    Classroom,
    HealthResponse,
    Reservation,
    Student,
    TimetableEntry,
    ValidationError,
    parse_records,
)

__all__ = [
    "ensure_data_files",
    "validate_data_files",
    "health_payload",
    "seed_students",
    "seed_classrooms",
    "seed_timetable",
    "seed_reservations",
    "load_records",
    "save_records",
    "data_file_path",
]

# ---------------------------------------------------------------------------
# 种子数据（冻结契约）
# ---------------------------------------------------------------------------

#: 白名单学生：2025001=张三、2025002=李四
SEED_STUDENTS: List[Dict[str, Any]] = [
    {"studentId": "2025001", "name": "张三"},
    {"studentId": "2025002", "name": "李四"},
]

#: 教室：A-101 capacity=50 multimedia=true，其余 capacity<=40
SEED_CLASSROOMS: List[Dict[str, Any]] = [
    {"id": "A-101", "building": "A", "capacity": 50, "multimedia": True},
    {"id": "A-102", "building": "A", "capacity": 40, "multimedia": True},
    {"id": "A-103", "building": "A", "capacity": 40, "multimedia": False},
    {"id": "A-104", "building": "A", "capacity": 36, "multimedia": True},
    {"id": "A-105", "building": "A", "capacity": 36, "multimedia": False},
    {"id": "A-106", "building": "A", "capacity": 32, "multimedia": True},
    {"id": "A-107", "building": "A", "capacity": 32, "multimedia": False},
    {"id": "A-108", "building": "A", "capacity": 30, "multimedia": True},
    {"id": "A-109", "building": "A", "capacity": 30, "multimedia": False},
    {"id": "A-110", "building": "A", "capacity": 24, "multimedia": False},
]

#: 课表：必须含 classroomId=A-102、date=2030-05-21、start=10:00、end=12:00
SEED_TIMETABLE: List[Dict[str, Any]] = [
    {
        "classroomId": "A-102",
        "date": "2030-05-21",
        "start": "10:00",
        "end": "12:00",
    },
    {
        "classroomId": "A-103",
        "date": "2030-05-21",
        "start": "14:00",
        "end": "16:00",
    },
    {
        "classroomId": "A-105",
        "date": "2030-05-21",
        "start": "08:00",
        "end": "10:00",
    },
]

#: 预约初始为空数组
SEED_RESERVATIONS: List[Dict[str, Any]] = []


def seed_students() -> List[Dict[str, Any]]:
    """返回白名单学生种子数据的深拷贝。"""
    return [dict(item) for item in SEED_STUDENTS]


def seed_classrooms() -> List[Dict[str, Any]]:
    """返回教室种子数据的深拷贝。"""
    return [dict(item) for item in SEED_CLASSROOMS]


def seed_timetable() -> List[Dict[str, Any]]:
    """返回课表种子数据的深拷贝。"""
    return [dict(item) for item in SEED_TIMETABLE]


def seed_reservations() -> List[Dict[str, Any]]:
    """返回预约种子数据的深拷贝（初始为空数组）。"""
    return [dict(item) for item in SEED_RESERVATIONS]


_SEED_BY_FILE = {
    STUDENTS_FILE: seed_students,
    CLASSROOMS_FILE: seed_classrooms,
    TIMETABLE_FILE: seed_timetable,
    RESERVATIONS_FILE: seed_reservations,
}


# ---------------------------------------------------------------------------
# 文件读写工具
# ---------------------------------------------------------------------------


def data_file_path(data_dir: str, name: str) -> str:
    """返回 data_dir 下某个数据文件的绝对路径。"""
    return os.path.join(os.path.abspath(data_dir), name)


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _write_json_atomic(path: str, payload: Any) -> None:
    """原子写入 JSON 文件（先写临时文件再替换），避免半截文件。"""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def load_records(data_dir: str, name: str) -> List[Dict[str, Any]]:
    """读取数据文件并返回对象数组；文件缺失或非法时返回空数组。"""
    path = data_file_path(data_dir, name)
    if not os.path.isfile(path):
        return []
    try:
        payload = _read_json(path)
    except (OSError, ValueError):
        return []
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def save_records(data_dir: str, name: str, records: List[Dict[str, Any]]) -> None:
    """把对象数组原子写回数据文件。"""
    _write_json_atomic(data_file_path(data_dir, name), list(records))


# ---------------------------------------------------------------------------
# 公开入口
# ---------------------------------------------------------------------------


def ensure_data_files(data_dir: str, seed_dir: Optional[str] = None) -> Dict[str, Any]:
    """保证四个持久化数据文件存在且为合法 JSON。

    已存在且可解析的文件保持原样（重启后预约数据仍可查询）；缺失或损坏的
    文件用种子数据补齐。``seed_dir`` 提供时优先从该目录复制同名文件内容。

    返回::

        {
          "dataDir": <绝对路径>,
          "files": {<文件名>: <绝对路径>, ...},
          "created": [<本次新建的文件名>, ...],
          "existing": [<本次保留的文件名>, ...],
          "repaired": [<本次修复的文件名>, ...],
        }
    """
    target_dir = os.path.abspath(data_dir)
    os.makedirs(target_dir, exist_ok=True)

    files: Dict[str, str] = {}
    created: List[str] = []
    existing: List[str] = []
    repaired: List[str] = []

    for name in DATA_FILE_NAMES:
        path = data_file_path(target_dir, name)
        files[name] = path

        if os.path.isfile(path):
            try:
                payload = _read_json(path)
            except (OSError, ValueError):
                payload = None
            if isinstance(payload, list):
                existing.append(name)
                continue
            _write_json_atomic(path, _seed_payload(name, seed_dir))
            repaired.append(name)
            continue

        _write_json_atomic(path, _seed_payload(name, seed_dir))
        created.append(name)

    return {
        "dataDir": target_dir,
        "files": files,
        "created": created,
        "existing": existing,
        "repaired": repaired,
    }


def _seed_payload(name: str, seed_dir: Optional[str]) -> List[Dict[str, Any]]:
    """取得某个数据文件的种子内容：优先 seed_dir，其次内置种子。"""
    if seed_dir:
        candidate = os.path.join(os.path.abspath(seed_dir), name)
        if os.path.isfile(candidate):
            try:
                payload = _read_json(candidate)
            except (OSError, ValueError):
                payload = None
            if isinstance(payload, list):
                return payload
    factory = _SEED_BY_FILE.get(name)
    return factory() if factory else []


def validate_data_files(data_dir: str) -> Dict[str, Any]:
    """校验四个持久化数据文件存在、为合法 JSON 且符合冻结契约。

    返回::

        {
          "ok": bool,
          "dataDir": <绝对路径>,
          "files": {<文件名>: {"exists": bool, "valid": bool, "count": int,
                              "errors": [...]}, ...},
          "errors": [...],
        }
    """
    target_dir = os.path.abspath(data_dir)
    report: Dict[str, Any] = {
        "ok": True,
        "dataDir": target_dir,
        "files": {},
        "errors": [],
    }

    for name in DATA_FILE_NAMES:
        path = data_file_path(target_dir, name)
        entry: Dict[str, Any] = {
            "exists": os.path.isfile(path),
            "valid": False,
            "count": 0,
            "errors": [],
        }
        report["files"][name] = entry

        if not entry["exists"]:
            entry["errors"].append(f"数据文件不存在: {path}")
            report["errors"].append(f"数据文件不存在: {path}")
            continue

        try:
            payload = _read_json(path)
        except (OSError, ValueError) as exc:
            entry["errors"].append(f"JSON 解析失败: {exc}")
            report["errors"].append(f"{name}: JSON 解析失败: {exc}")
            continue

        if not isinstance(payload, list):
            entry["errors"].append("顶层必须为 JSON 数组")
            report["errors"].append(f"{name}: 顶层必须为 JSON 数组")
            continue

        entry["count"] = len(payload)
        entry["valid"] = True
        _validate_content(name, payload, entry, report)

    report["ok"] = not report["errors"]
    return report


def _validate_content(
    name: str,
    payload: List[Any],
    entry: Dict[str, Any],
    report: Dict[str, Any],
) -> None:
    """按冻结契约校验某个数据文件的内容。"""
    model = {
        STUDENTS_FILE: Student,
        CLASSROOMS_FILE: Classroom,
        TIMETABLE_FILE: TimetableEntry,
        RESERVATIONS_FILE: Reservation,
    }[name]

    try:
        records = parse_records(payload, model, name)
    except ValidationError as exc:
        entry["valid"] = False
        entry["errors"].append(str(exc))
        report["errors"].append(f"{name}: {exc}")
        return

    if name == STUDENTS_FILE:
        mapping = {record.studentId: record.name for record in records}
        if mapping.get("2025001") != "张三":
            _fail(entry, report, name, "缺少白名单学生 2025001=张三")
        if mapping.get("2025002") != "李四":
            _fail(entry, report, name, "缺少白名单学生 2025002=李四")
    elif name == CLASSROOMS_FILE:
        ids = [record.id for record in records]
        if len(ids) != len(CLASSROOM_IDS) or set(ids) != set(CLASSROOM_IDS):
            _fail(entry, report, name, "教室编号集合必须恰为 A-101 至 A-110")
        by_id = {record.id: record for record in records}
        room = by_id.get("A-101")
        if room is None or room.capacity != 50 or room.multimedia is not True:
            _fail(entry, report, name, "A-101 必须 capacity=50 且 multimedia=true")
        for record in records:
            if record.id == "A-101":
                continue
            if record.capacity > 40:
                _fail(
                    entry,
                    report,
                    name,
                    f"教室 {record.id} 的 capacity 超过 40: {record.capacity}",
                )
    elif name == TIMETABLE_FILE:
        matched = [
            record
            for record in records
            if record.classroomId == "A-102"
            and record.date == "2030-05-21"
            and record.start == "10:00"
            and record.end == "12:00"
        ]
        if not matched:
            _fail(
                entry,
                report,
                name,
                "缺少课表记录 classroomId=A-102,date=2030-05-21,start=10:00,end=12:00",
            )
    elif name == RESERVATIONS_FILE:
        for record in records:
            if record.status not in {"reserved", "checked_in", "canceled", "released", "expired"}:
                _fail(entry, report, name, f"非法预约状态: {record.status!r}")


def _fail(
    entry: Dict[str, Any], report: Dict[str, Any], name: str, message: str
) -> None:
    entry["valid"] = False
    entry["errors"].append(message)
    report["errors"].append(f"{name}: {message}")


def health_payload() -> Dict[str, Any]:
    """返回 GET /api/health 的响应体（键集合与 HealthResponse 完全一致）。"""
    return HealthResponse(status=HEALTH_STATUS_OK).to_dict()
