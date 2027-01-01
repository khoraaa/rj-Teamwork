"""平台基础数据、账号与对象级隔离的 HTTP 分发入口。

唯一入口为 handle_request(method, path, headers, body, data_dir, now)，
返回 (status_code, body_dict)。业务逻辑全部委托给 src.m1.service 的公开函数，
错误统一由 M1Error 转换为 {"code": ..., "message": ...}。
"""
from __future__ import annotations




from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from src.m1.models import (
    ERROR_CODE_NOT_FOUND,
    ERROR_CODE_UNAUTHORIZED,
    M1Error,
    not_found_error,
    unauthorized_error,
)
from src.m1.service import (
    authenticate,
    create_account,
    create_owner,
    create_session,
    create_sku,
    create_warehouse,
    get_warehouse,
    list_accounts,
    list_owners,
    list_skus,
    list_warehouses,
)

# ---------------------------------------------------------------------------
# 路由常量
# ---------------------------------------------------------------------------

PREFIX = "/api"

SEG_SESSION = "session"
SEG_WAREHOUSES = "warehouses"
SEG_OWNERS = "owners"
SEG_SKUS = "skus"
SEG_ACCOUNTS = "accounts"


# ---------------------------------------------------------------------------
# 请求解析辅助
# ---------------------------------------------------------------------------


def _normalize_headers(headers: Optional[dict[str, Any]]) -> dict[str, str]:
    result: dict[str, str] = {}
    if not headers:
        return result
    for key, value in headers.items():
        if key is None:
            continue
        result[str(key).strip().lower()] = "" if value is None else str(value)
    return result


def _extract_token(headers: dict[str, str]) -> str:
    raw = headers.get("authorization", "")
    if not raw:
        return ""
    text = raw.strip()
    if not text:
        return ""
    parts = text.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    if len(parts) == 1 and parts[0].lower() != "bearer":
        return parts[0].strip()
    return ""


def _require_token(headers: dict[str, str]) -> str:
    token = _extract_token(headers)
    if not token:
        raise unauthorized_error("缺少或无效的会话令牌")
    return token


def _split_path(path: str) -> tuple[list[str], dict[str, list[str]]]:
    raw = path or ""
    parsed = urlsplit(raw)
    segments = [unquote(seg) for seg in parsed.path.split("/") if seg]
    query = parse_qs(parsed.query, keep_blank_values=True)
    return segments, query


def _query_value(query: dict[str, list[str]], name: str, default: Any = None) -> Any:
    values = query.get(name)
    if not values:
        return default
    return values[0]


def _query_int(query: dict[str, list[str]], name: str, default: int) -> int:
    raw = _query_value(query, name)
    if raw is None:
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _normalize_body(body: Optional[dict[str, Any]]) -> dict[str, Any]:
    if body is None:
        return {}
    if isinstance(body, dict):
        return body
    raise M1Error("VALIDATION_ERROR", "请求体必须为 JSON 对象", 400)


# ---------------------------------------------------------------------------
# 路由处理
# ---------------------------------------------------------------------------


def _handle_session(method: str, body: dict[str, Any], data_dir: Optional[str], now: Optional[str]) -> tuple[int, dict[str, Any]]:
    if method != "POST":
        raise not_found_error("接口不存在")
    username = body.get("username")
    password = body.get("password")
    if not isinstance(username, str) or not username.strip():
        raise M1Error("VALIDATION_ERROR", "username 不能为空", 400)
    if not isinstance(password, str) or not password:
        raise M1Error("VALIDATION_ERROR", "password 不能为空", 400)
    result = create_session(username.strip(), password, data_dir=data_dir, now=now)
    return 200, result


def _handle_warehouses(
    method: str,
    segments: list[str],
    query: dict[str, list[str]],
    headers: dict[str, str],
    body: dict[str, Any],
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict[str, Any]]:
    if len(segments) == 2:
        if method == "GET":
            token = _require_token(headers)
            page = _query_int(query, "page", 1)
            page_size = _query_int(query, "pageSize", 20)
            result = list_warehouses(token, page=page, page_size=page_size, data_dir=data_dir)
            return 200, result
        if method == "POST":
            token = _require_token(headers)
            result = create_warehouse(token, body, data_dir=data_dir, now=now)
            return 201, result
        raise not_found_error("接口不存在")
    if len(segments) == 3:
        if method != "GET":
            raise not_found_error("接口不存在")
        token = _require_token(headers)
        result = get_warehouse(token, segments[2], data_dir=data_dir)
        return 200, result
    raise not_found_error("接口不存在")


def _handle_owners(
    method: str,
    segments: list[str],
    query: dict[str, list[str]],
    headers: dict[str, str],
    body: dict[str, Any],
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict[str, Any]]:
    if len(segments) == 2:
        if method == "GET":
            token = _require_token(headers)
            page = _query_int(query, "page", 1)
            page_size = _query_int(query, "pageSize", 20)
            result = list_owners(token, page=page, page_size=page_size, data_dir=data_dir)
            return 200, result
        if method == "POST":
            token = _require_token(headers)
            result = create_owner(token, body, data_dir=data_dir, now=now)
            return 201, result
        raise not_found_error("接口不存在")
    raise not_found_error("接口不存在")


def _handle_skus(
    method: str,
    segments: list[str],
    query: dict[str, list[str]],
    headers: dict[str, str],
    body: dict[str, Any],
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict[str, Any]]:
    if len(segments) == 2:
        if method == "GET":
            token = _require_token(headers)
            page = _query_int(query, "page", 1)
            page_size = _query_int(query, "pageSize", 20)
            result = list_skus(token, page=page, page_size=page_size, data_dir=data_dir)
            return 200, result
        if method == "POST":
            token = _require_token(headers)
            result = create_sku(token, body, data_dir=data_dir, now=now)
            return 201, result
        raise not_found_error("接口不存在")
    raise not_found_error("接口不存在")


def _handle_accounts(
    method: str,
    segments: list[str],
    query: dict[str, list[str]],
    headers: dict[str, str],
    body: dict[str, Any],
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict[str, Any]]:
    if len(segments) == 2:
        if method == "GET":
            token = _require_token(headers)
            page = _query_int(query, "page", 1)
            page_size = _query_int(query, "pageSize", 20)
            result = list_accounts(token, page=page, page_size=page_size, data_dir=data_dir)
            return 200, result
        if method == "POST":
            token = _require_token(headers)
            result = create_account(token, body, data_dir=data_dir, now=now)
            return 201, result
        raise not_found_error("接口不存在")
    raise not_found_error("接口不存在")


# ---------------------------------------------------------------------------
# 公开入口
# ---------------------------------------------------------------------------


def handle_request(
    method: str,
    path: str,
    headers: Optional[dict[str, str]] = None,
    body: Optional[dict[str, Any]] = None,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> tuple[int, dict[str, Any]]:
    """处理 M1 平台基础数据、账号与会话相关 HTTP 请求。"""
    try:
        verb = (method or "").strip().upper()
        segments, query = _split_path(path or "")
        normalized_headers = _normalize_headers(headers)

        if verb == "GET" and segments == ["api", "health"]:
            return 200, {"status": "ok"}

        if not segments or segments[0] != PREFIX.strip("/"):
            raise not_found_error("接口不存在")

        rest = segments[1:]
        if not rest:
            raise not_found_error("接口不存在")

        resource = rest[0]

        if resource == SEG_SESSION:
            if len(rest) != 1:
                raise not_found_error("接口不存在")
            payload = _normalize_body(body)
            return _handle_session(verb, payload, data_dir, now)

        if resource == SEG_WAREHOUSES:
            payload = _normalize_body(body) if verb == "POST" else {}
            return _handle_warehouses(verb, segments, query, normalized_headers, payload, data_dir, now)

        if resource == SEG_OWNERS:
            payload = _normalize_body(body) if verb == "POST" else {}
            return _handle_owners(verb, segments, query, normalized_headers, payload, data_dir, now)

        if resource == SEG_SKUS:
            payload = _normalize_body(body) if verb == "POST" else {}
            return _handle_skus(verb, segments, query, normalized_headers, payload, data_dir, now)

        if resource == SEG_ACCOUNTS:
            payload = _normalize_body(body) if verb == "POST" else {}
            return _handle_accounts(verb, segments, query, normalized_headers, payload, data_dir, now)

        raise not_found_error("接口不存在")

    except M1Error as exc:
        return exc.status, {"code": exc.code, "message": exc.message or "请求失败"}
    except Exception:  # pragma: no cover - 兜底，避免泄露内部细节
        return 500, {"code": "INTERNAL_ERROR", "message": "服务器内部错误"}
