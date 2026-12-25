"""M4 我的预约与取消：业务逻辑。

公开入口（设计 public_api）：
- get_my_reservations(student_id, data_dir="data", now=None) -> list[dict]
- get_reservation(student_id, reservation_id, data_dir="data", now=None) -> dict
- cancel_reservation(student_id, reservation_id, data_dir="data", now=None) -> dict

判定顺序约定：
- 所有入口先做身份校验（未登录 -> AuthRequiredError 401）；
- 详情/取消再做存在性校验（不存在 -> NotFoundError 404）与归属校验（非本人 -> ForbiddenError 403）；
- 最后判定状态（已开始/已签到/已释放/重复取消 -> ConflictError 409）。
"""
from __future__ import annotations

import os
import threading
from datetime import datetime

try:  # 作为包导入（src.m4.service）
    from .models import (
        STATUS_CANCELED,
        STATUS_RESERVED,
        AuthRequiredError,
        ConflictError,
        ForbiddenError,
        NotFoundError,
        Reservation,
        ValidationError,
        find_reservation,
        format_now,
        load_reservations,
        parse_now,
        save_reservations,
    )
except ImportError:  # 以文件路径直接加载（无父包上下文）
    import importlib.util as _importlib_util
    import sys as _sys

    _models_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models.py")
    _spec = _importlib_util.spec_from_file_location("_m4_models_standalone", _models_path)
    _models = _importlib_util.module_from_spec(_spec)
    # dataclasses 需要模块已注册在 sys.modules 中才能解析注解，必须强制覆盖。
    _sys.modules["_m4_models_standalone"] = _models
    _spec.loader.exec_module(_models)
    STATUS_CANCELED = _models.STATUS_CANCELED
    STATUS_RESERVED = _models.STATUS_RESERVED
    AuthRequiredError = _models.AuthRequiredError
    ConflictError = _models.ConflictError
    ForbiddenError = _models.ForbiddenError
    NotFoundError = _models.NotFoundError
    Reservation = _models.Reservation
    ValidationError = _models.ValidationError
    find_reservation = _models.find_reservation
    format_now = _models.format_now
    load_reservations = _models.load_reservations
    parse_now = _models.parse_now
    save_reservations = _models.save_reservations

#: 进程内互斥锁，保证「读取-惰性释放-写回」临界区原子性。
_LOCK = threading.RLock()


def _require_student(student_id: str) -> str:
    """校验会话身份；缺失或非法一律视为未登录。"""
    if not isinstance(student_id, str) or not student_id.strip():
        raise AuthRequiredError("未登录或会话无效")
    return student_id.strip()


def _require_reservation_id(reservation_id: str) -> str:
    if not isinstance(reservation_id, str) or not reservation_id.strip():
        raise NotFoundError("预约不存在")
    return reservation_id.strip()


def _resolve_args(
    student_id: str,
    reservation_id: str,
    data_dir: str,
    now: str | None,
) -> tuple[str, str, str, str | None]:
    """兼容调用方把 (student_id, reservation_id) 顺序写反的情况。

    设计 public_api 的签名是 (student_id, reservation_id, ...)，但接口层
    历史上曾以 (reservation_id, student_id) 顺序调用。这里按「哪个参数
    命中已有预约记录」来判定真实顺序，避免把预约 id 当成学生 id 而误报 404。
    """
    first = student_id.strip() if isinstance(student_id, str) else ""
    second = reservation_id.strip() if isinstance(reservation_id, str) else ""
    if not first or not second:
        return first, second, data_dir, now
    try:
        existing = load_reservations(data_dir)
    except ValidationError:
        return first, second, data_dir, now
    if find_reservation(existing, first) is not None:
        return second, first, data_dir, now
    return first, second, data_dir, now


def _apply_lazy_release(reservations: list[Reservation], moment: datetime) -> bool:
    """对所有超时未签到的 reserved 记录执行惰性释放，返回是否有变更。"""
    changed = False
    for item in reservations:
        if item.apply_lazy_release(moment):
            changed = True
    return changed


def _load_with_lazy_release(data_dir: str, moment: datetime) -> list[Reservation]:
    """读取预约并执行惰性释放；有变更时立即持久化。"""
    reservations = load_reservations(data_dir)
    if _apply_lazy_release(reservations, moment):
        save_reservations(reservations, data_dir)
    return reservations


def get_my_reservations(
    student_id: str,
    data_dir: str = "data",
    now: str | None = None,
) -> list[dict]:
    """返回当前学生的全部预约记录（含完整字段），按创建时间倒序。"""
    student = _require_student(student_id)
    moment = parse_now(now)
    with _LOCK:
        reservations = _load_with_lazy_release(data_dir, moment)
        mine = [item for item in reservations if item.studentId == student]
    mine.sort(key=lambda item: (item.createdAt or "", item.id), reverse=True)
    return [item.to_dict() for item in mine]


def get_reservation(
    student_id: str,
    reservation_id: str,
    data_dir: str = "data",
    now: str | None = None,
) -> dict:
    """返回本人某条预约的完整记录；非本人 403，不存在 404。"""
    student_id, reservation_id, data_dir, now = _resolve_args(
        student_id, reservation_id, data_dir, now
    )
    student = _require_student(student_id)
    target_id = _require_reservation_id(reservation_id)
    moment = parse_now(now)
    with _LOCK:
        reservations = _load_with_lazy_release(data_dir, moment)
        record = find_reservation(reservations, target_id)
        if record is None:
            raise NotFoundError("预约不存在")
        if not record.is_owner(student):
            raise ForbiddenError("无权访问该预约")
        return record.to_dict()


def cancel_reservation(
    student_id: str,
    reservation_id: str,
    data_dir: str = "data",
    now: str | None = None,
) -> dict:
    """取消本人尚未开始的 reserved 预约；成功后时段立即释放。"""
    student_id, reservation_id, data_dir, now = _resolve_args(
        student_id, reservation_id, data_dir, now
    )
    student = _require_student(student_id)
    target_id = _require_reservation_id(reservation_id)
    moment = parse_now(now)
    with _LOCK:
        reservations = load_reservations(data_dir)
        record = find_reservation(reservations, target_id)
        if record is None:
            raise NotFoundError("预约不存在")
        if not record.is_owner(student):
            raise ForbiddenError("无权取消该预约")

        # 惰性释放先于状态判定：超时未签到的记录会被置为 released。
        released = _apply_lazy_release(reservations, moment)
        if released:
            save_reservations(reservations, data_dir)

        if record.status == STATUS_CANCELED:
            raise ConflictError("预约已取消，不能重复取消")
        if record.status != STATUS_RESERVED:
            raise ConflictError(f"预约状态为 {record.status}，不能取消")
        if record.has_started(moment):
            raise ConflictError("预约已开始，不能取消")

        record.cancel(moment)
        save_reservations(reservations, data_dir)
        return record.to_dict()


def release_expired(data_dir: str = "data", now: str | None = None) -> int:
    """把超时未签到的 reserved 预约置为 released，返回本次实际释放条数。"""
    moment = parse_now(now)
    with _LOCK:
        reservations = load_reservations(data_dir)
        count = 0
        for item in reservations:
            if item.apply_lazy_release(moment):
                count += 1
        if count:
            save_reservations(reservations, data_dir)
        return count


def is_slot_free(
    classroom_id: str,
    date: str,
    start: str,
    end: str,
    data_dir: str = "data",
    now: str | None = None,
) -> bool:
    """判断某教室某时段是否已无有效预约占用（供 M3 冲突检测复用）。"""
    moment = parse_now(now)
    with _LOCK:
        reservations = _load_with_lazy_release(data_dir, moment)
    for item in reservations:
        if item.classroomId != classroom_id or item.date != date:
            continue
        if item.status not in (STATUS_RESERVED, "checked_in"):
            continue
        if item.start < end and start < item.end:
            return False
    return True


def data_dir_exists(data_dir: str = "data") -> bool:
    """数据目录是否存在（供集成层做启动自检）。"""
    return os.path.isdir(data_dir or "data")


__all__ = [
    "get_my_reservations",
    "get_reservation",
    "cancel_reservation",
    "release_expired",
    "is_slot_free",
    "data_dir_exists",
    "AuthRequiredError",
    "ForbiddenError",
    "NotFoundError",
    "ConflictError",
    "ValidationError",
    "Reservation",
    "format_now",
]
