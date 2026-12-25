"""M1 学生身份确认：白名单会话认证服务。

只依赖 Python 标准库。对外暴露的入口见 __all__，与设计文档 public_api 一致。
"""
from __future__ import annotations



import json
import os
import secrets
import threading
from typing import Any

from src.m1.models import (
    SESSION_COOKIE_NAME,
    ErrorResponse,
    InvalidSessionRequestError,
    Session,
    SessionForbiddenError,
    SessionResponse,
    Student,
    build_session_cookie,
    normalize_text,
    parse_cookie_header,
    require_text,
)

__all__ = [
    "SessionStore",
    "load_students",
    "find_student",
    "login_student",
    "authenticate_session",
    "authenticate_cookie",
    "error_response",
    "session_success_response",
    "session_error_response",
    "reset_default_session_store",
    "get_default_session_store",
    "SESSION_COOKIE_NAME",
]

STUDENTS_FILENAME = "students.json"
DEFAULT_DATA_DIR = "data"

_LOCK = threading.RLock()
_DEFAULT_SESSION_STORE: "SessionStore | None" = None


class SessionStore:
    """线程安全的会话存储（sid -> Session）。"""

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}
        self._lock = threading.RLock()

    def create(self, student_id: str, name: str) -> str:
        """为白名单学生创建会话并返回 sid。"""
        sid = secrets.token_urlsafe(32)
        session = Session(sid=sid, studentId=student_id, name=name)
        with self._lock:
            self._sessions[sid] = session
        return sid

    def get(self, sid: str) -> Session | None:
        """按 sid 查询会话；不存在返回 None。"""
        if not isinstance(sid, str) or not sid:
            return None
        with self._lock:
            return self._sessions.get(sid)

    def invalidate(self, sid: str) -> None:
        """注销指定会话。"""
        if not isinstance(sid, str) or not sid:
            return
        with self._lock:
            self._sessions.pop(sid, None)

    def clear(self) -> None:
        """清空全部会话。"""
        with self._lock:
            self._sessions.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._sessions)

    def __contains__(self, sid: object) -> bool:
        return self.get(sid) is not None if isinstance(sid, str) else False


def get_default_session_store() -> SessionStore:
    """返回进程级默认会话存储（懒加载）。"""
    global _DEFAULT_SESSION_STORE
    with _LOCK:
        if _DEFAULT_SESSION_STORE is None:
            _DEFAULT_SESSION_STORE = SessionStore()
        return _DEFAULT_SESSION_STORE


def reset_default_session_store() -> None:
    """重置进程级默认会话存储，供测试隔离使用。"""
    global _DEFAULT_SESSION_STORE
    with _LOCK:
        if _DEFAULT_SESSION_STORE is not None:
            _DEFAULT_SESSION_STORE.clear()
        _DEFAULT_SESSION_STORE = SessionStore()


def _resolve_store(session_store: SessionStore | None) -> SessionStore:
    return session_store if session_store is not None else get_default_session_store()


def _students_path(data_dir: str) -> str:
    base = data_dir if isinstance(data_dir, str) and data_dir else DEFAULT_DATA_DIR
    return os.path.join(base, STUDENTS_FILENAME)


def load_students(data_dir: str = "data") -> dict[str, dict[str, str]]:
    """读取 data_dir/students.json，返回 {studentId: {"studentId":..., "name":...}}。

    文件缺失或内容非法时返回空字典，不抛异常。
    """
    path = _students_path(data_dir)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw: Any = json.load(handle)
    except (OSError, ValueError):
        return {}

    records: list[Any]
    if isinstance(raw, dict):
        records = list(raw.values())
    elif isinstance(raw, list):
        records = raw
    else:
        return {}

    students: dict[str, dict[str, str]] = {}
    for item in records:
        if not isinstance(item, dict):
            continue
        student = Student.from_mapping(item)
        if student is None:
            continue
        students[student.studentId] = student.to_dict()
    return students


def find_student(student_id: str, *, data_dir: str = "data") -> Student | None:
    """按学号在白名单中查找学生；不存在返回 None。"""
    key = normalize_text(student_id)
    if key is None:
        return None
    record = load_students(data_dir).get(key)
    if record is None:
        return None
    return Student(studentId=record["studentId"], name=record["name"])


def login_student(
    student_id: str | None,
    name: str | None,
    *,
    data_dir: str = "data",
    session_store: SessionStore | None = None,
) -> dict[str, str]:
    """校验白名单会话登录请求。

    参数缺失/类型非法 -> InvalidSessionRequestError(400)；
    非白名单或姓名不匹配 -> SessionForbiddenError(403)；
    成功 -> 创建会话并返回 {"studentId":..., "name":..., "sid":...}。
    """
    sid_input = require_text(student_id, "studentId")
    name_input = require_text(name, "name")

    student = find_student(sid_input, data_dir=data_dir)
    if student is None or student.name != name_input:
        raise SessionForbiddenError("student not in whitelist or name mismatch")

    store = _resolve_store(session_store)
    sid = store.create(student.studentId, student.name)
    return {"studentId": student.studentId, "name": student.name, "sid": sid}


def authenticate_session(
    sid: str | None,
    *,
    session_store: SessionStore | None = None,
) -> Student | None:
    """按 sid 认证会话；无效返回 None。"""
    token = normalize_text(sid)
    if token is None:
        return None
    session = _resolve_store(session_store).get(token)
    if session is None:
        return None
    return session.student


def authenticate_cookie(
    cookie_header: str | None,
    *,
    session_store: SessionStore | None = None,
) -> Student | None:
    """从 Cookie 请求头解析 sid 并认证；无效返回 None。"""
    cookies = parse_cookie_header(cookie_header)
    sid = cookies.get(SESSION_COOKIE_NAME)
    if sid is None:
        return None
    return authenticate_session(sid, session_store=session_store)


def error_response(status: int, message: str) -> tuple[int, dict[str, str], dict[str, str]]:
    """构造统一错误响应：(status, body, headers)。headers 为空，不下发 sid。"""
    body = ErrorResponse(error=str(message)).to_dict()
    return int(status), body, {}


def session_success_response(
    student_id: str,
    name: str,
    sid: str,
) -> tuple[int, dict[str, str], dict[str, str]]:
    """构造登录成功响应：(200, {"studentId","name"}, {"Set-Cookie": ...})。"""
    body = SessionResponse(studentId=student_id, name=name).to_dict()
    headers = {"Set-Cookie": build_session_cookie(sid)}
    return 200, body, headers


def session_error_response(exc: Exception) -> tuple[int, dict[str, str], dict[str, str]]:
    """把登录异常映射为统一错误响应。"""
    if isinstance(exc, InvalidSessionRequestError):
        return error_response(400, exc.message)
    if isinstance(exc, SessionForbiddenError):
        return error_response(403, exc.message)
    return error_response(400, "invalid session request")