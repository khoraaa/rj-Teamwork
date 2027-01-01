"""M6「角色权限边界与平台隔离」业务逻辑。

仅使用 Python 标准库，运行期只读写本地 data/ 目录下的 JSON 文件。
导出 docs/design-m6.md 声明的全部 public_api 入口。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

try:  # 作为包内子模块加载
    from .models import (
        DEFAULT_PAGE,
        DEFAULT_PAGE_SIZE,
        MAX_PAGE_SIZE,
        ROLE_AGENT,
        ROLE_EMPLOYEE,
        ROLE_PLATFORM_ADMIN,
        ROLE_TENANT_ADMIN,
        TENANT_ROLES,
        TENANTS_FILE,
        TICKET_STATUSES,
        TICKETS_FILE,
        USERS_FILE,
        Actor,
        ServiceError,
        TenantSummary,
        TicketScope,
        User,
        normalize_role,
        normalize_text,
        object_as_dict,
        parse_actor,
    )
except ImportError:  # pragma: no cover - 独立文件加载时退化为绝对导入
    from src.m6.models import (  # type: ignore[no-redef]
        DEFAULT_PAGE,
        DEFAULT_PAGE_SIZE,
        MAX_PAGE_SIZE,
        ROLE_AGENT,
        ROLE_EMPLOYEE,
        ROLE_PLATFORM_ADMIN,
        ROLE_TENANT_ADMIN,
        TENANT_ROLES,
        TENANTS_FILE,
        TICKET_STATUSES,
        TICKETS_FILE,
        USERS_FILE,
        Actor,
        ServiceError,
        TenantSummary,
        TicketScope,
        User,
        normalize_role,
        normalize_text,
        object_as_dict,
        parse_actor,
    )

try:  # POSIX 文件锁；不可用时退化为进程内线程锁
    import fcntl
except ImportError:  # pragma: no cover - Windows 环境
    fcntl = None  # type: ignore[assignment]


_LOCK = threading.RLock()

# 共享存储层约定：所有读写 data/ 下 JSON 的模块共用同一把文件锁，
# 避免整表覆盖写丢失其它模块（M2/M3/M4）并发写入的记录。
STORE_LOCK_FILE = ".store.lock"

# 口令哈希方案：每用户独立随机盐 + PBKDF2-HMAC-SHA256
PASSWORD_SCHEME = "pbkdf2_sha256"
PASSWORD_ITERATIONS = 200_000

VIEW_OPERATIONS = frozenset(
    {"view", "read", "get", "list", "detail", "ticket_get", "ticket_list"}
)
ASSIGN_OPERATION = "assign"
SUSPEND_OPERATION = "suspend"


# ---------------------------------------------------------------------------
# 基础工具：时间、目录、JSON 原子读写
# ---------------------------------------------------------------------------


def resolve_now(now: Optional[str] = None) -> str:
    """统一业务时间：显式入参 > APP_NOW > 当前 UTC 时间。"""
    candidate = normalize_text(now)
    if candidate:
        return candidate
    env_now = normalize_text(os.environ.get("APP_NOW"))
    if env_now:
        return env_now
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_data_dir(data_dir: Optional[str] = None) -> str:
    candidate = normalize_text(data_dir)
    if candidate:
        return candidate
    env_dir = normalize_text(os.environ.get("APP_DATA_DIR"))
    if env_dir:
        return env_dir
    return os.path.join(os.getcwd(), "data")


def _ensure_dir(directory: str) -> None:
    os.makedirs(directory, exist_ok=True)


@contextlib.contextmanager
def _file_guard(directory: str):
    """进程内 + 进程间互斥，保证读改写不丢数据。

    使用共享存储锁文件（STORE_LOCK_FILE），而不是模块私有锁名。
    """
    _ensure_dir(directory)
    lock_path = os.path.join(directory, STORE_LOCK_FILE)
    with _LOCK:
        handle = None
        try:
            if fcntl is not None:
                handle = open(lock_path, "a+", encoding="utf-8")
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            if handle is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()


def _read_collection(directory: str, filename: str) -> list:
    path = os.path.join(directory, filename)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except OSError:
        return []
    if not raw.strip():
        return []
    try:
        payload = json.loads(raw)
    except ValueError:
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        for key in ("items", "data", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        return [payload]
    return []


def _write_collection(directory: str, filename: str, items: list) -> None:
    """原子写入：先写临时文件再 os.replace，避免半写文件。"""
    _ensure_dir(directory)
    path = os.path.join(directory, filename)
    descriptor, tmp_path = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(items, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _hash_password(password: str) -> str:
    """加盐 PBKDF2 哈希，格式：pbkdf2_sha256$iterations$salt$hash。"""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        PASSWORD_ITERATIONS,
    ).hex()
    return f"{PASSWORD_SCHEME}${PASSWORD_ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    """校验明文口令与落盘哈希是否匹配（兼容历史裸 sha256 摘要）。"""
    raw = normalize_text(stored)
    if not raw:
        return False
    parts = raw.split("$")
    if len(parts) == 4 and parts[0] == PASSWORD_SCHEME:
        try:
            iterations = int(parts[1])
        except ValueError:
            return False
        if iterations < 1:
            return False
        expected = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            parts[2].encode("utf-8"),
            iterations,
        ).hex()
        return hmac.compare_digest(expected, parts[3])
    legacy = hashlib.sha256(password.encode("utf-8")).hexdigest()
    return hmac.compare_digest(legacy, raw)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower())
    return slug.strip("-") or "tenant"


# ---------------------------------------------------------------------------
# 数据读取
# ---------------------------------------------------------------------------


def _load_tenants(directory: str) -> list:
    return _read_collection(directory, TENANTS_FILE)


def _load_users(directory: str) -> list:
    return _read_collection(directory, USERS_FILE)


def _load_tickets(directory: str) -> list:
    return _read_collection(directory, TICKETS_FILE)


def _tenant_record(record: dict) -> dict:
    tenant_id = normalize_text(record.get("id")) or normalize_text(record.get("tenant_id"))
    return {
        "id": tenant_id,
        "name": normalize_text(record.get("name")) or tenant_id,
        "created_at": normalize_text(record.get("created_at")),
    }


def _find_tenant(directory: str, tenant_id: str) -> Optional[dict]:
    wanted = normalize_text(tenant_id)
    for record in _load_tenants(directory):
        if normalize_text(record.get("id")) == wanted:
            return _tenant_record(record)
    return None


def _user_tenant(user: dict) -> Optional[str]:
    return normalize_text(user.get("tenant_id")) or None


def _user_record(user: dict) -> dict:
    user_id = normalize_text(user.get("id")) or normalize_text(user.get("user_id"))
    payload = User(
        id=user_id,
        tenant_id=_user_tenant(user),
        username=normalize_text(user.get("username")),
        role=normalize_role(user.get("role")) or ROLE_EMPLOYEE,
        created_at=normalize_text(user.get("created_at")),
    ).to_dict()
    return payload


def _ticket_tenant(ticket: dict) -> Optional[str]:
    return normalize_text(ticket.get("tenant_id")) or None


def _ticket_created_by(ticket: dict) -> str:
    return normalize_text(ticket.get("created_by")) or normalize_text(ticket.get("creator_id"))


def _ticket_assignee(ticket: dict) -> Optional[str]:
    return normalize_text(ticket.get("assignee_id")) or None


def _require_ticket(actor: Actor, tickets: list, ticket_id: str) -> dict:
    """按 id 定位工单；不存在或跨租户一律 404（不泄露存在性）。"""
    wanted = normalize_text(ticket_id)
    if not wanted:
        raise ServiceError("NOT_FOUND", "ticket not found")
    for ticket in tickets:
        if normalize_text(ticket.get("id")) == wanted:
            if _ticket_tenant(ticket) != actor.tenant_id:
                raise ServiceError("NOT_FOUND", "ticket not found")
            return ticket
    raise ServiceError("NOT_FOUND", "ticket not found")


# ---------------------------------------------------------------------------
# 权限判定（核心：角色边界）
# ---------------------------------------------------------------------------


def authorize_ticket_operation(actor: Any, ticket: Any, operation: str) -> dict:
    """判定 actor 是否可对 ticket 执行 operation，未通过则抛出 ServiceError。"""
    actor_obj = parse_actor(actor)
    if actor_obj.is_platform_admin:
        raise ServiceError("FORBIDDEN", "platform admin cannot access tenant tickets")

    ticket_payload = object_as_dict(ticket)
    if not ticket_payload:
        raise ServiceError("NOT_FOUND", "ticket not found")

    ticket_tenant = _ticket_tenant(ticket_payload)
    if ticket_tenant != actor_obj.tenant_id:
        raise ServiceError("NOT_FOUND", "ticket not found")

    op = normalize_text(operation).lower() or "unknown"
    created_by = _ticket_created_by(ticket_payload)
    assignee_id = _ticket_assignee(ticket_payload)

    if actor_obj.is_employee:
        if created_by != actor_obj.id:
            raise ServiceError("NOT_FOUND", "ticket not found")
        if op not in VIEW_OPERATIONS:
            raise ServiceError("FORBIDDEN", "employee cannot process tickets")
    elif actor_obj.is_agent:
        if op not in VIEW_OPERATIONS and assignee_id != actor_obj.id:
            raise ServiceError("FORBIDDEN", "ticket is not assigned to this agent")
    elif actor_obj.is_tenant_admin:
        pass
    else:  # pragma: no cover - parse_actor 已拦截未知角色
        raise ServiceError("FORBIDDEN", "role is not allowed")

    return {
        "allowed": True,
        "authorized": True,
        "operation": op,
        "actor_id": actor_obj.id,
        "role": actor_obj.role,
        "tenant_id": actor_obj.tenant_id,
        "ticket_id": normalize_text(ticket_payload.get("id")),
        "ticket_tenant_id": ticket_tenant,
    }


def _require_platform_admin(actor: Actor) -> None:
    if not actor.is_platform_admin:
        raise ServiceError("FORBIDDEN", "platform admin role required")


# ---------------------------------------------------------------------------
# 租户管理
# ---------------------------------------------------------------------------


def create_tenant(
    actor: dict,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    actor_obj = parse_actor(actor)
    _require_platform_admin(actor_obj)

    body = object_as_dict(payload)
    name = normalize_text(body.get("name"))
    if not name:
        raise ServiceError("VALIDATION_ERROR", "name is required")

    directory = resolve_data_dir(data_dir)
    created_at = resolve_now(now)
    with _file_guard(directory):
        tenants = _load_tenants(directory)
        existing = {normalize_text(item.get("id")) for item in tenants}

        explicit_id = normalize_text(body.get("id")) or normalize_text(body.get("tenant_id"))
        if explicit_id:
            if explicit_id in existing:
                raise ServiceError("CONFLICT", "tenant id already exists")
            tenant_id = explicit_id
        else:
            base = _slugify(name)
            tenant_id = base
            suffix = 2
            while tenant_id in existing:
                tenant_id = f"{base}-{suffix}"
                suffix += 1

        record = {"id": tenant_id, "name": name, "created_at": created_at}
        tenants.append(record)
        _write_collection(directory, TENANTS_FILE, tenants)

    return dict(record)


def list_tenants(actor: dict, data_dir: str | None = None) -> dict:
    actor_obj = parse_actor(actor)
    _require_platform_admin(actor_obj)

    directory = resolve_data_dir(data_dir)
    tenants = _load_tenants(directory)
    tickets = _load_tickets(directory)
    users = _load_users(directory)

    counts: dict = {}
    for ticket in tickets:
        key = _ticket_tenant(ticket)
        if key:
            counts[key] = counts.get(key, 0) + 1
    user_counts: dict = {}
    for user in users:
        key = _user_tenant(user)
        if key:
            user_counts[key] = user_counts.get(key, 0) + 1

    items = []
    for record in tenants:
        tenant = _tenant_record(record)
        items.append(
            TenantSummary(
                id=tenant["id"],
                name=tenant["name"],
                ticket_count=counts.get(tenant["id"], 0),
                created_at=tenant["created_at"],
                user_count=user_counts.get(tenant["id"], 0),
            ).to_dict()
        )
    return {"items": items}


# ---------------------------------------------------------------------------
# 租户用户管理
# ---------------------------------------------------------------------------


def _tenant_has_users(directory: str, tenant_id: str) -> bool:
    return any(_user_tenant(user) == tenant_id for user in _load_users(directory))


def _require_tenant_scope(actor: Actor, tenant_id: str, directory: str) -> str:
    wanted = normalize_text(tenant_id)
    if not wanted:
        raise ServiceError("NOT_FOUND", "tenant not found")
    if actor.is_platform_admin:
        if _find_tenant(directory, wanted) is None and not _tenant_has_users(directory, wanted):
            raise ServiceError("NOT_FOUND", "tenant not found")
        return wanted
    if not actor.is_tenant_admin:
        raise ServiceError("FORBIDDEN", "tenant admin role required")
    if actor.tenant_id != wanted:
        raise ServiceError("FORBIDDEN", "cannot manage other tenants")
    return wanted


def create_tenant_user(
    actor: dict,
    tenant_id: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    actor_obj = parse_actor(actor)
    if not actor_obj.is_platform_admin and not actor_obj.is_tenant_admin:
        raise ServiceError("FORBIDDEN", "cannot manage tenant users")

    directory = resolve_data_dir(data_dir)
    target_tenant = _require_tenant_scope(actor_obj, tenant_id, directory)

    body = object_as_dict(payload)
    username = normalize_text(body.get("username"))
    if not username:
        raise ServiceError("VALIDATION_ERROR", "username is required")
    role = normalize_role(body.get("role")) or ROLE_EMPLOYEE
    if role not in TENANT_ROLES:
        raise ServiceError("VALIDATION_ERROR", "role is not allowed for tenant user")

    created_at = resolve_now(now)
    with _file_guard(directory):
        users = _load_users(directory)
        for user in users:
            if (
                _user_tenant(user) == target_tenant
                and normalize_text(user.get("username")) == username
            ):
                raise ServiceError("CONFLICT", "username already exists in tenant")

        existing_ids = {normalize_text(user.get("id")) for user in users}
        user_id = normalize_text(body.get("id")) or f"user-{uuid.uuid4().hex[:10]}"
        while user_id in existing_ids:
            user_id = f"user-{uuid.uuid4().hex[:10]}"

        record = {
            "id": user_id,
            "tenant_id": target_tenant,
            "username": username,
            "role": role,
            "created_at": created_at,
            "password_hash": _hash_password(normalize_text(body.get("password"))),
        }
        users.append(record)
        _write_collection(directory, USERS_FILE, users)

    return _user_record(record)


def list_tenant_users(
    actor: dict,
    tenant_id: str,
    data_dir: str | None = None,
) -> dict:
    actor_obj = parse_actor(actor)
    if not actor_obj.is_platform_admin and not actor_obj.is_tenant_admin:
        raise ServiceError("FORBIDDEN", "cannot list tenant users")

    directory = resolve_data_dir(data_dir)
    target_tenant = _require_tenant_scope(actor_obj, tenant_id, directory)

    items = [
        _user_record(user)
        for user in _load_users(directory)
        if _user_tenant(user) == target_tenant
    ]
    items.sort(key=lambda item: (item.get("username") or "", item.get("id") or ""))
    return {"items": items}


# ---------------------------------------------------------------------------
# 平台账号管理
# ---------------------------------------------------------------------------


def create_platform_user(
    actor: dict,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    actor_obj = parse_actor(actor)
    _require_platform_admin(actor_obj)

    body = object_as_dict(payload)
    username = normalize_text(body.get("username"))
    if not username:
        raise ServiceError("VALIDATION_ERROR", "username is required")
    role = normalize_role(body.get("role")) or ROLE_PLATFORM_ADMIN
    if role != ROLE_PLATFORM_ADMIN:
        raise ServiceError("VALIDATION_ERROR", "only platform_admin role is allowed here")

    directory = resolve_data_dir(data_dir)
    created_at = resolve_now(now)
    with _file_guard(directory):
        users = _load_users(directory)
        for user in users:
            if _user_tenant(user) is None and normalize_text(user.get("username")) == username:
                raise ServiceError("CONFLICT", "platform username already exists")

        existing_ids = {normalize_text(user.get("id")) for user in users}
        user_id = normalize_text(body.get("id")) or f"user-{uuid.uuid4().hex[:10]}"
        while user_id in existing_ids:
            user_id = f"user-{uuid.uuid4().hex[:10]}"

        record = {
            "id": user_id,
            "tenant_id": None,
            "username": username,
            "role": ROLE_PLATFORM_ADMIN,
            "created_at": created_at,
            "password_hash": _hash_password(normalize_text(body.get("password"))),
        }
        users.append(record)
        _write_collection(directory, USERS_FILE, users)

    return _user_record(record)


def list_platform_users(actor: dict, data_dir: str | None = None) -> dict:
    actor_obj = parse_actor(actor)
    _require_platform_admin(actor_obj)

    directory = resolve_data_dir(data_dir)
    items = [
        _user_record(user)
        for user in _load_users(directory)
        if _user_tenant(user) is None
    ]
    items.sort(key=lambda item: (item.get("username") or "", item.get("id") or ""))
    return {"items": items}


# ---------------------------------------------------------------------------
# 工单读取（按角色收敛列表范围）
# ---------------------------------------------------------------------------


def _visible_tickets(actor: Actor, tickets: list) -> list:
    scoped = [ticket for ticket in tickets if _ticket_tenant(ticket) == actor.tenant_id]
    if actor.is_employee:
        scoped = [ticket for ticket in scoped if _ticket_created_by(ticket) == actor.id]
    return scoped


def _paginate(items: list, page: Any, page_size: Any) -> tuple:
    try:
        page_no = int(page)
    except (TypeError, ValueError):
        page_no = DEFAULT_PAGE
    try:
        size = int(page_size)
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    if page_no < 1:
        page_no = DEFAULT_PAGE
    if size < 1:
        size = DEFAULT_PAGE_SIZE
    if size > MAX_PAGE_SIZE:
        size = MAX_PAGE_SIZE
    start = (page_no - 1) * size
    return page_no, size, items[start : start + size]


def list_tickets_for_actor(
    actor: dict,
    page: int = 1,
    page_size: int = 20,
    status: str | None = None,
    data_dir: str | None = None,
) -> dict:
    actor_obj = parse_actor(actor)
    if actor_obj.is_platform_admin:
        raise ServiceError("FORBIDDEN", "platform admin cannot read tenant tickets")

    wanted_status = normalize_text(status)
    if wanted_status and wanted_status not in TICKET_STATUSES:
        raise ServiceError("VALIDATION_ERROR", "status is not allowed")

    directory = resolve_data_dir(data_dir)
    tickets = _visible_tickets(actor_obj, _load_tickets(directory))
    if wanted_status:
        tickets = [
            ticket for ticket in tickets if normalize_text(ticket.get("status")) == wanted_status
        ]

    tickets.sort(
        key=lambda ticket: (
            normalize_text(ticket.get("created_at")),
            normalize_text(ticket.get("id")),
        ),
        reverse=True,
    )

    page_no, size, page_items = _paginate(tickets, page, page_size)
    return {
        "items": [TicketScope.from_ticket(ticket).to_dict() for ticket in page_items],
        "meta": {"page": page_no, "page_size": size, "total": len(tickets)},
    }


def get_ticket_for_actor(
    actor: dict,
    ticket_id: str,
    data_dir: str | None = None,
) -> dict:
    actor_obj = parse_actor(actor)
    if actor_obj.is_platform_admin:
        raise ServiceError("FORBIDDEN", "platform admin cannot read tenant tickets")

    directory = resolve_data_dir(data_dir)
    tickets = _load_tickets(directory)
    ticket = _require_ticket(actor_obj, tickets, ticket_id)
    authorize_ticket_operation(actor_obj, ticket, "view")
    return TicketScope.from_ticket(ticket).to_dict()


# ---------------------------------------------------------------------------
# 工单指派 / 挂起（写入路径，带并发保护）
# ---------------------------------------------------------------------------


def _validate_assignee(directory: str, tenant_id: str, assignee_id: str) -> None:
    users = _load_users(directory)
    if not users:
        return
    for user in users:
        if normalize_text(user.get("id")) != assignee_id:
            continue
        if _user_tenant(user) != tenant_id:
            raise ServiceError("NOT_FOUND", "assignee not found")
        role = normalize_role(user.get("role"))
        if role not in (ROLE_AGENT, ROLE_TENANT_ADMIN):
            raise ServiceError("VALIDATION_ERROR", "assignee cannot handle tickets")
        return


def assign_ticket(
    actor: dict,
    ticket_id: str,
    assignee_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    actor_obj = parse_actor(actor)
    if actor_obj.is_platform_admin:
        raise ServiceError("FORBIDDEN", "platform admin cannot process tenant tickets")

    target = normalize_text(assignee_id)
    if not target:
        raise ServiceError("VALIDATION_ERROR", "assignee_id is required")

    directory = resolve_data_dir(data_dir)
    timestamp = resolve_now(now)

    with _file_guard(directory):
        tickets = _load_tickets(directory)
        ticket = _require_ticket(actor_obj, tickets, ticket_id)
        authorize_ticket_operation(actor_obj, ticket, ASSIGN_OPERATION)
        if actor_obj.is_agent and target != actor_obj.id:
            raise ServiceError("FORBIDDEN", "agent can only assign tickets to self")
        if actor_obj.is_employee:
            raise ServiceError("FORBIDDEN", "employee cannot assign tickets")

        _validate_assignee(directory, actor_obj.tenant_id or "", target)

        ticket["assignee_id"] = target
        try:
            version = int(ticket.get("version") or 1)
        except (TypeError, ValueError):
            version = 1
        ticket["version"] = version + 1
        ticket["updated_at"] = timestamp
        _write_collection(directory, TICKETS_FILE, tickets)

    return TicketScope.from_ticket(ticket).to_dict()


def suspend_ticket(
    actor: dict,
    ticket_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    actor_obj = parse_actor(actor)
    if actor_obj.is_platform_admin:
        raise ServiceError("FORBIDDEN", "platform admin cannot process tenant tickets")

    directory = resolve_data_dir(data_dir)
    timestamp = resolve_now(now)

    with _file_guard(directory):
        tickets = _load_tickets(directory)
        ticket = _require_ticket(actor_obj, tickets, ticket_id)
        authorize_ticket_operation(actor_obj, ticket, SUSPEND_OPERATION)

        current = normalize_text(ticket.get("status"))
        if current in ("resolved", "closed"):
            raise ServiceError("INVALID_TRANSITION", f"cannot suspend ticket in status {current}")
        if current not in ("new", "open", "pending"):
            raise ServiceError("INVALID_TRANSITION", f"cannot suspend ticket in status {current}")

        ticket["status"] = "pending"
        try:
            version = int(ticket.get("version") or 1)
        except (TypeError, ValueError):
            version = 1
        ticket["version"] = version + 1
        ticket["updated_at"] = timestamp
        _write_collection(directory, TICKETS_FILE, tickets)

    return TicketScope.from_ticket(ticket).to_dict()


__all__ = [
    "assign_ticket",
    "authorize_ticket_operation",
    "create_platform_user",
    "create_tenant",
    "create_tenant_user",
    "get_ticket_for_actor",
    "list_platform_users",
    "list_tenant_users",
    "list_tenants",
    "list_tickets_for_actor",
    "resolve_data_dir",
    "resolve_now",
    "suspend_ticket",
]
