"""M1 学生身份确认：接口层。

只暴露设计文档 public_api 声明的入口 handle_request。
"""
from __future__ import annotations





import datetime
from typing import Any

from src.m1.models import (
    InvalidSessionRequestError,
    SessionForbiddenError,
    build_session_cookie,
)
from src.m1.service import (
    SessionStore,
    error_response,
    login_student,
    session_success_response,
)

__all__ = ["handle_request"]

SESSION_PATH = "/api/session"


def _json_headers(
    extra: dict[str, str] | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if extra:
        headers.update(extra)
    if overrides:
        headers.update(overrides)
    return headers


def _error(status: int, message: str, extra_headers: dict[str, str] | None = None):
    """调用服务层 error_response，解包其 (status, body, headers) 三元组。"""
    err_status, err_body, err_headers = error_response(status, message)
    return err_status, err_body, _json_headers(err_headers, extra_headers)


def _normalize_path(path: str) -> str:
    if not isinstance(path, str):
        return ""
    text = path.strip()
    if not text:
        return ""
    if "?" in text:
        text = text.split("?", 1)[0]
    if len(text) > 1 and text.endswith("/"):
        text = text.rstrip("/")
    return text


def handle_request(
    method: str,
    path: str,
    *,
    body: dict | None = None,
    cookie_header: str | None = None,
    data_dir: str = "data",
    session_store: SessionStore | None = None,
    now: datetime.datetime | None = None,
) -> tuple[int, dict, dict[str, str]]:
    """处理 M1 模块的 POST /api/session 请求。

    返回 (status, body, headers)。成功时 headers 含 Set-Cookie: sid=...。
    """
    verb = method.strip().upper() if isinstance(method, str) else ""
    target = _normalize_path(path)

    if target != SESSION_PATH:
        return _error(404, "not found")
    if verb != "POST":
        return _error(405, "method not allowed", {"Allow": "POST"})

    payload: dict[str, Any] = body if isinstance(body, dict) else {}

    try:
        result = login_student(
            payload.get("studentId"),
            payload.get("name"),
            data_dir=data_dir,
            session_store=session_store,
        )
    except InvalidSessionRequestError as exc:
        return _error(400, exc.message)
    except SessionForbiddenError as exc:
        return _error(403, exc.message)

    status, response_body, response_headers = session_success_response(
        result["studentId"], result["name"], result["sid"]
    )
    return status, response_body, _json_headers(response_headers)