"""M8 统计与审计：业务逻辑与接口路由。

仅使用 Python 标准库。数据来自本地单个 JSON 文件（data/db.json），
所有写操作经进程内串行写队列执行“写临时文件 + 原子 rename”。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

from .models import (
    AUDIT_ACTIONS,
    ValidationError,
    build_audit_record,
    build_stats,
    filter_audits,
    normalize_action_filter,
    normalize_actor_role_filter,
    normalize_pagination,
    now_iso,
    paginate,
    sort_audits_desc,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "db.json"

DB_COLLECTIONS = (
    "users",
    "items",
    "bids",
    "extensions",
    "orders",
    "reviews",
    "disputes",
    "audits",
    "sessions",
    "auctionScans",
)

# 进程内串行写队列
_WRITE_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------

class ServiceError(Exception):
    """业务错误基类，携带 HTTP 状态码与错误码。"""

    status = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.message = message
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message}


class UnauthorizedError(ServiceError):
    status = 401
    code = "UNAUTHORIZED"


class ForbiddenError(ServiceError):
    status = 403
    code = "FORBIDDEN"


class NotFoundError(ServiceError):
    status = 404
    code = "NOT_FOUND"


class ConflictError(ServiceError):
    status = 409
    code = "CONFLICT"


class BadRequestError(ServiceError):
    status = 400
    code = "BAD_REQUEST"


# ---------------------------------------------------------------------------
# 数据文件读写（串行写队列 + 原子 rename）
# ---------------------------------------------------------------------------

def db_path(data_dir=None) -> Path:
    """当前数据文件路径。

    优先级：显式 data_dir 参数 > 环境变量 DB_PATH > 项目默认 data/db.json。
    data_dir 可以是目录（拼接 db.json）或直接指向 JSON 文件。
    """
    if data_dir is not None:
        candidate = Path(str(data_dir))
        if candidate.suffix.lower() == ".json":
            return candidate
        return candidate / "db.json"
    raw = os.environ.get("DB_PATH")
    if raw:
        return Path(raw)
    return DEFAULT_DB_PATH


def _empty_db() -> dict:
    db = {name: [] for name in DB_COLLECTIONS}
    db["meta"] = {
        "schemaVersion": 1,
        "currency": "CNY",
        "amountUnit": "cent",
        "updatedAt": now_iso(),
    }
    return db


def _normalize_db(raw) -> dict:
    db = _empty_db()
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key in DB_COLLECTIONS:
                db[key] = value if isinstance(value, list) else []
            elif key == "meta":
                db["meta"] = value if isinstance(value, dict) else db["meta"]
            else:
                db[key] = value
    return db


def load_db(data_dir=None) -> dict:
    """读取本地数据文件，返回规范化后的字典。"""
    path = db_path(data_dir)
    if not path.exists():
        return _empty_db()
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError):
        return _empty_db()
    return _normalize_db(raw)


def _atomic_write(db: dict, data_dir=None) -> None:
    """写临时文件 + 原子 rename。"""
    path = db_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    db.setdefault("meta", {})
    if isinstance(db["meta"], dict):
        db["meta"]["updatedAt"] = now_iso()
    payload = json.dumps(db, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(prefix=".db-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def save_db(db: dict, data_dir=None) -> None:
    """在串行写队列中保存数据文件。"""
    with _WRITE_LOCK:
        _atomic_write(db, data_dir)


def mutate_db(mutator, data_dir=None):
    """在串行写队列中执行读-改-写，返回 mutator 的返回值。

    mutator(db) 接收可变字典，可修改后返回任意结果；异常时不会落盘。
    """
    with _WRITE_LOCK:
        db = load_db(data_dir)
        result = mutator(db)
        _atomic_write(db, data_dir)
        return result


def _next_id(records) -> int:
    max_id = 0
    for record in records or []:
        if isinstance(record, dict):
            value = record.get("id")
            if isinstance(value, int) and not isinstance(value, bool) and value > max_id:
                max_id = value
    return max_id + 1


# ---------------------------------------------------------------------------
# 审计写入
# ---------------------------------------------------------------------------

def append_audit(
    db: dict,
    *,
    action: str,
    actor_id=None,
    actor_role=None,
    target_type=None,
    target_id=None,
    detail=None,
    created_at=None,
) -> dict:
    """向 db 的 audits 集合追加一条审计记录（不落盘，由调用方保存）。"""
    audits = db.setdefault("audits", [])
    if not isinstance(audits, list):
        audits = []
        db["audits"] = audits
    record = build_audit_record(
        action=action,
        actor_id=actor_id,
        actor_role=actor_role,
        target_type=target_type,
        target_id=target_id,
        detail=detail,
        created_at=created_at,
    )
    record["id"] = _next_id(audits)
    audits.append(record)
    return record


def record_audit(
    *,
    action: str,
    actor_id=None,
    actor_role=None,
    target_type=None,
    target_id=None,
    detail=None,
    created_at=None,
    data_dir=None,
) -> dict:
    """独立写入一条审计记录（走串行写队列）。"""
    def _mutator(db):
        return append_audit(
            db,
            action=action,
            actor_id=actor_id,
            actor_role=actor_role,
            target_type=target_type,
            target_id=target_id,
            detail=detail,
            created_at=created_at,
        )

    return mutate_db(_mutator, data_dir)


# ---------------------------------------------------------------------------
# 权限校验
# ---------------------------------------------------------------------------

def _require_admin(actor) -> dict:
    """校验调用者为管理员。"""
    if not isinstance(actor, dict):
        raise UnauthorizedError("未登录")
    role = actor.get("role")
    if role is None:
        raise UnauthorizedError("未登录")
    if role != "ADMIN":
        raise ForbiddenError("仅管理员可访问")
    return actor


def _actor_id(actor):
    if not isinstance(actor, dict):
        return None
    return actor.get("id")


# ---------------------------------------------------------------------------
# 统计
# ---------------------------------------------------------------------------

def get_stats(actor=None, *, data_dir=None) -> dict:
    """管理员统计：用户数、商品状态分布、订单状态分布、进行中争议与拍卖。

    actor 为 None 时视为内部调用（不校验角色）；传入 actor 时必须是 ADMIN。
    """
    if actor is not None:
        _require_admin(actor)
    db = load_db(data_dir)
    return build_stats(db)


# ---------------------------------------------------------------------------
# 审计查询
# ---------------------------------------------------------------------------

def list_audits(
    actor=None,
    *,
    page=None,
    page_size=None,
    action=None,
    actor_id=None,
    actor_role=None,
    target_type=None,
    target_id=None,
    data_dir=None,
) -> dict:
    """管理员查询审计日志，按 createdAt 倒序，支持筛选与分页。

    actor 为 None 时视为内部调用（不校验角色）；传入 actor 时必须是 ADMIN。
    """
    if actor is not None:
        _require_admin(actor)
    page_no, size = normalize_pagination(page, page_size)
    action_filter = normalize_action_filter(action)
    role_filter = normalize_actor_role_filter(actor_role)

    db = load_db(data_dir)
    records = filter_audits(
        db.get("audits") or [],
        action=action_filter,
        actor_id=actor_id,
        actor_role=role_filter,
        target_type=target_type,
        target_id=target_id,
    )
    ordered = sort_audits_desc(records)
    result = paginate(ordered, page_no, size)
    result["filters"] = {
        "action": action_filter,
        "actorId": actor_id,
        "actorRole": role_filter,
        "targetType": target_type,
        "targetId": target_id,
    }
    return result


# ---------------------------------------------------------------------------
# 路由分发
# ---------------------------------------------------------------------------

def _query_int(query, key):
    value = query.get(key)
    if value is None or value == "":
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise BadRequestError(f"{key} 必须为整数")


def handle_admin_stats(actor=None, query=None, data_dir=None) -> tuple:
    """GET /api/admin/stats -> (200, stats)。"""
    stats = get_stats(actor, data_dir=data_dir)
    return 200, stats


def handle_admin_audits(actor=None, query=None, data_dir=None) -> tuple:
    """GET /api/admin/audits -> (200, {items, page, pageSize, total, totalPages})。"""
    query = query or {}
    try:
        result = list_audits(
            actor,
            page=query.get("page"),
            page_size=query.get("pageSize"),
            action=query.get("action"),
            actor_id=_query_int(query, "actorId"),
            actor_role=query.get("actorRole"),
            target_type=query.get("targetType"),
            target_id=_query_int(query, "targetId"),
            data_dir=data_dir,
        )
    except ValidationError as exc:
        raise BadRequestError(str(exc))
    return 200, result


ROUTES = {
    ("GET", "/api/admin/stats"): handle_admin_stats,
    ("GET", "/api/admin/audits"): handle_admin_audits,
}


def dispatch(method: str, path: str, actor=None, query=None) -> tuple:
    """按 (method, path) 分发到对应处理函数，返回 (status, payload)。"""
    handler = ROUTES.get((str(method).upper(), path))
    if handler is None:
        raise NotFoundError(f"未找到路由：{method} {path}")
    return handler(actor=actor, query=query)


__all__ = [
    "AUDIT_ACTIONS",
    "BadRequestError",
    "ConflictError",
    "ForbiddenError",
    "NotFoundError",
    "ROUTES",
    "ServiceError",
    "UnauthorizedError",
    "append_audit",
    "db_path",
    "dispatch",
    "get_stats",
    "handle_admin_audits",
    "handle_admin_stats",
    "list_audits",
    "load_db",
    "mutate_db",
    "record_audit",
    "save_db",
]
