"""M5 到场签到与自动释放：业务逻辑与接口路由。

只依赖 Python 标准库。公开入口：
- checkin_reservation(reservation_id, code, student_id, data_dir=None, now=None) -> (status, body)
- release_expired(data_dir=None, now=None) -> {"released": int}
- lazy_release_expired(data_dir=None, now=None) -> int
- find_reservation(reservation_id, data_dir=None) -> dict | None
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from src.m5 import models
from src.m5.models import (
    RESERVATIONS_FILE,
    STATUS_CHECKED_IN,
    STATUS_RELEASED,
    STATUS_RESERVED,
    Reservation,
)

# ---------------------------------------------------------------------------
# 路径与并发
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()


def _project_root() -> Path:
    """项目根目录（src/m5/service.py 的上两级）。"""
    return Path(__file__).resolve().parents[2]


def resolve_data_dir(data_dir: str | os.PathLike[str] | None = None) -> Path:
    """解析数据目录：显式传入优先，其次 DATA_DIR / APP_DATA_DIR，最后项目根 data/。"""
    if data_dir is not None:
        return Path(data_dir)
    for env_name in ("DATA_DIR", "APP_DATA_DIR"):
        env_dir = os.environ.get(env_name)
        if env_dir:
            return Path(env_dir)
    return _project_root() / "data"


def reservations_path(data_dir: str | os.PathLike[str] | None = None) -> Path:
    return resolve_data_dir(data_dir) / RESERVATIONS_FILE


def _read_records(path: Path) -> list[dict[str, Any]]:
    """读取 reservations.json；文件缺失或为空返回空列表，内容损坏抛 ValueError。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not text.strip():
        return []
    try:
        raw = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"corrupted reservations file: {path}") from exc
    return models.normalize_records(raw)


def _write_records(path: Path, records: list[dict[str, Any]]) -> None:
    """原子写回 reservations.json（临时文件 + os.replace）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(records, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".reservations-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# 惰性释放
# ---------------------------------------------------------------------------


def _release_due_records(records: list[dict[str, Any]], moment: datetime) -> int:
    """就地释放超时未签到的 reserved 记录，返回本次实际释放条数。"""
    released = 0
    for record in records:
        if models.is_release_due(record, moment):
            record["status"] = STATUS_RELEASED
            released += 1
    return released


def release_expired(
    data_dir: str | None = None,
    now: datetime | str | None = None,
) -> dict:
    """把超时未签到的 reserved 预约置为 released，返回 {"released": n}。

    幂等：重复调用返回 released=0。
    """
    moment = models.parse_now(now)
    path = reservations_path(data_dir)
    with _LOCK:
        try:
            records = _read_records(path)
        except ValueError:
            # 数据文件损坏：不写盘，避免用空列表覆盖整库
            return {"released": 0}
        released = _release_due_records(records, moment)
        if released:
            _write_records(path, records)
    return {"released": released}


def lazy_release_expired(
    data_dir: str | None = None,
    now: datetime | str | None = None,
) -> int:
    """惰性检查：释放超时未签到预约，返回本次释放条数（不抛异常）。"""
    try:
        result = release_expired(data_dir=data_dir, now=now)
    except Exception:
        return 0
    return int(result.get("released", 0))


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def find_reservation(reservation_id: str, data_dir: str | None = None) -> dict | None:
    """按 id 查找预约记录，找不到返回 None。"""
    if not isinstance(reservation_id, str) or not reservation_id:
        return None
    path = reservations_path(data_dir)
    with _LOCK:
        try:
            records = _read_records(path)
        except ValueError:
            return None
    return models.find_record(records, reservation_id)


# ---------------------------------------------------------------------------
# 签到
# ---------------------------------------------------------------------------


def checkin_reservation(
    reservation_id: str,
    code: str | None,
    student_id: str | None,
    data_dir: str | None = None,
    now: datetime | str | None = None,
) -> tuple[int, dict]:
    """POST /api/reservations/{id}/checkin 的业务实现。

    校验顺序（固定）：未登录 401 → 不存在 404 → 非本人 403 →
    非 reserved 409 → 预约码错误 400 → 不在窗口 409。
    """
    # 1) 未登录
    if not isinstance(student_id, str) or not student_id.strip():
        return models.unauthorized()

    moment = models.parse_now(now)
    path = reservations_path(data_dir)

    with _LOCK:
        try:
            records = _read_records(path)
        except ValueError:
            return 500, models.error_body("reservations data corrupted")

        # 请求入口惰性释放：超时未签到的记录先变为 released
        released = _release_due_records(records, moment)
        if released:
            _write_records(path, records)

        # 2) 不存在
        record = models.find_record(records, reservation_id)
        if record is None:
            return models.not_found()

        # 3) 非本人
        if record.get("studentId") != student_id:
            return models.forbidden()

        # 4) 非 reserved
        if record.get("status") != STATUS_RESERVED:
            return models.not_reserved()

        # 5) 预约码错误（先于时间窗口判断）
        if not models.code_matches(record, code):
            return models.invalid_code()

        # 6) 不在签到窗口
        if not models.in_checkin_window(record, moment):
            return models.not_in_window()

        # 通过全部校验：reserved -> checked_in
        updated = Reservation.from_dict(record)
        updated.status = STATUS_CHECKED_IN
        payload = updated.to_dict()
        for index, item in enumerate(records):
            if item.get("id") == reservation_id:
                records[index] = payload
                break
        _write_records(path, records)
        return 200, payload


# ---------------------------------------------------------------------------
# 路由表（供 app 层注册；仅包含本模块声明的两个接口）
# ---------------------------------------------------------------------------

ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "/api/reservations/{id}/checkin"),
    ("POST", "/api/maintenance/release-expired"),
)


def handle_checkin(
    reservation_id: str,
    body: Any = None,
    student_id: str | None = None,
    data_dir: str | None = None,
    now: datetime | str | None = None,
) -> tuple[int, dict]:
    """路由适配：从请求体取 code 后调用 checkin_reservation。"""
    code = None
    if isinstance(body, dict):
        code = body.get("code")
    return checkin_reservation(
        reservation_id=reservation_id,
        code=code,
        student_id=student_id,
        data_dir=data_dir,
        now=now,
    )


def handle_release_expired(
    data_dir: str | None = None,
    now: datetime | str | None = None,
) -> tuple[int, dict]:
    """路由适配：POST /api/maintenance/release-expired。"""
    return 200, release_expired(data_dir=data_dir, now=now)


__all__ = [
    "ROUTES",
    "checkin_reservation",
    "find_reservation",
    "handle_checkin",
    "handle_release_expired",
    "lazy_release_expired",
    "release_expired",
    "reservations_path",
    "resolve_data_dir",
]
