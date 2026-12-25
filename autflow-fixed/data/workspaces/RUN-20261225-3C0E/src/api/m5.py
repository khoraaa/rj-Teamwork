"""M5 到场签到与自动释放 —— 接口层。

对外只暴露一个入口 ``handle_request``，由 app 层按路由把 METHOD / path /
请求体 / 已认证学生身份 / 数据目录 / 当前时间传入，返回 (status, body)。

路由：
  POST /api/reservations/{id}/checkin   -> 200 / 400 / 401 / 403 / 404 / 409
  POST /api/maintenance/release-expired -> 200
"""
from __future__ import annotations



import re
from datetime import datetime
from typing import Any

from src.m5 import service as m5_service

CHECKIN_PATH_RE = re.compile(r"^/api/reservations/([^/]+)/checkin$")
RELEASE_EXPIRED_PATH = "/api/maintenance/release-expired"


def _error(status: int, message: str) -> tuple[int, dict]:
    return status, {"error": message}


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


class _InvalidNow(ValueError):
    """非法时间参数：由调用方转换为 400 错误，绝不静默回落到系统真实时间。"""


def _to_naive(moment: datetime) -> datetime:
    """把 tz-aware datetime 归一化为 naive（去掉时区信息），naive 原样返回。"""
    if moment.tzinfo is not None:
        return moment.replace(tzinfo=None)
    return moment


def _normalize_now(now: datetime | str | None) -> datetime | None:
    """归一化时间参数。

    - None：交由业务层按 APP_NOW / 系统时间解析（合法缺省）。
    - datetime：归一化为 naive 后返回。
    - str：必须是可解析的 ISO 时间，空串或无法解析一律抛 _InvalidNow。
    - 其他类型：抛 _InvalidNow。
    """
    if now is None:
        return None
    if isinstance(now, datetime):
        return _to_naive(now)
    if isinstance(now, str):
        text = now.strip()
        if not text:
            raise _InvalidNow("invalid now: empty string")
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise _InvalidNow(f"invalid now: {now!r}") from exc
        return _to_naive(parsed)
    raise _InvalidNow(f"invalid now type: {type(now).__name__}")


def _call_service(func, *args, **kwargs):
    """调用业务层函数，兼容 (status, body) 与 body 两种返回形状。"""
    result = func(*args, **kwargs)
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], int):
        return result[0], _as_dict(result[1])
    return 200, _as_dict(result)


def _handle_checkin(
    reservation_id: str,
    body: dict | None,
    student_id: str | None,
    data_dir: str | None,
    now: datetime | str | None,
) -> tuple[int, dict]:
    if not student_id:
        return _error(401, "unauthorized")

    payload = _as_dict(body)
    moment = _normalize_now(now)

    status, result = _call_service(
        m5_service.checkin_reservation,
        reservation_id,
        payload.get("code"),
        student_id,
        data_dir=data_dir,
        now=moment,
    )
    if status != 200:
        return status, result
    return 200, result


def _handle_release_expired(
    data_dir: str | None,
    now: datetime | str | None,
) -> tuple[int, dict]:
    moment = _normalize_now(now)
    status, result = _call_service(
        m5_service.release_expired,
        data_dir=data_dir,
        now=moment,
    )
    if status != 200:
        return status, result
    released = result.get("released", 0)
    if not isinstance(released, int) or isinstance(released, bool):
        released = 0
    return 200, {"released": released}


def handle_request(
    method: str,
    path: str,
    body: dict | None = None,
    student_id: str | None = None,
    data_dir: str | None = None,
    now: datetime | str | None = None,
) -> tuple[int, dict]:
    """M5 路由分发入口。"""
    verb = (method or "").upper()
    raw_path = path or ""
    clean_path = raw_path.split("?", 1)[0].rstrip("/") or "/"

    if verb == "POST":
        match = CHECKIN_PATH_RE.match(clean_path)
        if match:
            return _handle_checkin(
                match.group(1), body, student_id, data_dir, now
            )
        if clean_path == RELEASE_EXPIRED_PATH:
            return _handle_release_expired(data_dir, now)

    return _error(404, "not found")