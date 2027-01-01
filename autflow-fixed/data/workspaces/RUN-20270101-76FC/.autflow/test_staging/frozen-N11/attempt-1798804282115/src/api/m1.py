"""M1「租户、账号与鉴权」接口层。

暴露 handle_request(method, path, headers, body, data_dir, now) -> (status, headers, body)，
所有业务动作委托给 src.m1.service，本层只做路由、请求校验与统一返回体。
"""

from __future__ import annotations

import json
import os
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import unquote

from src.m1 import service as _svc

SESSION_COOKIE = "session_id"
JSON_CONTENT_TYPE = "application/json; charset=utf-8"
_SENSITIVE_KEYS = ("password", "password_hash", "hashed_password", "salt", "secret")
_DEFAULT_CODES = {
    400: "VALIDATION_ERROR",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
}


class _Problem(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _json_response(status: int, payload: Any, extra_headers: dict | None = None):
    headers = {"Content-Type": JSON_CONTENT_TYPE}
    if extra_headers:
        headers.update(extra_headers)
    return status, headers, payload


def _error_response(status: int, code: str, message: str):
    return _json_response(status, {"error": {"code": code, "message": message}})


def _as_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)
    if value is None:
        return {}
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return dict(to_dict())
    if hasattr(value, "__dict__"):
        return {k: v for k, v in vars(value).items() if not k.startswith("_")}
    return {"result": value}


def _sanitize(item: Any) -> Any:
    if isinstance(item, dict):
        return {k: v for k, v in item.items() if k not in _SENSITIVE_KEYS}
    return item


def _items_payload(result: Any) -> dict:
    if isinstance(result, list):
        return {"items": list(result)}
    if isinstance(result, dict):
        for key in ("items", "users", "tenants", "results"):
            value = result.get(key)
            if isinstance(value, list):
                payload = dict(result)
                payload["items"] = list(value)
                payload.pop("users", None)
                payload.pop("tenants", None)
                payload.pop("results", None)
                return payload
        return dict(result) if "items" in result else {"items": []}
    return {"items": []}


def _header(headers: dict, name: str) -> str:
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            if isinstance(value, (list, tuple)):
                return ",".join(str(v) for v in value)
            return str(value)
    return ""


def _session_id(headers: dict) -> str | None:
    raw = _header(headers, "cookie")
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:
        return None
    morsel = jar.get(SESSION_COOKIE)
    if morsel is None:
        return None
    value = (morsel.value or "").strip()
    return value or None


def _segments(path: str) -> list[str]:
    clean = str(path or "").split("?", 1)[0].split("#", 1)[0]
    return [unquote(part) for part in clean.strip("/").split("/") if part != ""]


def _require_body(body: Any) -> dict:
    if body is None:
        raise _Problem(400, "VALIDATION_ERROR", "request body is required")
    if isinstance(body, (bytes, bytearray)):
        try:
            body = json.loads(body.decode("utf-8"))
        except Exception:
            raise _Problem(400, "VALIDATION_ERROR", "invalid json body")
    elif isinstance(body, str):
        text = body.strip()
        if not text:
            raise _Problem(400, "VALIDATION_ERROR", "request body is required")
        try:
            body = json.loads(text)
        except Exception:
            raise _Problem(400, "VALIDATION_ERROR", "invalid json body")
    if not isinstance(body, dict):
        raise _Problem(400, "VALIDATION_ERROR", "request body must be a json object")
    return body


def _text(data: dict, field: str, required: bool = True, default: str | None = None) -> str | None:
    value = data.get(field, default)
    if value is None:
        if required:
            raise _Problem(400, "VALIDATION_ERROR", f"{field} is required")
        return default
    if not isinstance(value, str):
        raise _Problem(400, "VALIDATION_ERROR", f"{field} must be a string")
    if required and not value.strip():
        raise _Problem(400, "VALIDATION_ERROR", f"{field} is required")
    return value


def _require_actor(headers: dict, data_dir: str | None, now: str | None) -> dict:
    session_id = _session_id(headers)
    if not session_id:
        raise _Problem(401, "UNAUTHENTICATED", "authentication required")
    actor = _svc.resolve_actor(session_id, data_dir=data_dir, now=now)
    if not actor:
        raise _Problem(401, "UNAUTHENTICATED", "authentication required")
    actor = _as_dict(actor)
    if not actor:
        raise _Problem(401, "UNAUTHENTICATED", "authentication required")
    if "id" not in actor and "user_id" in actor:
        actor["id"] = actor["user_id"]
    if "user_id" not in actor and "id" in actor:
        actor["user_id"] = actor["id"]
    return actor


def _data_path(data_dir: str | None, filename: str) -> str:
    base = data_dir or os.environ.get("DATA_DIR") or "data"
    return os.path.join(base, filename)


def _load_tickets(data_dir: str | None) -> list:
    try:
        with open(_data_path(data_dir, "tickets.json"), "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except Exception:
        return []
    if isinstance(raw, dict):
        raw = raw.get("items") or raw.get("tickets") or []
    return raw if isinstance(raw, list) else []


def _tenant_with_ticket_count(item: Any, data_dir: str | None, tickets: list) -> Any:
    item = _sanitize(item)
    if not isinstance(item, dict):
        return item
    if "ticket_count" in item:
        return item
    tenant_id = item.get("id") or item.get("tenant_id")
    count = sum(
        1 for ticket in tickets if isinstance(ticket, dict) and ticket.get("tenant_id") == tenant_id
    )
    item["ticket_count"] = count
    return item


def _login(body: Any, data_dir: str | None, now: str | None):
    data = _require_body(body)
    tenant_id = data.get("tenant_id")
    if tenant_id is None:
        tenant_id = ""
    if not isinstance(tenant_id, str):
        raise _Problem(400, "VALIDATION_ERROR", "tenant_id must be a string")
    username = _text(data, "username", required=True)
    password = _text(data, "password", required=True)
    result = _as_dict(_svc.login_user(tenant_id, username, password, data_dir=data_dir, now=now))
    session_id = result.get("session_id")
    if not session_id:
        actor = result.get("actor") if isinstance(result.get("actor"), dict) else {}
        session_id = result.get("session_id") or actor.get("session_id") or result.get("id")
    if not session_id:
        raise _Problem(401, "UNAUTHENTICATED", "invalid credentials")
    result["session_id"] = session_id
    cookie = f"{SESSION_COOKIE}={session_id}; Path=/; HttpOnly; SameSite=Lax"
    return _json_response(200, _sanitize(result), {"Set-Cookie": cookie})


def _me(headers: dict, data_dir: str | None, now: str | None):
    actor = _require_actor(headers, data_dir, now)
    return _json_response(200, _sanitize(actor))


def _list_tenants(headers: dict, data_dir: str | None, now: str | None):
    actor = _require_actor(headers, data_dir, now)
    payload = _items_payload(_svc.list_tenants(actor, data_dir=data_dir, now=now))
    tickets = _load_tickets(data_dir)
    payload["items"] = [_tenant_with_ticket_count(item, data_dir, tickets) for item in payload["items"]]
    return _json_response(200, payload)


def _create_tenant(body: Any, headers: dict, data_dir: str | None, now: str | None):
    actor = _require_actor(headers, data_dir, now)
    data = _require_body(body)
    name = _text(data, "name", required=True)
    tenant_id = _text(data, "tenant_id", required=False, default=None)
    if tenant_id is not None and not tenant_id.strip():
        tenant_id = None
    result = _svc.create_tenant(actor, name, tenant_id=tenant_id, data_dir=data_dir, now=now)
    return _json_response(201, _sanitize(_as_dict(result)))


def _list_tenant_users(tenant_id: str, headers: dict, data_dir: str | None, now: str | None):
    actor = _require_actor(headers, data_dir, now)
    payload = _items_payload(
        _svc.list_tenant_users(actor, tenant_id, data_dir=data_dir, now=now)
    )
    payload["items"] = [_sanitize(item) for item in payload["items"]]
    return _json_response(200, payload)


def _create_tenant_user(tenant_id: str, body: Any, headers: dict, data_dir: str | None, now: str | None):
    actor = _require_actor(headers, data_dir, now)
    data = _require_body(body)
    username = _text(data, "username", required=True)
    password = _text(data, "password", required=True)
    role = _text(data, "role", required=False, default="employee") or "employee"
    result = _svc.create_tenant_user(
        actor, tenant_id, username, password, role=role, data_dir=data_dir, now=now
    )
    return _json_response(201, _sanitize(_as_dict(result)))


def _list_platform_users(headers: dict, data_dir: str | None, now: str | None):
    actor = _require_actor(headers, data_dir, now)
    payload = _items_payload(_svc.list_platform_users(actor, data_dir=data_dir, now=now))
    payload["items"] = [_sanitize(item) for item in payload["items"]]
    return _json_response(200, payload)


def _create_platform_user(body: Any, headers: dict, data_dir: str | None, now: str | None):
    actor = _require_actor(headers, data_dir, now)
    data = _require_body(body)
    username = _text(data, "username", required=True)
    password = _text(data, "password", required=True)
    role = _text(data, "role", required=False, default="platform_admin") or "platform_admin"
    result = _svc.create_platform_user(
        actor, username, password, role=role, data_dir=data_dir, now=now
    )
    return _json_response(201, _sanitize(_as_dict(result)))


def _dispatch(method: str, path: str, headers: dict, body: Any, data_dir: str | None, now: str | None):
    segments = _segments(path)
    if not segments or segments[0] != "api":
        raise _Problem(404, "NOT_FOUND", "resource not found")
    rest = segments[1:]

    if rest == ["auth", "login"]:
        if method != "POST":
            raise _Problem(405, "METHOD_NOT_ALLOWED", "method not allowed")
        return _login(body, data_dir, now)

    if rest == ["auth", "me"]:
        if method != "GET":
            raise _Problem(405, "METHOD_NOT_ALLOWED", "method not allowed")
        return _me(headers, data_dir, now)

    if rest == ["tenants"]:
        if method == "GET":
            return _list_tenants(headers, data_dir, now)
        if method == "POST":
            return _create_tenant(body, headers, data_dir, now)
        raise _Problem(405, "METHOD_NOT_ALLOWED", "method not allowed")

    if len(rest) == 3 and rest[0] == "tenants" and rest[2] == "users":
        tenant_id = rest[1]
        if method == "GET":
            return _list_tenant_users(tenant_id, headers, data_dir, now)
        if method == "POST":
            return _create_tenant_user(tenant_id, body, headers, data_dir, now)
        raise _Problem(405, "METHOD_NOT_ALLOWED", "method not allowed")

    if rest == ["platform", "users"]:
        if method == "GET":
            return _list_platform_users(headers, data_dir, now)
        if method == "POST":
            return _create_platform_user(body, headers, data_dir, now)
        raise _Problem(405, "METHOD_NOT_ALLOWED", "method not allowed")

    raise _Problem(404, "NOT_FOUND", "resource not found")


def handle_request(
    method: str,
    path: str,
    headers: dict,
    body: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict, dict]:
    """统一入口：返回 (status, headers, payload)。"""
    verb = str(method or "").upper()
    raw_path = str(path or "")
    request_headers = headers if isinstance(headers, dict) else {}
    try:
        return _dispatch(verb, raw_path, request_headers, body, data_dir, now)
    except Exception as exc:  # noqa: BLE001 - 统一错误外壳
        status = getattr(exc, "status", None)
        code = getattr(exc, "code", None)
        message = getattr(exc, "message", None)
        if isinstance(status, int):
            final_code = code if isinstance(code, str) and code else _DEFAULT_CODES.get(status, "ERROR")
            final_message = message if isinstance(message, str) and message else final_code
            return _error_response(status, final_code, final_message)
        return _error_response(500, "INTERNAL_ERROR", "internal server error")
