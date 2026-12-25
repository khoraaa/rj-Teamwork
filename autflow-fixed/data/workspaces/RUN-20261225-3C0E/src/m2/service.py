"""M2 空教室查询：业务逻辑。

仅使用 Python 标准库。对外公开入口：
- list_classrooms(...)
- query_classrooms(...)
"""

from __future__ import annotations

import json
import os
from typing import Any

try:  # 作为包导入（src.m2.service）
    from .models import (
        Classroom,
        ClassroomsQueryError,
        overlaps,
        parse_date,
        parse_min_capacity,
        parse_multimedia,
        validate_window,
    )
except ImportError:  # 直接按文件路径加载时回退到绝对导入
    from src.m2.models import (  # type: ignore[no-redef]
        Classroom,
        ClassroomsQueryError,
        overlaps,
        parse_date,
        parse_min_capacity,
        parse_multimedia,
        validate_window,
    )

__all__ = ["list_classrooms", "query_classrooms", "DEFAULT_DATA_DIR"]

DEFAULT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"
)

# 占用查询时段的预约状态（reserved / checked_in 视为占用）
OCCUPYING_STATUSES = ("reserved", "checked_in")


def _resolve_data_dir(data_dir: str | None) -> str:
    if data_dir is None:
        return DEFAULT_DATA_DIR
    text = str(data_dir).strip()
    return text or DEFAULT_DATA_DIR


def _load_json(path: str, default: Any, *, strict: bool = False) -> Any:
    """读取 JSON 数据文件。

    ``strict=True`` 时，文件损坏/半写入/结构非法会抛出
    :class:`ClassroomsQueryError`，而不是静默降级为空数据（否则会把所有
    教室误判为空闲并返回 200）。文件不存在或内容为空仍返回 ``default``。
    """
    name = os.path.basename(path)
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read().strip()
    except OSError as exc:
        if strict:
            raise ClassroomsQueryError(f"{name} cannot be read: {exc}") from exc
        return default
    if not content:
        return default
    try:
        return json.loads(content)
    except (ValueError, TypeError) as exc:
        if strict:
            raise ClassroomsQueryError(f"{name} is not valid JSON: {exc}") from exc
        return default


def _load_classrooms(data_dir: str) -> list[Classroom]:
    raw = _load_json(os.path.join(data_dir, "classrooms.json"), [], strict=True)
    if isinstance(raw, dict):
        raw = raw.get("classrooms", [])
    if not isinstance(raw, list):
        raise ClassroomsQueryError("classrooms.json must contain an array of classrooms")
    rooms: list[Classroom] = []
    for item in raw:
        rooms.append(Classroom.from_dict(item))
    return rooms


def _load_timetable(data_dir: str) -> list[dict[str, Any]]:
    """读取课表占用记录。

    兼容顶层数组，以及 ``{"timetable": [...]}`` / ``{"entries": [...]}`` /
    ``{"slots": [...]}`` / ``{"items": [...]}`` 包装对象；结构不符时抛出
    明确错误，避免把有排课的教室误判为空闲。
    """
    raw = _load_json(os.path.join(data_dir, "timetable.json"), [], strict=True)
    if isinstance(raw, dict):
        for key in ("timetable", "entries", "slots", "items", "records"):
            if key in raw:
                raw = raw[key]
                break
        else:
            raise ClassroomsQueryError(
                "timetable.json must be an array or an object with a timetable/entries array"
            )
    if not isinstance(raw, list):
        raise ClassroomsQueryError("timetable.json must contain an array of timetable entries")
    entries: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ClassroomsQueryError("timetable.json entries must be objects")
        entries.append(item)
    return entries


def _load_reservations(data_dir: str) -> list[dict[str, Any]]:
    """读取预约记录；文件损坏时抛出明确错误而非当作“无占用”。"""
    raw = _load_json(os.path.join(data_dir, "reservations.json"), [], strict=True)
    if isinstance(raw, dict):
        raw = raw.get("reservations", [])
    if not isinstance(raw, list):
        raise ClassroomsQueryError("reservations.json must contain an array of reservations")
    return [item for item in raw if isinstance(item, dict)]


def _building_of(room_id: str) -> str:
    if "-" in room_id:
        return room_id.split("-", 1)[0]
    return room_id


def _occupied_room_ids(
    data_dir: str, building: str, date: str, start: str, end: str
) -> set[str]:
    """返回在给定日期与时段被排课或有效预约占用的教室 id 集合。"""
    occupied: set[str] = set()

    for entry in _load_timetable(data_dir):
        room_id = entry.get("classroomId") or entry.get("roomId") or entry.get("id")
        if not isinstance(room_id, str) or not room_id.strip():
            continue
        room_id = room_id.strip()
        if _building_of(room_id) != building:
            continue
        if str(entry.get("date", "")).strip() != date:
            continue
        slot_start = str(entry.get("start", "")).strip()
        slot_end = str(entry.get("end", "")).strip()
        if not slot_start or not slot_end:
            continue
        if overlaps(start, end, slot_start, slot_end):
            occupied.add(room_id)

    for record in _load_reservations(data_dir):
        status = str(record.get("status", "")).strip()
        if status not in OCCUPYING_STATUSES:
            continue
        room_id = record.get("classroomId") or record.get("roomId")
        if not isinstance(room_id, str) or not room_id.strip():
            continue
        room_id = room_id.strip()
        if _building_of(room_id) != building:
            continue
        if str(record.get("date", "")).strip() != date:
            continue
        slot_start = str(record.get("start", "")).strip()
        slot_end = str(record.get("end", "")).strip()
        if not slot_start or not slot_end:
            continue
        if overlaps(start, end, slot_start, slot_end):
            occupied.add(room_id)

    return occupied


def list_classrooms(
    building: str,
    date: str,
    start: str,
    end: str,
    min_capacity: int | None = None,
    multimedia: bool | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> list[dict[str, object]]:
    """查询指定楼栋、日期与时段内的空闲教室。

    参数非法时抛出 :class:`ClassroomsQueryError`；成功返回教室字典数组，
    每个元素字段集合恰为 ``id`` / ``capacity`` / ``multimedia``。
    """
    if not isinstance(building, str) or not building.strip():
        raise ClassroomsQueryError("building is required and must be a non-empty string")
    building_text = building.strip()

    date_text = parse_date(date, "date")
    start_text, end_text = validate_window(start, end)

    capacity_filter: int | None = None
    if min_capacity is not None:
        capacity_filter = parse_min_capacity(min_capacity)

    multimedia_filter: bool | None = None
    if multimedia is not None:
        multimedia_filter = parse_multimedia(multimedia)

    resolved_dir = _resolve_data_dir(data_dir)
    rooms = _load_classrooms(resolved_dir)
    occupied = _occupied_room_ids(resolved_dir, building_text, date_text, start_text, end_text)

    result: list[dict[str, object]] = []
    for room in rooms:
        if _building_of(room.id) != building_text:
            continue
        if room.id in occupied:
            continue
        if capacity_filter is not None and room.capacity < capacity_filter:
            continue
        if multimedia_filter is not None and room.multimedia is not multimedia_filter:
            continue
        result.append(room.to_dict())

    # 同一教室 id 只保留一条，避免数据文件重复记录导致结果重复
    deduped: dict[str, dict[str, object]] = {}
    for item in result:
        deduped.setdefault(str(item["id"]), item)
    result = list(deduped.values())

    result.sort(key=lambda item: str(item["id"]))
    return result


def query_classrooms(
    query: dict[str, str],
    data_dir: str | None = None,
    now: str | None = None,
) -> list[dict[str, object]]:
    """从 HTTP 查询参数字典解析并执行空教室查询。

    缺少必填参数或参数非法时抛出 :class:`ClassroomsQueryError`。
    """
    if query is None:
        raise ClassroomsQueryError("query parameters are required")
    if not isinstance(query, dict):
        raise ClassroomsQueryError("query parameters must be a mapping")

    params: dict[str, Any] = {}
    for key, value in query.items():
        if isinstance(value, (list, tuple)):
            value = value[0] if value else ""
        params[str(key)] = value

    def _get(name: str) -> Any:
        if name in params:
            return params[name]
        lowered = name.lower()
        for key, value in params.items():
            if key.lower() == lowered:
                return value
        return None

    building = _get("building")
    date = _get("date")
    start = _get("start")
    end = _get("end")

    missing = [
        name
        for name, value in (("building", building), ("date", date), ("start", start), ("end", end))
        if value is None or (isinstance(value, str) and not value.strip())
    ]
    if missing:
        raise ClassroomsQueryError("missing required query parameter(s): " + ", ".join(missing))

    min_capacity_raw = _get("minCapacity")
    if min_capacity_raw is None:
        min_capacity_raw = _get("min_capacity")
    min_capacity = None
    if min_capacity_raw is not None and not (
        isinstance(min_capacity_raw, str) and not min_capacity_raw.strip()
    ):
        min_capacity = parse_min_capacity(min_capacity_raw)

    multimedia_raw = _get("multimedia")
    multimedia = None
    if multimedia_raw is not None and not (
        isinstance(multimedia_raw, str) and not multimedia_raw.strip()
    ):
        multimedia = parse_multimedia(multimedia_raw)

    return list_classrooms(
        building=building,
        date=date,
        start=start,
        end=end,
        min_capacity=min_capacity,
        multimedia=multimedia,
        data_dir=data_dir,
        now=now,
    )
