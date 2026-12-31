"""M7 评价与争议处理：HTTP 接口分发层（不启动应用服务）。

按 docs/design-m7.md 的五个端点把请求路由到 src.m7.service 的公开业务函数，
返回 (status_code, body_dict)。接口层只调用设计 public_api 声明的入口。
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote

try:
    from ..m7.models import (
        DISPUTE_REASON_MAX_LEN,
        REVIEW_CONTENT_MAX_LEN,
        REVIEW_MAX_RATING,
        REVIEW_MIN_RATING,
    )
    from ..m7.service import (
        ConflictError,
        ForbiddenError,
        NotFoundError,
        ValidationError,
        create_dispute,
        create_review,
        get_dispute,
        list_disputes,
        resolve_dispute,
    )
except ImportError:  # 允许以独立模块方式加载（无父包上下文）
    from src.m7.models import (
        DISPUTE_REASON_MAX_LEN,
        REVIEW_CONTENT_MAX_LEN,
        REVIEW_MAX_RATING,
        REVIEW_MIN_RATING,
    )
    from src.m7.service import (
        ConflictError,
        ForbiddenError,
        NotFoundError,
        ValidationError,
        create_dispute,
        create_review,
        get_dispute,
        list_disputes,
        resolve_dispute,
    )


_create_review = create_review
_create_dispute = create_dispute
_list_disputes = list_disputes
_get_dispute = get_dispute
_resolve_dispute = resolve_dispute


def _session(session: dict | None) -> tuple[str | None, str | None]:
    if not isinstance(session, dict):
        return None, None
    actor_id = session.get("userId") or session.get("id") or session.get("uid")
    actor_role = session.get("role")
    return actor_id, actor_role


def _error(status: int, code: str, message: str) -> tuple[int, dict]:
    return status, {"error": {"code": code, "message": message}}


_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _path_id(raw: str | None) -> str | None:
    """路径参数校验：先 URL 解码，再限制长度与字符集，非法返回 None。"""
    if not isinstance(raw, str):
        return None
    value = unquote(raw).strip()
    if not _ID_PATTERN.match(value):
        return None
    return value


def _invalid_id() -> tuple[int, dict]:
    return _error(400, "VALIDATION_ERROR", "路径参数 id 格式非法")


def _normalize_body(body: dict | None) -> dict:
    if body is None:
        return {}
    if isinstance(body, dict):
        return dict(body)
    return {}


def _validate_review_body(body: dict) -> tuple[int, dict] | None:
    """评价请求体校验：rating 为 1-5 的整数，content 为不超过 REVIEW_CONTENT_MAX_LEN 的字符串。

    长度与取值范围统一取自 src.m7.models 的常量，避免接口层与业务层校验口径不一致。
    """
    rating = body.get("rating")
    if isinstance(rating, bool) or not isinstance(rating, int):
        return _error(400, "VALIDATION_ERROR", "rating 必须为 1-5 的整数")
    if rating < REVIEW_MIN_RATING or rating > REVIEW_MAX_RATING:
        return _error(400, "VALIDATION_ERROR", "rating 必须为 1-5 的整数")
    content = body.get("content")
    if not isinstance(content, str):
        return _error(
            400, "VALIDATION_ERROR", f"content 必须为不超过 {REVIEW_CONTENT_MAX_LEN} 字符的字符串"
        )
    content = content.strip()
    if not content or len(content) > REVIEW_CONTENT_MAX_LEN:
        return _error(
            400, "VALIDATION_ERROR", f"content 必须为不超过 {REVIEW_CONTENT_MAX_LEN} 字符的字符串"
        )
    body["content"] = content
    return None


def _dispatch(fn, *args, **kwargs) -> tuple[int, dict]:
    """调用业务层公开函数并把领域异常映射为统一错误响应体。"""
    try:
        return 200, fn(*args, **kwargs)
    except ValidationError as exc:
        return _error(400, "VALIDATION_ERROR", str(exc))
    except ForbiddenError as exc:
        return _error(403, "FORBIDDEN", str(exc))
    except NotFoundError as exc:
        return _error(404, "NOT_FOUND", str(exc))
    except ConflictError as exc:
        return _error(409, "CONFLICT", str(exc))


def _dispatch_created(fn, *args, **kwargs) -> tuple[int, dict]:
    """创建类接口：业务层返回 dict 时包装为 201 Created，异常仍按错误码返回。"""
    try:
        return 201, fn(*args, **kwargs)
    except ValidationError as exc:
        return _error(400, "VALIDATION_ERROR", str(exc))
    except ForbiddenError as exc:
        return _error(403, "FORBIDDEN", str(exc))
    except NotFoundError as exc:
        return _error(404, "NOT_FOUND", str(exc))
    except ConflictError as exc:
        return _error(409, "CONFLICT", str(exc))


def handle_request(
    method: str,
    path: str,
    body: dict | None = None,
    session: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """按 method + path 分发，返回 (status_code, body_dict)。"""
    method = (method or "GET").upper()
    path = path or "/"
    body = _normalize_body(body)

    query: dict = {}
    if "?" in path:
        path, qs = path.split("?", 1)
        for key, values in parse_qs(qs).items():
            query[key] = values[0] if values else None

    if session is None:
        return 401, {"error": {"code": "UNAUTHORIZED", "message": "未登录"}}

    actor_id, actor_role = _session(session)
    if not actor_id:
        return 401, {"error": {"code": "UNAUTHORIZED", "message": "未登录"}}

    m = re.match(r"^/api/orders/([^/]+)/reviews$", path)
    if method == "POST" and m:
        order_id = _path_id(m.group(1))
        if order_id is None:
            return _invalid_id()
        invalid = _validate_review_body(body)
        if invalid is not None:
            return invalid
        return _dispatch_created(
            _create_review,
            order_id,
            actor_id,
            actor_role,
            body["rating"],
            body["content"],
            data_dir=data_dir,
            now=now,
        )

    m = re.match(r"^/api/orders/([^/]+)/disputes$", path)
    if method == "POST" and m:
        order_id = _path_id(m.group(1))
        if order_id is None:
            return _invalid_id()
        reason = body.get("reason")
        if (
            not isinstance(reason, str)
            or not reason.strip()
            or len(reason.strip()) > DISPUTE_REASON_MAX_LEN
        ):
            return _error(
                400,
                "VALIDATION_ERROR",
                f"reason 必须为 1-{DISPUTE_REASON_MAX_LEN} 字符的字符串",
            )
        return _dispatch_created(
            _create_dispute,
            order_id,
            actor_id,
            actor_role,
            reason.strip(),
            data_dir=data_dir,
            now=now,
        )

    if method == "GET" and path == "/api/admin/disputes":
        return _dispatch(
            _list_disputes,
            actor_role,
            status=query.get("status"),
            data_dir=data_dir,
        )

    m = re.match(r"^/api/admin/disputes/([^/]+)/resolve$", path)
    if method == "POST" and m:
        dispute_id = _path_id(m.group(1))
        if dispute_id is None:
            return _invalid_id()
        decision = body.get("decision")
        if not isinstance(decision, str) or not decision.strip():
            return _error(400, "VALIDATION_ERROR", "decision 必须为 REFUND/RELEASE/REJECT")
        return _dispatch(
            _resolve_dispute,
            dispute_id,
            actor_id,
            actor_role,
            decision.strip().upper(),
            data_dir=data_dir,
            now=now,
        )

    m = re.match(r"^/api/admin/disputes/([^/]+)$", path)
    if method == "GET" and m:
        dispute_id = _path_id(m.group(1))
        if dispute_id is None:
            return _invalid_id()
        return _dispatch(_get_dispute, dispute_id, actor_role, data_dir=data_dir)

    return 404, {"error": {"code": "NOT_FOUND", "message": "接口不存在"}}
