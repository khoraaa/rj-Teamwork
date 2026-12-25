"""M3 预约与冲突检测：业务逻辑与接口路由。

仅使用 Python 标准库。核心入口：
- create_reservation(student_id, payload, *, data_dir=None, now=None) -> dict
- validate_reservation_payload(payload, *, now=None) -> dict
- find_conflict(classroom_id, date, start, end, *, data_dir=None) -> dict | None
- load_reservations / load_classrooms / load_timetable
"""

from __future__ import annotations

import json
import os
import random
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from src.m3.models import (
    CLASSROOMS_FILE,
    CODE_LENGTH,
    INITIAL_STATUS,
    RESERVATIONS_FILE,
    TIMETABLE_FILE,
    Reservation,
    ReservationConflictError,
    ReservationValidationError,
    intervals_overlap,
    is_blocking_status,
    normalize_now,
)
from src.m3.models import (
    validate_reservation_payload as _models_validate_reservation_payload,
)

# ---------------------------------------------------------------------------
# 路径与并发临界区
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATA_DIR = _REPO_ROOT / "data"

#: 全局可重入锁：保证「读-判冲突-写」在同一原子临界区内完成
_LOCK = threading.RLock()

#: 进程内预约码去重集合（仅用于降低重复概率，不参与持久化）
_ISSUED_CODES: set[str] = set()


def resolve_data_dir(data_dir: str | os.PathLike[str] | None = None) -> Path:
    """解析数据目录；未指定时使用仓库根目录下的 data/。"""
    if data_dir is None:
        return _DEFAULT_DATA_DIR
    return Path(data_dir)


def _read_json_list(path: Path) -> list[dict]:
    """读取 JSON 数组文件；文件不存在或内容非法时返回空列表。"""
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return []
    if isinstance(raw, dict):
        for key in ("items", "data", "records", "list"):
            value = raw.get(key)
            if isinstance(value, list):
                raw = value
                break
        else:
            return []
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _write_json_list(path: Path, items: list[dict]) -> None:
    """原子写入 JSON 数组文件（先写临时文件再替换）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    with tmp_path.open("w", encoding="utf-8") as handle:
        json.dump(items, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp_path, path)


# ---------------------------------------------------------------------------
# 数据加载
# ---------------------------------------------------------------------------


def load_reservations(data_dir: str | None = None) -> list[dict]:
    """加载 data/reservations.json 中的预约记录列表。"""
    return _read_json_list(resolve_data_dir(data_dir) / RESERVATIONS_FILE)


def load_classrooms(data_dir: str | None = None) -> list[dict]:
    """加载 data/classrooms.json 中的教室列表。"""
    return _read_json_list(resolve_data_dir(data_dir) / CLASSROOMS_FILE)


def load_timetable(data_dir: str | None = None) -> list[dict]:
    """加载 data/timetable.json 中的排课列表。"""
    return _read_json_list(resolve_data_dir(data_dir) / TIMETABLE_FILE)


def _classroom_exists(classroom_id: str, data_dir: str | None = None) -> bool:
    for room in load_classrooms(data_dir):
        if str(room.get("id", "")).strip() == classroom_id:
            return True
    return False


# ---------------------------------------------------------------------------
# 参数校验（公开入口，委托 models 层实现）
# ---------------------------------------------------------------------------


def validate_reservation_payload(
    payload: dict, *, now: datetime | None = None
) -> dict:
    """校验预约请求体并返回归一化字段字典。

    公开入口：委托 src.m3.models.validate_reservation_payload 完成校验，
    非法参数抛 ReservationValidationError（HTTP 400）。
    """
    return _models_validate_reservation_payload(payload, now=now)


# ---------------------------------------------------------------------------
# 冲突检测
# ---------------------------------------------------------------------------


def _overlaps(record: dict, classroom_id: str, date: str, start: str, end: str) -> bool:
    if str(record.get("classroomId", "")).strip() != classroom_id:
        return False
    if str(record.get("date", "")).strip() != date:
        return False
    rec_start = str(record.get("start", "")).strip()
    rec_end = str(record.get("end", "")).strip()
    if not rec_start or not rec_end:
        return False
    try:
        return intervals_overlap(start, end, rec_start, rec_end)
    except ReservationValidationError:
        return False


def find_conflict(
    classroom_id: str,
    date: str,
    start: str,
    end: str,
    *,
    data_dir: str | None = None,
) -> dict | None:
    """查找与给定教室/日期/半开区间重叠的已有预约或排课。

    返回冲突记录（含 source 字段标明来源），无冲突返回 None。
    """
    for record in load_reservations(data_dir):
        if not is_blocking_status(record.get("status", INITIAL_STATUS)):
            continue
        if _overlaps(record, classroom_id, date, start, end):
            conflict = dict(record)
            conflict.setdefault("source", "reservation")
            return conflict

    for record in load_timetable(data_dir):
        if _overlaps(record, classroom_id, date, start, end):
            conflict = dict(record)
            conflict.setdefault("source", "timetable")
            return conflict

    return None


# ---------------------------------------------------------------------------
# 预约创建
# ---------------------------------------------------------------------------


def _generate_reservation_id(existing: list[dict]) -> str:
    used = {str(item.get("id", "")) for item in existing}
    while True:
        candidate = f"R{uuid.uuid4().hex[:12].upper()}"
        if candidate not in used:
            return candidate


def _generate_code(existing: list[dict]) -> str:
    used = {str(item.get("code", "")) for item in existing} | _ISSUED_CODES
    for _ in range(200):
        candidate = "".join(random.choice("0123456789") for _ in range(CODE_LENGTH))
        if candidate not in used:
            _ISSUED_CODES.add(candidate)
            return candidate
    candidate = f"{random.randrange(10 ** CODE_LENGTH):0{CODE_LENGTH}d}"
    _ISSUED_CODES.add(candidate)
    return candidate


def create_reservation(
    student_id: str,
    payload: dict,
    *,
    data_dir: str | None = None,
    now: datetime | None = None,
) -> dict:
    """创建预约：校验参数 → 原子临界区内冲突检测 → 持久化 → 返回预约记录。

    参数非法抛 ReservationValidationError（400）；
    教室不存在抛 ReservationValidationError（400）；
    与已有预约或排课重叠抛 ReservationConflictError（409）。
    """
    if not isinstance(student_id, str) or not student_id.strip():
        raise ReservationValidationError("studentId 不能为空")
    student_id = student_id.strip()

    current = normalize_now(now)
    fields = validate_reservation_payload(payload, now=current)

    classroom_id = fields["classroomId"]
    date = fields["date"]
    start = fields["start"]
    end = fields["end"]

    with _LOCK:
        if not _classroom_exists(classroom_id, data_dir):
            raise ReservationValidationError(f"教室不存在: {classroom_id}")

        conflict = find_conflict(classroom_id, date, start, end, data_dir=data_dir)
        if conflict is not None:
            source = conflict.get("source", "reservation")
            if source == "timetable":
                raise ReservationConflictError(
                    f"该时段与排课冲突: {classroom_id} {date} {start}-{end}"
                )
            raise ReservationConflictError(
                f"该时段已被预约占用: {classroom_id} {date} {start}-{end}"
            )

        existing = load_reservations(data_dir)
        reservation = Reservation(
            id=_generate_reservation_id(existing),
            studentId=student_id,
            classroomId=classroom_id,
            date=date,
            start=start,
            end=end,
            purpose=fields["purpose"],
            headcount=fields["headcount"],
            contact=fields["contact"],
            code=_generate_code(existing),
            status=INITIAL_STATUS,
        )
        record = reservation.to_dict()
        existing.append(record)
        _write_json_list(resolve_data_dir(data_dir) / RESERVATIONS_FILE, existing)

    return dict(record)


# ---------------------------------------------------------------------------
# 路由（供应用层注册；不新增规格外接口）
# ---------------------------------------------------------------------------

ROUTES: tuple[tuple[str, str], ...] = (("POST", "/api/reservations"),)


def handle_create_reservation(
    student_id: str | None,
    payload: Any,
    *,
    data_dir: str | None = None,
    now: datetime | None = None,
) -> tuple[int, dict]:
    """POST /api/reservations 的路由处理：返回 (status_code, body)。"""
    if not isinstance(student_id, str) or not student_id.strip():
        return 401, {"error": "未登录或会话无效"}
    try:
        record = create_reservation(student_id, payload, data_dir=data_dir, now=now)
    except ReservationConflictError as exc:
        return 409, {"error": exc.message}
    except ReservationValidationError as exc:
        return 400, {"error": exc.message}
    return 201, record


__all__ = [
    "ROUTES",
    "resolve_data_dir",
    "load_reservations",
    "load_classrooms",
    "load_timetable",
    "find_conflict",
    "create_reservation",
    "validate_reservation_payload",
    "handle_create_reservation",
    "ReservationValidationError",
    "ReservationConflictError",
]
