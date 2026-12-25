"""应用装配与运行入口。

唯一应用入口为 ``src.app:create_app``，启动命令为 ``python -m src.app``，
服务监听 127.0.0.1:18765，持久化数据位于 ``data/*.json``。
"""
from __future__ import annotations


import json
import logging
import os
import re
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from src.api import m1, m2, m3, m4, m5, m6
from src.m1.service import (
    SESSION_COOKIE_NAME,
    authenticate_cookie,
    get_default_session_store,
)

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"
PORT = 18765
DEFAULT_DATA_DIR = os.environ.get("APP_DATA_DIR", "data")

# 路由匹配
_CHECKIN_PATH_RE = getattr(m5, "CHECKIN_PATH_RE", None)
_RELEASE_EXPIRED_PATH = getattr(m5, "RELEASE_EXPIRED_PATH", "/api/maintenance/release-expired")
_HEALTH_PATH = getattr(m6, "HEALTH_PATH", "/api/health")
_SESSION_PATH = getattr(m1, "SESSION_PATH", "/api/session")
_CLASSROOMS_PATH = getattr(m2, "ROUTE_PATH", "/api/classrooms")
_CLASSROOMS_METHOD = getattr(m2, "ROUTE_METHOD", "GET")


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def _now_dt() -> datetime:
    return datetime.now()


def _parse_cookie_header(cookie_header: str | None) -> dict[str, str]:
    cookies: dict[str, str] = {}
    if not cookie_header:
        return cookies
    for part in cookie_header.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        key, value = part.split("=", 1)
        cookies[key.strip()] = value.strip()
    return cookies


def _session_student(cookie_header: str | None) -> dict[str, object] | None:
    """从 Cookie 解析当前学生会话，返回 {studentId, name} 或 None。"""
    cookies = _parse_cookie_header(cookie_header)
    sid = cookies.get(SESSION_COOKIE_NAME)
    if not sid:
        return None
    try:
        student = authenticate_cookie(cookie_header)
    except Exception:
        return None
    if student is None:
        return None
    if hasattr(student, "to_dict"):
        data = student.to_dict()
    elif isinstance(student, dict):
        data = student
    else:
        data = {
            "studentId": getattr(student, "student_id", None) or getattr(student, "studentId", None),
            "name": getattr(student, "name", None),
        }
    student_id = data.get("studentId") or data.get("student_id")
    name = data.get("name")
    if not student_id:
        return None
    return {"studentId": str(student_id), "name": name}


def _normalize_headers(headers: dict[str, str] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    if not headers:
        return result
    for key, value in headers.items():
        if value is None:
            continue
        result[str(key)] = str(value)
    return result


def _dispatch(
    method: str,
    path: str,
    query: dict[str, list[str]],
    body: dict | None,
    cookie_header: str | None,
    data_dir: str,
) -> tuple[int, Any, dict[str, str]]:
    """按路径分发到各业务模块，返回 (status, payload, headers)。"""
    now_iso = _now_iso()
    now_dt = _now_dt()

    # 学生端静态首页
    if method == "GET" and path in ("/", "/index.html"):
        page = Path(__file__).resolve().parent.parent / "static" / "index.html"
        if page.exists():
            return 200, page.read_bytes(), {"Content-Type": "text/html; charset=utf-8"}
        return 404, {"error": "not found"}, {}

    # 健康检查
    if path == _HEALTH_PATH and method == "GET":
        result = m6.handle_request(method, path, data_dir=data_dir, now=now_iso)
        if isinstance(result, tuple):
            status, payload = result[0], result[1]
            headers = result[2] if len(result) > 2 else {}
            return status, payload, _normalize_headers(headers)
        return 200, result, {}

    # 会话登录
    if path == _SESSION_PATH and method == "POST":
        status, payload, headers = m1.handle_request(
            method,
            path,
            body=body,
            cookie_header=cookie_header,
            data_dir=data_dir,
            now=now_dt,
        )
        return status, payload, _normalize_headers(headers)

    # 教室查询
    if path == _CLASSROOMS_PATH and method == _CLASSROOMS_METHOD:
        flat_query = {k: v[0] for k, v in query.items() if v}
        session = _session_student(cookie_header)
        result = m2.handle_request(
            method,
            path,
            query=flat_query,
            session=session,
            data_dir=data_dir,
            now=now_iso,
        )
        if isinstance(result, tuple):
            status, payload = result[0], result[1]
            headers = result[2] if len(result) > 2 else {}
            return status, payload, _normalize_headers(headers)
        return 200, result, {}

    # 维护接口：释放超时预约（无需会话）
    if path == _RELEASE_EXPIRED_PATH and method == "POST":
        result = m5.handle_request(
            method,
            path,
            body=body,
            student_id=None,
            data_dir=data_dir,
            now=now_dt,
        )
        if isinstance(result, tuple):
            status, payload = result[0], result[1]
            headers = result[2] if len(result) > 2 else {}
            return status, payload, _normalize_headers(headers)
        return 200, result, {}

    # 签到接口
    if _CHECKIN_PATH_RE is not None and method == "POST":
        if re.match(_CHECKIN_PATH_RE, path):
            session = _session_student(cookie_header)
            student_id = session.get("studentId") if session else None
            result = m5.handle_request(
                method,
                path,
                body=body,
                student_id=student_id,
                data_dir=data_dir,
                now=now_dt,
            )
            if isinstance(result, tuple):
                status, payload = result[0], result[1]
                headers = result[2] if len(result) > 2 else {}
                return status, payload, _normalize_headers(headers)
            return 200, result, {}

    # 预约相关（仅创建预约归 m3；查询/取消归 m4，签到已在上面处理）
    if path.rstrip("/") == "/api/reservations" and method == "POST":
        session = _session_student(cookie_header)
        result = m3.handle_request(
            method,
            path,
            body=body,
            data_dir=data_dir,
            now=now_dt,
            session=session,
        )
        if isinstance(result, tuple):
            status, payload = result[0], result[1]
            headers = result[2] if len(result) > 2 else {}
            return status, payload, _normalize_headers(headers)
        return 200, result, {}

    # 其他（m4）
    session = _session_student(cookie_header)
    student_id = session.get("studentId") if session else None
    result = m4.handle_request(
        method,
        path,
        query=query,
        body=body,
        student_id=student_id,
        data_dir=data_dir,
        now=now_iso,
    )
    if isinstance(result, tuple):
        status, payload = result[0], result[1]
        headers = result[2] if len(result) > 2 else {}
        return status, payload, _normalize_headers(headers)
    return 200, result, {}


class _RequestHandler(BaseHTTPRequestHandler):
    server_version = "ClassroomReservation/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.debug("%s - %s", self.address_string(), format % args)

    def _read_body(self) -> dict | None:
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return None
        try:
            length = int(length_header)
        except ValueError:
            return None
        if length <= 0:
            return None
        raw = self.rfile.read(length)
        if not raw:
            return None
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def _handle(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path or "/"
        query = parse_qs(parsed.query, keep_blank_values=True)
        body = self._read_body() if method in ("POST", "PUT", "PATCH") else None
        cookie_header = self.headers.get("Cookie")
        data_dir = getattr(self.server, "data_dir", DEFAULT_DATA_DIR)

        try:
            status, payload, headers = _dispatch(
                method, path, query, body, cookie_header, data_dir
            )
        except Exception:  # noqa: BLE001
            logger.exception("Unhandled error for %s %s", method, path)
            status, payload, headers = 500, {"error": "internal_error"}, {}

        if payload is None:
            payload_bytes = b""
        elif isinstance(payload, (bytes, bytearray)):
            payload_bytes = bytes(payload)
        else:
            payload_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        self.send_response(status)
        has_content_type = any(k.lower() == "content-type" for k in headers)
        if not has_content_type and payload_bytes:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        for key, value in headers.items():
            if key.lower() == "content-length":
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(payload_bytes)))
        self.end_headers()
        if payload_bytes and method != "HEAD":
            self.wfile.write(payload_bytes)

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("HEAD")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._handle("OPTIONS")


class _AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], data_dir: str) -> None:
        self.data_dir = data_dir
        super().__init__(server_address, _RequestHandler)


def create_app(data_dir: str | None = None) -> _AppServer:
    """创建并返回绑定到 127.0.0.1:18765 的应用服务器实例。"""
    resolved_dir = data_dir or DEFAULT_DATA_DIR
    os.makedirs(resolved_dir, exist_ok=True)
    # 确保默认会话存储可用
    get_default_session_store()
    server = _AppServer((HOST, PORT), resolved_dir)
    return server


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    server = create_app()
    logger.info("Serving on http://%s:%s (data_dir=%s)", HOST, PORT, server.data_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()