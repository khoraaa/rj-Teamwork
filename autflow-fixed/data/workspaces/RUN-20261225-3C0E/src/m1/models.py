"""M1 学生身份确认：数据模型与校验异常。

本模块只依赖 Python 标准库，供 src.m1.service 与接口层复用。
"""
from __future__ import annotations



from dataclasses import dataclass, field
from typing import Any, Mapping

__all__ = [
    "Student",
    "Session",
    "SessionResponse",
    "ErrorResponse",
    "InvalidSessionRequestError",
    "SessionForbiddenError",
    "SESSION_COOKIE_NAME",
    "SESSION_COOKIE_MAX_AGE",
    "normalize_text",
    "require_text",
    "parse_cookie_header",
    "build_session_cookie",
    "build_clear_session_cookie",
]

SESSION_COOKIE_NAME = "sid"
SESSION_COOKIE_MAX_AGE = 86400


class InvalidSessionRequestError(ValueError):
    """POST /api/session 请求参数缺失或类型非法（映射为 400）。"""

    status = 400

    def __init__(self, message: str = "invalid session request") -> None:
        super().__init__(message)
        self.message = message


class SessionForbiddenError(PermissionError):
    """学号不在白名单或姓名不匹配（映射为 403）。"""

    status = 403

    def __init__(self, message: str = "student not allowed") -> None:
        super().__init__(message)
        self.message = message


def normalize_text(value: Any) -> str | None:
    """把任意输入规整为去空白字符串；非字符串或空串返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def require_text(value: Any, field_name: str) -> str:
    """校验必填文本字段，非法时抛出 InvalidSessionRequestError。"""
    text = normalize_text(value)
    if text is None:
        raise InvalidSessionRequestError(f"{field_name} is required")
    return text


@dataclass(frozen=True)
class Student:
    """白名单学生。"""

    studentId: str
    name: str

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "Student | None":
        student_id = normalize_text(raw.get("studentId"))
        name = normalize_text(raw.get("name"))
        if student_id is None or name is None:
            return None
        return cls(studentId=student_id, name=name)

    def to_dict(self) -> dict[str, str]:
        return {"studentId": self.studentId, "name": self.name}


@dataclass(frozen=True)
class Session:
    """服务端会话记录。"""

    sid: str
    studentId: str
    name: str

    @property
    def student(self) -> Student:
        return Student(studentId=self.studentId, name=self.name)

    def to_dict(self) -> dict[str, str]:
        return {"sid": self.sid, "studentId": self.studentId, "name": self.name}


@dataclass(frozen=True)
class SessionResponse:
    """POST /api/session 成功响应体。"""

    studentId: str
    name: str

    def to_dict(self) -> dict[str, str]:
        return {"studentId": self.studentId, "name": self.name}


@dataclass(frozen=True)
class ErrorResponse:
    """统一错误响应体。"""

    error: str

    def to_dict(self) -> dict[str, str]:
        return {"error": self.error}


def parse_cookie_header(cookie_header: str | None) -> dict[str, str]:
    """解析 Cookie 请求头为字典；非法输入返回空字典。"""
    cookies: dict[str, str] = {}
    if not isinstance(cookie_header, str) or not cookie_header.strip():
        return cookies
    for chunk in cookie_header.split(";"):
        item = chunk.strip()
        if not item or "=" not in item:
            continue
        key, _, value = item.partition("=")
        key = key.strip()
        if not key:
            continue
        cookies[key] = value.strip().strip('"')
    return cookies


def build_session_cookie(sid: str, *, max_age: int = SESSION_COOKIE_MAX_AGE) -> str:
    """构造登录成功时下发的 Set-Cookie 值。"""
    return (
        f"{SESSION_COOKIE_NAME}={sid}; Path=/; HttpOnly; SameSite=Lax; "
        f"Max-Age={int(max_age)}"
    )


def build_clear_session_cookie() -> str:
    """构造清除 sid Cookie 的 Set-Cookie 值。"""
    return f"{SESSION_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"