"""M2 商品发布与审核：HTTP 接口分发层（不启动应用服务）。

按 docs/design-m2.md 的 endpoints 把请求路由到 src.m2.service 的公开函数，
并把业务异常映射为冻结契约约定的 HTTP 状态码与错误体。
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs

try:
    from ..m2.models import (
        ConflictError,
        ForbiddenError,
        NotFoundError,
        ValidationError,
    )
    from ..m2.service import (
        approve_item,
        create_item,
        get_item,
        list_admin_items,
        list_items,
        reject_item,
    )
except ImportError:  # 以独立模块方式加载（无父包）时的回退
    from src.m2.models import (
        ConflictError,
        ForbiddenError,
        NotFoundError,
        ValidationError,
    )
    from src.m2.service import (
        approve_item,
        create_item,
        get_item,
        list_admin_items,
        list_items,
        reject_item,
    )


class UnauthorizedError(Exception):
    """未登录访问受保护接口，对应 HTTP 401。"""

    def __init__(self, message: str = "未登录") -> None:
        super().__init__(message)
        self.message = message


def _error_body(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


def _session_ids(session: dict | None) -> tuple[str | None, str | None]:
    if not isinstance(session, dict):
        return None, None
    user_id = session.get("id") or session.get("userId") or session.get("uid")
    user_role = (session.get("role") or "").upper()
    return user_id, user_role


def _require_login(user_id: str | None) -> None:
    if not user_id:
        raise UnauthorizedError("未登录")


def _require_admin(user_id: str | None, user_role: str | None) -> None:
    _require_login(user_id)
    if user_role != "ADMIN":
        raise ForbiddenError("仅管理员可执行该操作")


def _require_student(user_id: str | None, user_role: str | None) -> None:
    _require_login(user_id)
    if user_role == "ADMIN":
        raise ForbiddenError("管理员不能参与买卖")


def _first(query: dict, key: str, default=None):
    value = query.get(key, default)
    if isinstance(value, (list, tuple)):
        return value[0] if value else default
    return value


def handle_request(method: str, path: str, body: dict | None = None,
                   session: dict | None = None, data_dir: str | None = None,
                   now: str | None = None) -> tuple[int, dict]:
    """按 method + path 分发到服务层，返回 (status_code, body_dict)。"""
    method = (method or "GET").upper()
    path = path or "/"
    body = dict(body or {})
    query: dict = {}

    # 兼容 query 直接拼在 path 上的调用方式：/api/items?status=ALL&page=1
    if "?" in path:
        path, qs = path.split("?", 1)
        for key, values in parse_qs(qs).items():
            if values:
                query[key] = values[0] if len(values) == 1 else values

    user_id, user_role = _session_ids(session)

    try:
        if method == "POST" and path == "/api/items":
            _require_student(user_id, user_role)
            return 201, create_item(owner_id=user_id, payload=body,
                                    data_dir=data_dir, now=now)

        if method == "GET" and path == "/api/items":
            _require_login(user_id)
            return 200, list_items(
                status=_first(query, "status"),
                page=_first(query, "page", 1),
                page_size=_first(query, "pageSize", 50),
                viewer_id=user_id,
                viewer_role=user_role,
                data_dir=data_dir,
            )

        m = re.match(r"^/api/items/([^/]+)$", path)
        if method == "GET" and m:
            _require_login(user_id)
            return 200, get_item(item_id=m.group(1), viewer_id=user_id,
                                 viewer_role=user_role, data_dir=data_dir)

        if method == "GET" and path == "/api/admin/items":
            _require_admin(user_id, user_role)
            return 200, list_admin_items(
                status=_first(query, "status"),
                page=_first(query, "page", 1),
                page_size=_first(query, "pageSize", 50),
                data_dir=data_dir,
            )

        m = re.match(r"^/api/admin/items/([^/]+)/approve$", path)
        if method == "POST" and m:
            _require_admin(user_id, user_role)
            return 200, approve_item(item_id=m.group(1), admin_id=user_id,
                                     data_dir=data_dir, now=now)

        m = re.match(r"^/api/admin/items/([^/]+)/reject$", path)
        if method == "POST" and m:
            _require_admin(user_id, user_role)
            return 200, reject_item(item_id=m.group(1), admin_id=user_id,
                                    reason=body.get("reason"),
                                    data_dir=data_dir, now=now)

        return 404, _error_body("NOT_FOUND", "接口不存在")

    except UnauthorizedError as exc:
        return 401, _error_body("UNAUTHORIZED", getattr(exc, "message", str(exc)))
    except ValidationError as exc:
        return 400, _error_body("VALIDATION_ERROR", getattr(exc, "message", str(exc)))
    except ForbiddenError as exc:
        return 403, _error_body("FORBIDDEN", getattr(exc, "message", str(exc)))
    except NotFoundError as exc:
        return 404, _error_body("NOT_FOUND", getattr(exc, "message", str(exc)))
    except ConflictError as exc:
        return 409, _error_body("CONFLICT", getattr(exc, "message", str(exc)))
