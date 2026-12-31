"""校园二手商品竞价交易平台 —— 应用装配与运行入口。

唯一启动入口 ``src.app:create_app``，启动命令 ``python -m src.app``，
监听端口 3000。仅使用 Python 标准库（wsgiref），不引入第三方依赖：

- 页面路由由 :mod:`src.m9.service` 服务端渲染；
- 同源 JSON 读接口由 ``src.m9.service.handle_api_request`` 处理；
- 业务写接口分发到 ``src.api.{m1,m2,m3,m7,m8}``。
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qsl
from wsgiref.simple_server import make_server, WSGIRequestHandler

from . import APP_HOST, APP_PORT, DATA_FILE
from .m9 import service as m9
from .api import m1 as api_m1
from .api import m2 as api_m2
from .api import m3 as api_m3
from .api import m7 as api_m7
from .api import m8 as api_m8


_STATUS_TEXT = {
    200: "200 OK", 201: "201 Created", 204: "204 No Content",
    301: "301 Moved Permanently", 302: "302 Found",
    400: "400 Bad Request", 401: "401 Unauthorized", 403: "403 Forbidden",
    404: "404 Not Found", 405: "405 Method Not Allowed", 409: "409 Conflict",
    422: "422 Unprocessable Entity", 500: "500 Internal Server Error",
}

_JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}
_HTML_HEADERS = {"Content-Type": "text/html; charset=utf-8"}

# m9 前端渲染期望 Unix 时间戳（int），而 M1~M8 持久化层使用 ISO 时间字符串，
# 这里仅在 m9 的数据视图层做规范化，不改动磁盘上的原始 db.json。
_TIME_KEYS = {"endTime", "createdAt", "updatedAt", "paidAt", "resolvedAt",
              "expiresAt", "startedAt", "finishedAt", "closedAt", "deletedAt"}


def _parse_query(query: str) -> Dict[str, str]:
    """把 QUERY_STRING 解析成单值 str 字典，供 m2/m3/m7/m8 的 query 参数使用。"""
    result: Dict[str, str] = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        result.setdefault(key, value)
    return result


def _iso_to_ts(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    s = value.strip()
    if not s:
        return value
    if s.isdigit():
        return int(s)
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, TypeError):
        return value


def _normalize_times(data: Any) -> Any:
    if isinstance(data, dict):
        return {k: (_iso_to_ts(v) if k in _TIME_KEYS else _normalize_times(v))
                for k, v in data.items()}
    if isinstance(data, list):
        return [_normalize_times(x) for x in data]
    return data


class CampusAuctionApp:
    """WSGI 应用：会话管理 + 页面路由 + JSON 接口 + 业务写接口。"""

    def __init__(self, data_dir: Optional[str] = None) -> None:
        self.data_dir = data_dir or os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data")
        os.makedirs(self.data_dir, exist_ok=True)
        self.data_file = os.path.join(self.data_dir, "db.json")
        # 隔离数据目录首次启动时写入默认账号（student1 / admin），
        # 否则空目录下登录必然失败（INVALID_CREDENTIALS）。
        self._seed_default_users()
        self.store = m9.build_store(self)

    # ------------------------------------------------------------------ #
    # 默认账号种子数据
    # ------------------------------------------------------------------ #
    _DEFAULT_USERS = (
        {
            "id": "u_admin",
            "username": "admin",
            "password": "adminpass",
            "name": "平台管理员",
            "role": "ADMIN",
            "studentNo": None,
            "createdAt": "2025-01-01T00:00:00.000Z",
        },
        {
            "id": "u_student1",
            "username": "student1",
            "password": "student1pass",
            "name": "学生一号",
            "role": "STUDENT",
            "studentNo": "2021010101",
            "createdAt": "2025-01-01T00:00:00.000Z",
        },
        {
            "id": "u_student2",
            "username": "student2",
            "password": "student2pass",
            "name": "学生二号",
            "role": "STUDENT",
            "studentNo": "2021010102",
            "createdAt": "2025-01-01T00:00:00.000Z",
        },
    )

    def _seed_default_users(self) -> None:
        """确保数据文件存在且包含默认账号；已有数据不做任何改动。"""
        path = os.path.join(self.data_dir, "db.json")
        data: Dict[str, Any] = {}
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
        users = data.get("users")
        if not isinstance(users, list):
            users = []
        existing = {str(u.get("username")) for u in users if isinstance(u, dict)}
        changed = not os.path.exists(path)
        for user in self._DEFAULT_USERS:
            if user["username"] not in existing:
                users.append(dict(user))
                changed = True
        if not changed:
            return
        data["users"] = users
        for key in ("sessions", "items", "bids", "extensions", "orders",
                    "reviews", "disputes", "audits", "auctionScans"):
            data.setdefault(key, [])
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except OSError:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    # ------------------------------------------------------------------ #
    # 数据层（供 m9._Store 读取）
    # ------------------------------------------------------------------ #
    def load_db(self) -> Dict[str, Any]:
        path = os.path.join(self.data_dir, "db.json")
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return _normalize_times(data) if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def current_user(self, session: Any) -> Optional[Dict[str, Any]]:
        if isinstance(session, dict):
            return session.get("user")
        return None

    # ------------------------------------------------------------------ #
    # 会话
    # ------------------------------------------------------------------ #
    def _session_id(self, environ: Dict[str, Any]) -> Optional[str]:
        for part in (environ.get("HTTP_COOKIE") or "").split(";"):
            key, _, value = part.partition("=")
            if key.strip() == "session_id":
                return value.strip() or None
        return None

    def _current_user(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        if not session_id:
            return None
        status, body = api_m1.me(session_id=session_id, data_dir=self.data_dir)
        if status != 200 or not isinstance(body, dict):
            return None
        user = body.get("user")
        return dict(user) if isinstance(user, dict) else None

    # ------------------------------------------------------------------ #
    # 业务写接口分发（POST / PATCH），返回 (status, body_dict) 或 None
    # ------------------------------------------------------------------ #
    def _write_api(self, method: str, clean: str, body: Dict[str, Any],
                   session_id: Optional[str], user: Optional[Dict[str, Any]]
                   ) -> Optional[Tuple[int, Dict[str, Any]]]:
        session = {"id": user.get("id"), "role": user.get("role")} if user else None

        # 身份认证
        if method == "POST" and clean == "/api/auth/login":
            return api_m1.login(payload=body, data_dir=self.data_dir)
        if method == "POST" and clean == "/api/auth/logout":
            return api_m1.logout(session_id=session_id, data_dir=self.data_dir)

        # 商品发布与审核（M2）
        if method == "POST" and clean == "/api/items":
            return api_m2.handle_request(method, clean, body, session, self.data_dir)
        if method == "POST" and re.match(r"^/api/admin/items/[^/]+/(approve|reject)$", clean):
            return api_m2.handle_request(method, clean, body, session, self.data_dir)

        # 出价（M3 写入口，由 M1 聚合层承接）
        m_bid = re.match(r"^/api/items/([^/]+)/bids$", clean)
        if method == "POST" and m_bid:
            return api_m1.create_bid(item_id=m_bid.group(1), payload=body,
                                     session_id=session_id, data_dir=self.data_dir)

        # 订单与支付（M4 写入口）
        if method == "POST" and clean == "/api/orders":
            return api_m1.create_order(payload=body, session_id=session_id,
                                       data_dir=self.data_dir)
        m_pay = re.match(r"^/api/orders/([^/]+)/pay$", clean)
        if method == "POST" and m_pay:
            return api_m1.pay_order(order_id=m_pay.group(1), session_id=session_id,
                                    data_dir=self.data_dir)

        # 评价与争议（M6/M7）
        if method == "POST" and re.match(r"^/api/orders/[^/]+/reviews$", clean):
            return api_m7.handle_request(method, clean, body, session, self.data_dir)
        if method == "POST" and re.match(r"^/api/orders/[^/]+/disputes$", clean):
            return api_m7.handle_request(method, clean, body, session, self.data_dir)
        if method == "POST" and re.match(r"^/api/admin/disputes/[^/]+/resolve$", clean):
            return api_m7.handle_request(method, clean, body, session, self.data_dir)

        # 到期扫描（M5 写入口）
        if method == "POST" and clean == "/api/admin/auctions/scan":
            return api_m1.scan_auctions(session_id=session_id, data_dir=self.data_dir)

        return None

    # ------------------------------------------------------------------ #
    # 读接口分发（GET），m9 覆盖不到的再落到专用模块
    # ------------------------------------------------------------------ #
    def _read_api(self, method: str, clean: str, query: str,
                  user: Optional[Dict[str, Any]]
                  ) -> Optional[Tuple[int, Dict[str, Any]]]:
        session = {"id": user.get("id"), "role": user.get("role")} if user else None

        # M3：商品列表 / 详情 / 出价记录 / 延时记录 / 订单详情（完整字段 + 参数校验）
        if method == "GET" and clean == "/api/items":
            return api_m3.handle_request(method, clean, _parse_query(query),
                                         None, session, self.data_dir)
        if method == "GET" and re.match(r"^/api/items/[^/]+$", clean):
            return api_m3.handle_request(method, clean, None, None, session, self.data_dir)
        if method == "GET" and re.match(r"^/api/items/[^/]+/bids$", clean):
            return api_m3.handle_request(method, clean, None, None, session, self.data_dir)
        if method == "GET" and re.match(r"^/api/items/[^/]+/extensions$", clean):
            return api_m3.handle_request(method, clean, None, None, session, self.data_dir)
        if method == "GET" and re.match(r"^/api/orders/[^/]+$", clean):
            return api_m3.handle_request(method, clean, None, None, session, self.data_dir)

        # M2：管理员审核队列
        if method == "GET" and clean == "/api/admin/items":
            return api_m2.handle_request(method, clean, _parse_query(query),
                                         session, self.data_dir)

        # M8：统计 / 审计
        if method == "GET" and clean == "/api/admin/stats":
            return api_m8.handle_request(method, clean, None, session, self.data_dir)
        if method == "GET" and clean == "/api/admin/audits":
            return api_m8.handle_request(method, clean, None, session, self.data_dir)

        # M7：争议列表 / 详情
        if method == "GET" and clean == "/api/admin/disputes":
            return api_m7.handle_request(method, clean, None, session, self.data_dir)
        if method == "GET" and re.match(r"^/api/admin/disputes/[^/]+$", clean):
            return api_m7.handle_request(method, clean, None, session, self.data_dir)

        return None

    # ------------------------------------------------------------------ #
    # WSGI 入口
    # ------------------------------------------------------------------ #
    def __call__(self, environ: Dict[str, Any], start_response) -> Any:
        method = (environ.get("REQUEST_METHOD") or "GET").upper()
        raw_path = environ.get("PATH_INFO") or "/"
        query = environ.get("QUERY_STRING") or ""
        path = raw_path + ("?" + query if query else "")
        clean = raw_path.rstrip("/") or "/"

        session_id = self._session_id(environ)
        user = self._current_user(session_id)
        session = {"user": user} if user else None

        # 登录成功后写入会话 cookie
        set_cookie = None
        if method == "POST" and clean == "/api/auth/login":
            try:
                length = int(environ.get("CONTENT_LENGTH") or 0)
                body = json.loads(environ["wsgi.input"].read(length)) if length else {}
            except Exception:
                body = {}
            status, payload = api_m1.login(payload=body, data_dir=self.data_dir)
            headers = dict(_JSON_HEADERS)
            if status == 200 and isinstance(payload, dict) and payload.get("sessionId"):
                set_cookie = ("session_id", str(payload["sessionId"]), "Path=/; HttpOnly")
            return self._respond(start_response, status, headers, payload, set_cookie)

        # 健康探针（真实服务端到端测试依赖）
        if method == "GET" and clean == "/health":
            return self._respond(start_response, 200, dict(_JSON_HEADERS), {"status": "ok"})

        if clean.startswith("/api/"):
            body: Dict[str, Any] = {}
            if method in ("POST", "PUT", "PATCH"):
                try:
                    length = int(environ.get("CONTENT_LENGTH") or 0)
                    raw = environ["wsgi.input"].read(length) if length else b""
                    body = json.loads(raw) if raw else {}
                except Exception:
                    body = {}

            # 写接口
            result = self._write_api(method, clean, body, session_id, user)
            if result is not None:
                return self._respond(start_response, result[0], dict(_JSON_HEADERS), result[1], set_cookie)

            # 读接口：优先完整字段的模块接口（m2/m3/m7/m8）
            result = self._read_api(method, clean, query, user)
            if result is not None:
                return self._respond(start_response, result[0], dict(_JSON_HEADERS), result[1], set_cookie)

            # m9 前端同源适配兜底（/api/me、/api/student/items、/api/orders 等精简视图）
            status, headers, payload = m9.handle_api_request(method, path, self.store, user, body)
            return self._respond(start_response, status, headers, payload, set_cookie)

        # 页面路由
        try:
            status, headers, html = m9.handle_page_request(path, self.store, user)
        except Exception as exc:  # 渲染异常不应让服务崩溃，返回可读错误页
            html = ("<!DOCTYPE html><html><head><meta charset='utf-8'>"
                    "<title>服务器错误</title></head><body><h1>500 服务器内部错误</h1>"
                    "<p>页面渲染失败：%s</p></body></html>"
                    % str(exc).replace("<", "&lt;").replace(">", "&gt;"))
            status, headers = 500, dict(_HTML_HEADERS)
        return self._respond(start_response, status, headers, html, set_cookie)

    # ------------------------------------------------------------------ #
    def _respond(self, start_response, status: int, headers: Dict[str, str],
                 payload: Any, set_cookie: Optional[Tuple[str, str, str]] = None) -> Any:
        status_line = _STATUS_TEXT.get(status, "%d Unknown" % status)
        header_list = list(headers.items())
        if set_cookie:
            header_list.append(("Set-Cookie", "%s=%s; %s" % set_cookie))
        start_response(status_line, header_list)
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False)
        elif payload is None:
            payload = ""
        if not isinstance(payload, str):
            payload = str(payload)
        return [payload.encode("utf-8")]


def create_app(data_dir: Optional[str] = None) -> CampusAuctionApp:
    """应用工厂：返回 WSGI 应用实例。"""
    return CampusAuctionApp(data_dir=data_dir)


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


def main() -> None:
    """启动内置 WSGI 服务器，监听 APP_HOST:APP_PORT。"""
    app = create_app()
    server = make_server(APP_HOST, APP_PORT, app, handler_class=_QuietHandler)
    print("校园二手商品竞价交易平台已启动：http://%s:%d" % (APP_HOST, APP_PORT))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
