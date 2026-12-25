"""M4「我的预约与取消」接口层。

对外只暴露一个入口 ``handle_request``，由集成层（src.app）按路由把
(method, path, query, body, student_id, data_dir, now) 传入，返回
(status, payload, headers) 三元组。

路由：
  GET  /api/reservations/mine
  GET  /api/reservations/{id}
  POST /api/reservations/{id}/cancel
"""

from __future__ import annotations

from typing import Any

from src.m4 import service as m4_service

JSON_HEADERS: dict[str, str] = {"Content-Type": "application/json; charset=utf-8"}


def _error(status: int, message: str) -> tuple[int, dict, dict[str, str]]:
    return status, {"error": message}, dict(JSON_HEADERS)


def _ok(status: int, payload: Any) -> tuple[int, Any, dict[str, str]]:
    return status, payload, dict(JSON_HEADERS)


def _split_path(path: str) -> list[str]:
    raw = (path or "").split("?", 1)[0].strip()
    return [seg for seg in raw.split("/") if seg]


def _normalize_method(method: str) -> str:
    return (method or "").strip().upper()


def _route(method: str, path: str) -> tuple[str, str | None]:
    """把 (method, path) 解析为 (动作, 预约 id)。

    动作取值：mine / detail / cancel / not_found / method_not_allowed。
    """
    segments = _split_path(path)
    if len(segments) < 3 or segments[0] != "api" or segments[1] != "reservations":
        return "not_found", None

    rest = segments[2:]

    if rest == ["mine"]:
        if method == "GET":
            return "mine", None
        return "method_not_allowed", None

    if len(rest) == 1:
        if method == "GET":
            return "detail", rest[0]
        return "method_not_allowed", None

    if len(rest) == 2 and rest[1] == "cancel":
        if method == "POST":
            return "cancel", rest[0]
        return "method_not_allowed", None

    return "not_found", None


def _require_student(student_id: str | None) -> str | None:
    if student_id is None:
        return None
    value = str(student_id).strip()
    return value or None


def handle_request(
    method: str,
    path: str,
    query: dict[str, list[str]] | None = None,
    body: dict | None = None,
    student_id: str | None = None,
    data_dir: str = "data",
    now: str | None = None,
) -> tuple[int, list[dict] | dict, dict[str, str]]:
    """处理 M4 的三个接口，返回 (status, payload, headers)。"""
    verb = _normalize_method(method)
    action, reservation_id = _route(verb, path)

    if action == "not_found":
        return _error(404, "reservation not found")
    if action == "method_not_allowed":
        return _error(405, "method not allowed")

    sid = _require_student(student_id)
    if sid is None:
        return _error(401, "unauthorized: valid sid session required")

    try:
        if action == "mine":
            return _ok(
                200, m4_service.get_my_reservations(sid, data_dir=data_dir, now=now)
            )
        if action == "detail":
            return _ok(
                200,
                m4_service.get_reservation(
                    sid, reservation_id or "", data_dir=data_dir, now=now
                ),
            )
        return _ok(
            200,
            m4_service.cancel_reservation(
                sid, reservation_id or "", data_dir=data_dir, now=now
            ),
        )
    except m4_service.AuthRequiredError as exc:
        return _error(401, str(exc) or "unauthorized")
    except m4_service.NotFoundError as exc:
        return _error(404, str(exc) or "reservation not found")
    except m4_service.ForbiddenError as exc:
        return _error(403, str(exc) or "forbidden")
    except m4_service.ConflictError as exc:
        return _error(409, str(exc) or "conflict")
    except m4_service.ValidationError as exc:
        return _error(400, str(exc) or "invalid request")
    except ValueError as exc:
        return _error(400, str(exc) or "invalid request")
