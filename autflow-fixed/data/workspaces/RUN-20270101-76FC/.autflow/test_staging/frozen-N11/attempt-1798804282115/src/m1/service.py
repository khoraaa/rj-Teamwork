"""M1: tenants, accounts and authentication (standard library only).

Storage layout (all under ``data/``):
  * ``tenants.json``  -> JSON array of tenant objects
  * ``users.json``    -> JSON array of user objects (password stored as salted PBKDF2 hash)
  * ``sessions.json`` -> JSON array of session objects (``session_id`` cookie value)

Every write is guarded by a process wide re-entrant lock and performed with an
atomic replace so concurrent writers never produce a half written file.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import (
    ALL_ROLES,
    DEFAULT_PLATFORM_PASSWORD,
    DEFAULT_PLATFORM_USERNAME,
    DEFAULT_SESSION_TTL_MINUTES,
    PLATFORM_ROLES,
    ROLE_PLATFORM_ADMIN,
    ROLE_TENANT_ADMIN,
    TENANT_ROLES,
    ApiError,
    actor_from_user,
    new_session,
    new_tenant,
    new_user,
    normalize_role,
    normalize_tenant_id,
    public_tenant,
    public_user,
    slugify_tenant_name,
    validate_password,
    validate_role,
    validate_tenant_id,
    validate_tenant_name,
    validate_username,
    verify_password,
)

TENANTS_FILE = "tenants.json"
USERS_FILE = "users.json"
SESSIONS_FILE = "sessions.json"
TICKETS_FILE = "tickets.json"

#: Global (single process) lock protecting every read-modify-write cycle.
_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Time helpers (shared business time APP_NOW)
# ---------------------------------------------------------------------------

def _parse_ts(value: str) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_ts(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def current_time(now: str | None = None) -> str:
    """Resolve the business time: explicit ``now`` > ``APP_NOW`` env > wall clock."""
    if now:
        parsed = _parse_ts(now)
        if parsed is not None:
            return _format_ts(parsed)
    env_now = os.environ.get("APP_NOW")
    if env_now:
        parsed = _parse_ts(env_now)
        if parsed is not None:
            return _format_ts(parsed)
    return _format_ts(datetime.now(timezone.utc))


def _add_minutes(moment: str, minutes: int) -> str:
    base = _parse_ts(moment) or datetime.now(timezone.utc)
    return _format_ts(base + timedelta(minutes=int(minutes)))


# ---------------------------------------------------------------------------
# Storage helpers
# ---------------------------------------------------------------------------

def data_dir_path(data_dir: str | None = None) -> str:
    """Resolve the runtime data directory (always a local ``data/`` folder)."""
    if data_dir:
        return str(data_dir)
    env_dir = os.environ.get("APP_DATA_DIR") or os.environ.get("DATA_DIR")
    if env_dir:
        return str(env_dir)
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(root, "data")


def _file_path(name: str, data_dir: str | None = None) -> str:
    return os.path.join(data_dir_path(data_dir), name)


def _read_json(name: str, data_dir: str | None = None) -> list[dict[str, Any]]:
    path = _file_path(name, data_dir)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read().strip()
        if not raw:
            return []
        payload = json.loads(raw)
    except (OSError, ValueError):
        return []
    if isinstance(payload, dict):
        for key in ("items", "data", "records"):
            value = payload.get(key)
            if isinstance(value, list):
                payload = value
                break
        else:
            payload = []
    if not isinstance(payload, list):
        return []
    return [item for item in payload if isinstance(item, dict)]


def _atomic_write_json(path: str, payload: Any) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _write_json(name: str, payload: Any, data_dir: str | None = None) -> None:
    _atomic_write_json(_file_path(name, data_dir), payload)


def _load(name: str, data_dir: str | None = None) -> list[dict[str, Any]]:
    return _read_json(name, data_dir)


def _save(name: str, items: list[dict[str, Any]], data_dir: str | None = None) -> None:
    _write_json(name, items, data_dir)


def _bootstrap(now: str, data_dir: str | None = None) -> None:
    """Create the default platform account on first use."""
    users = _load(USERS_FILE, data_dir)
    for user in users:
        if normalize_tenant_id(user.get("tenant_id")) is None and user.get("username") == DEFAULT_PLATFORM_USERNAME:
            return
    users.append(
        new_user(
            tenant_id=None,
            username=DEFAULT_PLATFORM_USERNAME,
            password=DEFAULT_PLATFORM_PASSWORD,
            role=ROLE_PLATFORM_ADMIN,
            now=now,
            created_by=None,
        )
    )
    _save(USERS_FILE, users, data_dir)


def ensure_store(data_dir: str | None = None, now: str | None = None) -> None:
    """Make sure the JSON files (and the default platform account) exist."""
    with _LOCK:
        moment = current_time(now)
        _bootstrap(moment, data_dir)


# ---------------------------------------------------------------------------
# Actor guards
# ---------------------------------------------------------------------------

def _require_actor(actor: Any) -> dict[str, Any]:
    if not isinstance(actor, dict):
        raise ApiError(401, "UNAUTHENTICATED", "authentication required")
    identifier = actor.get("id") or actor.get("user_id")
    role = normalize_role(actor.get("role"))
    if not identifier or role not in ALL_ROLES:
        raise ApiError(401, "UNAUTHENTICATED", "authentication required")
    return actor


def _require_platform(actor: Any) -> dict[str, Any]:
    current = _require_actor(actor)
    if normalize_role(current.get("role")) not in PLATFORM_ROLES:
        raise ApiError(403, "FORBIDDEN", "platform role required")
    return current


def _is_platform(actor: dict[str, Any]) -> bool:
    return normalize_role(actor.get("role")) in PLATFORM_ROLES


def _require_platform_or_tenant_admin(actor: Any, tenant_id: str) -> dict[str, Any]:
    current = _require_actor(actor)
    role = normalize_role(current.get("role"))
    if role in PLATFORM_ROLES:
        return current
    if role == ROLE_TENANT_ADMIN and normalize_tenant_id(current.get("tenant_id")) == tenant_id:
        return current
    raise ApiError(403, "FORBIDDEN", "not allowed for this tenant")


def _find_user(users: list[dict[str, Any]], tenant_id: str | None, username: str) -> dict[str, Any] | None:
    for user in users:
        if normalize_tenant_id(user.get("tenant_id")) != tenant_id:
            continue
        if str(user.get("username") or "") == username:
            return user
    return None


def _find_user_by_id(users: list[dict[str, Any]], user_id: str) -> dict[str, Any] | None:
    for user in users:
        if (user.get("id") or user.get("user_id")) == user_id:
            return user
    return None


def _find_tenant(tenants: list[dict[str, Any]], tenant_id: str) -> dict[str, Any] | None:
    for tenant in tenants:
        if (tenant.get("id") or tenant.get("tenant_id")) == tenant_id:
            return tenant
    return None


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def login_user(
    tenant_id: str,
    username: str,
    password: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """Authenticate and open a session; returns ``session_id`` and the actor fields."""
    moment = current_time(now)
    scope = normalize_tenant_id(tenant_id)
    uname = "" if username is None else str(username).strip()
    if not uname or not password:
        raise ApiError(401, "UNAUTHENTICATED", "invalid credentials")

    with _LOCK:
        _bootstrap(moment, data_dir)
        users = _load(USERS_FILE, data_dir)
        user = _find_user(users, scope, uname)
        if user is None or not verify_password(password, user.get("salt"), user.get("password_hash")):
            raise ApiError(401, "UNAUTHENTICATED", "invalid credentials")

        if scope is not None:
            tenants = _load(TENANTS_FILE, data_dir)
            if scope not in {t.get("id") or t.get("tenant_id") for t in tenants}:
                raise ApiError(401, "UNAUTHENTICATED", "invalid credentials")

        expires_at = _add_minutes(moment, DEFAULT_SESSION_TTL_MINUTES)
        session = new_session(user=user, now=moment, expires_at=expires_at)
        sessions = [s for s in _load(SESSIONS_FILE, data_dir) if s.get("session_id") != session["session_id"]]
        sessions.append(session)
        _save(SESSIONS_FILE, sessions, data_dir)

    actor = actor_from_user(user)
    return {
        "session_id": session["session_id"],
        "actor": actor,
        "id": actor["id"],
        "user_id": actor["user_id"],
        "tenant_id": actor["tenant_id"],
        "role": actor["role"],
        "username": actor.get("username"),
        "expires_at": expires_at,
    }


def resolve_actor(
    session_id: str | None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict | None:
    """Resolve a ``session_id`` cookie into the shared actor dict, or ``None``."""
    if not session_id or not str(session_id).strip():
        return None
    sid = str(session_id).strip()
    moment = current_time(now)
    moment_dt = _parse_ts(moment)

    with _LOCK:
        _bootstrap(moment, data_dir)
        sessions = _load(SESSIONS_FILE, data_dir)
        session = None
        for item in sessions:
            if item.get("session_id") == sid:
                session = item
                break
        if session is None:
            return None

        expires = _parse_ts(str(session.get("expires_at") or ""))
        if expires is not None and moment_dt is not None and moment_dt >= expires:
            alive = [s for s in sessions if s.get("session_id") != sid]
            _save(SESSIONS_FILE, alive, data_dir)
            return None

        users = _load(USERS_FILE, data_dir)
        user = _find_user_by_id(users, str(session.get("user_id") or ""))
        if user is None:
            return None

    actor = actor_from_user(user)
    actor["session_id"] = sid
    actor["expires_at"] = session.get("expires_at")
    return actor


# ---------------------------------------------------------------------------
# Tenants
# ---------------------------------------------------------------------------

def _unique_tenant_id(base: str, tenants: list[dict[str, Any]]) -> str:
    existing = {t.get("id") or t.get("tenant_id") for t in tenants}
    candidate = base or "tenant"
    if candidate not in existing:
        return candidate
    suffix = 2
    while f"{candidate}-{suffix}" in existing:
        suffix += 1
    return f"{candidate}-{suffix}"


def _ticket_count(tenant_id: str, data_dir: str | None) -> int:
    tickets = _load(TICKETS_FILE, data_dir)
    return sum(1 for ticket in tickets if normalize_tenant_id(ticket.get("tenant_id")) == tenant_id)


def _user_count(tenant_id: str | None, users: list[dict[str, Any]]) -> int:
    return sum(1 for user in users if normalize_tenant_id(user.get("tenant_id")) == tenant_id)


def create_tenant(
    actor: dict,
    name: str,
    tenant_id: str | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """Create a tenant (platform roles only)."""
    current = _require_platform(actor)
    moment = current_time(now)
    label = validate_tenant_name(name)

    with _LOCK:
        _bootstrap(moment, data_dir)
        tenants = _load(TENANTS_FILE, data_dir)
        if tenant_id is None or not str(tenant_id).strip():
            resolved = _unique_tenant_id(slugify_tenant_name(label), tenants)
        else:
            resolved = validate_tenant_id(tenant_id)
            if _find_tenant(tenants, resolved) is not None:
                raise ApiError(409, "VERSION_CONFLICT", "tenant already exists")

        tenant = new_tenant(resolved, label, str(current.get("id") or current.get("user_id")), moment)
        tenants.append(tenant)
        _save(TENANTS_FILE, tenants, data_dir)
        users = _load(USERS_FILE, data_dir)

    payload = public_tenant(tenant, 0, _user_count(resolved, users))
    payload["tenant_id"] = payload["id"]
    return payload


def list_tenants(
    actor: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """List tenant summaries (platform roles only, no ticket content)."""
    _require_platform(actor)
    moment = current_time(now)

    with _LOCK:
        _bootstrap(moment, data_dir)
        tenants = _load(TENANTS_FILE, data_dir)
        users = _load(USERS_FILE, data_dir)
        tickets = _load(TICKETS_FILE, data_dir)

    counts: dict[str, int] = {}
    for ticket in tickets:
        key = normalize_tenant_id(ticket.get("tenant_id"))
        if key:
            counts[key] = counts.get(key, 0) + 1

    items = []
    for tenant in tenants:
        tenant_key = str(tenant.get("id") or tenant.get("tenant_id") or "")
        entry = public_tenant(tenant, counts.get(tenant_key, 0), _user_count(tenant_key, users))
        entry["tenant_id"] = entry["id"]
        items.append(entry)
    return {"items": items, "meta": {"total": len(items)}}


# ---------------------------------------------------------------------------
# Tenant users
# ---------------------------------------------------------------------------

def create_tenant_user(
    actor: dict,
    tenant_id: str,
    username: str,
    password: str,
    role: str = "employee",
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """Create a user inside a tenant; usernames are unique per tenant only."""
    moment = current_time(now)
    scope = normalize_tenant_id(tenant_id)
    if scope is None:
        raise ApiError(400, "VALIDATION_ERROR", "tenant_id is required")
    scope = validate_tenant_id(scope)
    current = _require_platform_or_tenant_admin(actor, scope)

    uname = validate_username(username)
    secret = validate_password(password)
    resolved_role = validate_role(role, TENANT_ROLES)

    with _LOCK:
        _bootstrap(moment, data_dir)
        tenants = _load(TENANTS_FILE, data_dir)
        if _find_tenant(tenants, scope) is None:
            raise ApiError(404, "NOT_FOUND", "tenant not found")
        users = _load(USERS_FILE, data_dir)
        if _find_user(users, scope, uname) is not None:
            raise ApiError(409, "VERSION_CONFLICT", "username already exists in this tenant")
        user = new_user(
            tenant_id=scope,
            username=uname,
            password=secret,
            role=resolved_role,
            now=moment,
            created_by=str(current.get("id") or current.get("user_id")),
        )
        users.append(user)
        _save(USERS_FILE, users, data_dir)

    return public_user(user)


def list_tenant_users(
    actor: dict,
    tenant_id: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """List the users of one tenant (platform roles or that tenant's admin)."""
    moment = current_time(now)
    scope = normalize_tenant_id(tenant_id)
    if scope is None:
        raise ApiError(400, "VALIDATION_ERROR", "tenant_id is required")
    _require_platform_or_tenant_admin(actor, scope)

    with _LOCK:
        _bootstrap(moment, data_dir)
        tenants = _load(TENANTS_FILE, data_dir)
        if _find_tenant(tenants, scope) is None:
            raise ApiError(404, "NOT_FOUND", "tenant not found")
        users = _load(USERS_FILE, data_dir)

    items = [public_user(user) for user in users if normalize_tenant_id(user.get("tenant_id")) == scope]
    return {"items": items, "meta": {"total": len(items)}}


# ---------------------------------------------------------------------------
# Platform users
# ---------------------------------------------------------------------------

def create_platform_user(
    actor: dict,
    username: str,
    password: str,
    role: str = "platform_admin",
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """Create a platform scoped account (platform administrators only)."""
    current = _require_platform(actor)
    if normalize_role(current.get("role")) != ROLE_PLATFORM_ADMIN:
        raise ApiError(403, "FORBIDDEN", "platform administrator role required")
    moment = current_time(now)
    uname = validate_username(username)
    secret = validate_password(password)
    resolved_role = validate_role(role, PLATFORM_ROLES)

    with _LOCK:
        _bootstrap(moment, data_dir)
        users = _load(USERS_FILE, data_dir)
        if _find_user(users, None, uname) is not None:
            raise ApiError(409, "VERSION_CONFLICT", "platform username already exists")
        user = new_user(
            tenant_id=None,
            username=uname,
            password=secret,
            role=resolved_role,
            now=moment,
            created_by=str(current.get("id") or current.get("user_id")),
        )
        users.append(user)
        _save(USERS_FILE, users, data_dir)

    return public_user(user)


def list_platform_users(
    actor: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """List platform scoped accounts (platform administrators only)."""
    current = _require_platform(actor)
    if normalize_role(current.get("role")) != ROLE_PLATFORM_ADMIN:
        raise ApiError(403, "FORBIDDEN", "platform administrator role required")
    moment = current_time(now)

    with _LOCK:
        _bootstrap(moment, data_dir)
        users = _load(USERS_FILE, data_dir)

    items = [public_user(user) for user in users if normalize_tenant_id(user.get("tenant_id")) is None]
    return {"items": items, "meta": {"total": len(items)}}
