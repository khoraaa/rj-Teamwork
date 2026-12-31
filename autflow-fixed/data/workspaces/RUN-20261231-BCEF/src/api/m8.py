"""M8 统计与审计：HTTP 接口分发层（不启动应用服务）。

按 src.m8.service 的 ROUTES 把请求路由到业务层公开入口，返回 (status_code, body_dict)。
接口层只调用设计 public_api 声明的公开入口 get_stats / list_audits。
"""
from __future__ import annotations

from urllib.parse import parse_qs

try:
    from ..m8.service import (
        BadRequestError,
        ForbiddenError,
        NotFoundError,
        ServiceError,
        UnauthorizedError,
        get_stats,
        list_audits,
    )
except ImportError:  # 允许以独立模块方式加载（无父包上下文）
    from src.m8.service import (
        BadRequestError,
        ForbiddenError,
        NotFoundError,
        ServiceError,
        UnauthorizedError,
        get_stats,
        list_audits,
    )


AUDITS_PATH = "/api/admin/audits"
STATS_PATH = "/api/admin/stats"

# 审计查询允许的筛选参数（与业务层 list_audits 的签名保持一致）
AUDIT_FILTER_KEYS = (
    "page",
    "pageSize",
    "action",
    "actorId",
    "actorRole",
    "targetType",
    "targetId",
)


def _actor(session: dict | None) -> dict | None:
    """把会话对象归一化为业务层 actor；无会话时返回 None（由业务层抛 401）。"""
    if not isinstance(session, dict):
        return None
    actor_id = session.get("userId") or session.get("id") or session.get("uid")
    role = session.get("role")
    if isinstance(role, str):
        role = role.strip().upper() or None
    if actor_id is None and role is None:
        return None
    return {"id": actor_id, "role": role}


def _require_session(session: dict | None) -> None:
    """无有效会话时直接返回 401，避免把空会话交给业务层。"""
    if _actor(session) is None:
        raise UnauthorizedError("未登录")


def _error(exc: ServiceError) -> tuple[int, dict]:
    return int(exc.status), {"error": {"code": exc.code, "message": exc.message}}


def _parse_query(path: str) -> tuple[str, dict]:
    """把 path 拆成 (纯路径, 查询参数字典)，空值参数保留为 None。"""
    if "?" not in path:
        return path, {}
    pure, qs = path.split("?", 1)
    query: dict = {}
    for key, values in parse_qs(qs, keep_blank_values=True).items():
        query[key] = values[0] if values else None
    return pure, query


def _audit_query(query: dict | None) -> dict:
    """只透传审计筛选参数，忽略未知参数，避免污染业务层校验。"""
    if not isinstance(query, dict):
        return {}
    picked: dict = {}
    for key in AUDIT_FILTER_KEYS:
        if key in query and query[key] is not None:
            picked[key] = query[key]
    return picked


def _normalize_path(path: str) -> str:
    pure = (path or "/").split("?", 1)[0]
    if len(pure) > 1 and pure.endswith("/"):
        pure = pure.rstrip("/") or "/"
    return pure


def _audit_kwargs(query: dict | None) -> dict:
    """把查询参数映射为 list_audits 的关键字参数（未提供的参数不传）。"""
    picked = _audit_query(query)
    mapping = {
        "page": "page",
        "pageSize": "page_size",
        "action": "action",
        "actorId": "actor_id",
        "actorRole": "actor_role",
        "targetType": "target_type",
        "targetId": "target_id",
    }
    kwargs: dict = {}
    for key, name in mapping.items():
        if key in picked:
            kwargs[name] = picked[key]
    return kwargs


def get_admin_audits(
    query: dict | None = None,
    session: dict | None = None,
    data_dir: str | None = None,
) -> tuple[int, dict]:
    """GET /api/admin/audits：管理员按时间倒序分页查询关键操作审计。"""
    actor = _actor(session)
    try:
        _require_session(session)
        payload = list_audits(actor, data_dir=data_dir, **_audit_kwargs(query))
        return 200, payload
    except ServiceError as exc:
        return _error(exc)


def get_admin_stats(
    query: dict | None = None,
    session: dict | None = None,
    data_dir: str | None = None,
) -> tuple[int, dict]:
    """GET /api/admin/stats：管理员查看平台统计概览。"""
    actor = _actor(session)
    try:
        _require_session(session)
        payload = get_stats(actor, data_dir=data_dir)
        return 200, payload
    except ServiceError as exc:
        return _error(exc)


def handle_request(
    method: str,
    path: str,
    body: dict | None = None,
    session: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """按 method + path 分发到统计 / 审计入口，返回 (status_code, body_dict)。"""
    method = (method or "GET").upper()
    path = path or "/"

    pure_path, query = _parse_query(path)
    pure_path = _normalize_path(pure_path)

    actor = _actor(session)
    try:
        if method == "GET" and pure_path == STATS_PATH:
            _require_session(session)
            return 200, get_stats(actor, data_dir=data_dir)
        if method == "GET" and pure_path == AUDITS_PATH:
            _require_session(session)
            return 200, list_audits(actor, data_dir=data_dir, **_audit_kwargs(query))
        if pure_path in (STATS_PATH, AUDITS_PATH):
            return 405, {"error": {"code": "METHOD_NOT_ALLOWED", "message": "请求方法不被允许"}}
        return 404, {"error": {"code": "NOT_FOUND", "message": "接口不存在"}}
    except UnauthorizedError as exc:
        return _error(exc)
    except ForbiddenError as exc:
        return _error(exc)
    except BadRequestError as exc:
        return _error(exc)
    except NotFoundError as exc:
        return _error(exc)
    except ServiceError as exc:
        return _error(exc)


__all__ = [
    "AUDITS_PATH",
    "AUDIT_FILTER_KEYS",
    "STATS_PATH",
    "get_admin_audits",
    "get_admin_stats",
    "handle_request",
]
