"""M1「租户、账号与鉴权」模块级验收测试（不启动应用服务）。

- 只导入 M1 声明的实现文件：src.m1.service、src.m1.models、src.api.m1。
- 不导入 src.app / src.m2.* 等其它模块实现，不启动 HTTP 服务器。
- 所有业务数据落在 pytest tmp_path，绝不读写工作区 data/ 目录。
"""

from __future__ import annotations

import dataclasses

import pytest

from src.api.m1 import handle_request
from src.m1.models import ApiError
from src.m1.service import (
    create_platform_user,
    create_tenant,
    create_tenant_user,
    list_platform_users,
    list_tenant_users,
    list_tenants,
    login_user,
    resolve_actor,
)

PASSWORD = "Passw0rd!"
OTHER_PASSWORD = "OtherPassw0rd!"
APP_NOW = "2025-01-06T09:00:00Z"


# --------------------------------------------------------------------------- #
# helpers（仅读取返回值/异常信息，不含任何业务逻辑）
# --------------------------------------------------------------------------- #
def _platform_actor() -> dict:
    return {"id": "p1", "user_id": "p1", "tenant_id": None, "role": "platform_admin"}


def _as_dict(value) -> dict:
    if isinstance(value, dict):
        return value
    for name in ("to_dict", "model_dump", "dict"):
        fn = getattr(value, name, None)
        if callable(fn):
            data = fn()
            if isinstance(data, dict):
                return data
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    raise TypeError(f"无法把返回值读取为映射: {value!r}")


def _error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    err = getattr(exc, "error", None)
    inner = getattr(err, "code", None) if err is not None else None
    if isinstance(inner, str) and inner:
        return inner
    if isinstance(err, dict) and isinstance(err.get("code"), str):
        return err["code"]
    to_error_dict = getattr(exc, "to_error_dict", None)
    if callable(to_error_dict):
        raw = to_error_dict()
        if isinstance(raw, dict) and isinstance(raw.get("code"), str):
            return raw["code"]
    return ""


def _error_status(exc: BaseException):
    for attr in ("http_status", "status", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def _session_id(result) -> str:
    data = _as_dict(result)
    sid = data.get("session_id")
    assert isinstance(sid, str) and sid, f"login_user 返回值缺少 session_id: {data!r}"
    return sid


@pytest.fixture
def data_dir(tmp_path):
    return str(tmp_path)


def _seed_two_tenants_with_alice(data_dir: str) -> dict:
    """平台管理员创建 tenant-a/tenant-b，并在两个租户下各建一个 alice。"""
    platform = _platform_actor()
    create_tenant(platform, "tenant-a", "tenant-a", data_dir=data_dir, now=APP_NOW)
    create_tenant(platform, "tenant-b", "tenant-b", data_dir=data_dir, now=APP_NOW)
    create_tenant_user(platform, "tenant-a", "alice", PASSWORD, role="employee",
                       data_dir=data_dir, now=APP_NOW)
    create_tenant_user(platform, "tenant-b", "alice", PASSWORD, role="employee",
                       data_dir=data_dir, now=APP_NOW)
    return platform


def _tenant_admin_actor(data_dir: str, tenant_id: str = "tenant-a") -> dict:
    platform = _seed_two_tenants_with_alice(data_dir)
    create_tenant_user(platform, tenant_id, "boss", PASSWORD, role="tenant_admin",
                       data_dir=data_dir, now=APP_NOW)
    session = _session_id(login_user(tenant_id, "boss", PASSWORD,
                                     data_dir=data_dir, now=APP_NOW))
    return _as_dict(resolve_actor(session, data_dir=data_dir, now=APP_NOW))


# --------------------------------------------------------------------------- #
# 租户创建与权限边界
# --------------------------------------------------------------------------- #
# acceptance: AC-1
def test_ac1_create_tenant_returns_summary(data_dir):
    created = _as_dict(create_tenant(_platform_actor(), "tenant-a", "tenant-a",
                                     data_dir=data_dir, now=APP_NOW))
    assert created.get("id") == "tenant-a"
    assert created.get("name") == "tenant-a"
    assert isinstance(created.get("ticket_count"), int)


# acceptance: AC-1
def test_ac1_create_tenant_requires_platform_admin(data_dir):
    employee = {"id": "u1", "user_id": "u1", "tenant_id": "tenant-a", "role": "employee"}
    with pytest.raises(ApiError) as excinfo:
        create_tenant(employee, "tenant-x", "tenant-x", data_dir=data_dir, now=APP_NOW)
    assert _error_code(excinfo.value) == "FORBIDDEN"
    assert _error_status(excinfo.value) == 403


# acceptance: AC-1
def test_ac1_tenant_admin_cannot_create_tenant(data_dir):
    tenant_admin = _tenant_admin_actor(data_dir)
    assert tenant_admin.get("role") == "tenant_admin"
    with pytest.raises(ApiError) as excinfo:
        create_tenant(tenant_admin, "tenant-x", "tenant-x", data_dir=data_dir, now=APP_NOW)
    assert _error_code(excinfo.value) == "FORBIDDEN"


# --------------------------------------------------------------------------- #
# 同一用户名跨租户独立登录
# --------------------------------------------------------------------------- #
# acceptance: AC-1
def test_ac1_same_username_logs_in_independently_per_tenant(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    login_a = _as_dict(login_user("tenant-a", "alice", PASSWORD,
                                  data_dir=data_dir, now=APP_NOW))
    login_b = _as_dict(login_user("tenant-b", "alice", PASSWORD,
                                  data_dir=data_dir, now=APP_NOW))
    assert login_a.get("tenant_id") == "tenant-a"
    assert login_b.get("tenant_id") == "tenant-b"
    assert _session_id(login_a) != _session_id(login_b)


# acceptance: AC-1
def test_ac1_resolve_actor_keeps_tenant_and_identity(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    session_a = _session_id(login_user("tenant-a", "alice", PASSWORD,
                                       data_dir=data_dir, now=APP_NOW))
    session_b = _session_id(login_user("tenant-b", "alice", PASSWORD,
                                       data_dir=data_dir, now=APP_NOW))
    actor_a = _as_dict(resolve_actor(session_a, data_dir=data_dir, now=APP_NOW))
    actor_b = _as_dict(resolve_actor(session_b, data_dir=data_dir, now=APP_NOW))
    assert actor_a.get("tenant_id") == "tenant-a"
    assert actor_b.get("tenant_id") == "tenant-b"
    assert actor_a.get("id") and actor_a.get("id") == actor_a.get("user_id")
    assert actor_b.get("id") and actor_b.get("id") == actor_b.get("user_id")
    assert actor_a.get("id") != actor_b.get("id")


# acceptance: AC-1
def test_ac1_resolve_actor_carries_role(data_dir):
    platform = _platform_actor()
    create_tenant(platform, "tenant-a", "tenant-a", data_dir=data_dir, now=APP_NOW)
    create_tenant_user(platform, "tenant-a", "agent1", PASSWORD, role="agent",
                       data_dir=data_dir, now=APP_NOW)
    session = _session_id(login_user("tenant-a", "agent1", PASSWORD,
                                     data_dir=data_dir, now=APP_NOW))
    actor = _as_dict(resolve_actor(session, data_dir=data_dir, now=APP_NOW))
    assert actor.get("role") == "agent"
    assert actor.get("tenant_id") == "tenant-a"


# acceptance: AC-1
def test_ac1_tenant_passwords_are_isolated(data_dir):
    platform = _platform_actor()
    create_tenant(platform, "tenant-a", "tenant-a", data_dir=data_dir, now=APP_NOW)
    create_tenant(platform, "tenant-b", "tenant-b", data_dir=data_dir, now=APP_NOW)
    create_tenant_user(platform, "tenant-a", "alice", PASSWORD, role="employee",
                       data_dir=data_dir, now=APP_NOW)
    create_tenant_user(platform, "tenant-b", "alice", OTHER_PASSWORD, role="employee",
                       data_dir=data_dir, now=APP_NOW)
    ok = _as_dict(login_user("tenant-b", "alice", OTHER_PASSWORD,
                             data_dir=data_dir, now=APP_NOW))
    assert ok.get("tenant_id") == "tenant-b"
    with pytest.raises(ApiError) as excinfo:
        login_user("tenant-b", "alice", PASSWORD, data_dir=data_dir, now=APP_NOW)
    assert _error_status(excinfo.value) == 401


# --------------------------------------------------------------------------- #
# 会话与登录异常分支
# --------------------------------------------------------------------------- #
# acceptance: AC-1
def test_ac1_resolve_actor_rejects_unknown_session(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    try:
        result = resolve_actor("session-not-exist", data_dir=data_dir, now=APP_NOW)
    except ApiError as exc:  # 设计允许以错误形式拒绝无效会话
        assert _error_status(exc) in (401, None)
    else:
        assert result is None


# acceptance: AC-1
def test_ac1_resolve_actor_rejects_empty_session(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    try:
        result = resolve_actor("", data_dir=data_dir, now=APP_NOW)
    except ApiError as exc:
        assert _error_status(exc) in (401, None)
    else:
        assert result is None


# acceptance: AC-1
def test_ac1_login_wrong_password_is_rejected(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    with pytest.raises(ApiError) as excinfo:
        login_user("tenant-a", "alice", "WrongPassw0rd!", data_dir=data_dir, now=APP_NOW)
    assert _error_status(excinfo.value) == 401


# acceptance: AC-1
def test_ac1_login_unknown_username_is_rejected(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    with pytest.raises(ApiError) as excinfo:
        login_user("tenant-a", "nobody", PASSWORD, data_dir=data_dir, now=APP_NOW)
    assert _error_status(excinfo.value) == 401


# acceptance: AC-1
def test_ac1_login_unknown_tenant_is_rejected(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    with pytest.raises(ApiError) as excinfo:
        login_user("tenant-zzz", "alice", PASSWORD, data_dir=data_dir, now=APP_NOW)
    assert _error_status(excinfo.value) in (401, 404)


# --------------------------------------------------------------------------- #
# 租户用户管理
# --------------------------------------------------------------------------- #
# acceptance: AC-1
def test_ac1_create_tenant_user_default_role_is_employee(data_dir):
    platform = _platform_actor()
    create_tenant(platform, "tenant-a", "tenant-a", data_dir=data_dir, now=APP_NOW)
    user = _as_dict(create_tenant_user(platform, "tenant-a", "alice", PASSWORD,
                                       data_dir=data_dir, now=APP_NOW))
    assert user.get("role") == "employee"
    assert user.get("username") == "alice"
    assert user.get("tenant_id") == "tenant-a"
    assert user.get("id") and user.get("id") == user.get("user_id")


# acceptance: AC-1
def test_ac1_create_tenant_user_rejects_unknown_role(data_dir):
    platform = _platform_actor()
    create_tenant(platform, "tenant-a", "tenant-a", data_dir=data_dir, now=APP_NOW)
    with pytest.raises(ApiError) as excinfo:
        create_tenant_user(platform, "tenant-a", "alice", PASSWORD,
                           role="superuser", data_dir=data_dir, now=APP_NOW)
    assert _error_status(excinfo.value) in (400, 403)


# acceptance: AC-1
def test_ac1_list_tenant_users_returns_items(data_dir):
    platform = _seed_two_tenants_with_alice(data_dir)
    result = _as_dict(list_tenant_users(platform, "tenant-a",
                                       data_dir=data_dir, now=APP_NOW))
    items = result.get("items")
    assert isinstance(items, list)
    assert any(u.get("username") == "alice" for u in items)
    assert all(u.get("tenant_id") == "tenant-a" for u in items)


# acceptance: AC-1
def test_ac1_tenant_admin_cannot_list_other_tenant_users(data_dir):
    tenant_admin = _tenant_admin_actor(data_dir)
    with pytest.raises(ApiError) as excinfo:
        list_tenant_users(tenant_admin, "tenant-b", data_dir=data_dir, now=APP_NOW)
    assert _error_status(excinfo.value) in (403, 404)


# acceptance: AC-1
def test_ac1_tenant_admin_cannot_create_user_in_other_tenant(data_dir):
    tenant_admin = _tenant_admin_actor(data_dir)
    with pytest.raises(ApiError) as excinfo:
        create_tenant_user(tenant_admin, "tenant-b", "mallory", PASSWORD,
                           role="employee", data_dir=data_dir, now=APP_NOW)
    assert _error_status(excinfo.value) in (403, 404)


# --------------------------------------------------------------------------- #
# 平台级列表与平台账号
# --------------------------------------------------------------------------- #
# acceptance: AC-1
def test_ac1_list_tenants_returns_items_with_summary_fields(data_dir):
    platform = _seed_two_tenants_with_alice(data_dir)
    result = _as_dict(list_tenants(platform, data_dir=data_dir, now=APP_NOW))
    items = result.get("items")
    assert isinstance(items, list)
    assert {"tenant-a", "tenant-b"} <= {item.get("id") for item in items}
    for item in items:
        assert item.get("id")
        assert item.get("name")
        assert isinstance(item.get("ticket_count"), int)


# acceptance: AC-1
def test_ac1_list_tenants_requires_platform_admin(data_dir):
    tenant_admin = _tenant_admin_actor(data_dir)
    with pytest.raises(ApiError) as excinfo:
        list_tenants(tenant_admin, data_dir=data_dir, now=APP_NOW)
    assert _error_code(excinfo.value) == "FORBIDDEN"
    assert _error_status(excinfo.value) == 403


# acceptance: AC-1
def test_ac1_create_platform_user_default_role(data_dir):
    user = _as_dict(create_platform_user(_platform_actor(), "platform-op", PASSWORD,
                                         data_dir=data_dir, now=APP_NOW))
    assert user.get("username") == "platform-op"
    assert user.get("role") == "platform_admin"
    assert user.get("id") and user.get("id") == user.get("user_id")


# acceptance: AC-1
def test_ac1_list_platform_users_contains_created_user(data_dir):
    platform = _platform_actor()
    create_platform_user(platform, "platform-op", PASSWORD,
                         data_dir=data_dir, now=APP_NOW)
    result = _as_dict(list_platform_users(platform, data_dir=data_dir, now=APP_NOW))
    items = result.get("items")
    assert isinstance(items, list)
    assert any(u.get("username") == "platform-op" for u in items)


# acceptance: AC-1
def test_ac1_tenant_admin_cannot_create_platform_user(data_dir):
    tenant_admin = _tenant_admin_actor(data_dir)
    with pytest.raises(ApiError) as excinfo:
        create_platform_user(tenant_admin, "platform-op", PASSWORD,
                             data_dir=data_dir, now=APP_NOW)
    assert _error_code(excinfo.value) == "FORBIDDEN"
    assert _error_status(excinfo.value) == 403


# --------------------------------------------------------------------------- #
# HTTP 层公开入口（src.api.m1.handle_request，返回 (status, headers, body)）
# --------------------------------------------------------------------------- #
# acceptance: AC-1
def test_ac1_api_login_returns_200_and_session_cookie(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    status, headers, body = handle_request(
        "POST", "/api/auth/login", {},
        {"tenant_id": "tenant-a", "username": "alice", "password": PASSWORD},
        data_dir=data_dir, now=APP_NOW,
    )
    assert status == 200
    assert _as_dict(body).get("tenant_id") == "tenant-a"
    lowered = {str(k).lower(): str(v) for k, v in dict(headers).items()}
    assert "session_id=" in lowered.get("set-cookie", "")


# acceptance: AC-1
def test_ac1_api_me_with_cookie_returns_200(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    session = _session_id(login_user("tenant-b", "alice", PASSWORD,
                                     data_dir=data_dir, now=APP_NOW))
    status, _headers, body = handle_request(
        "GET", "/api/auth/me", {"Cookie": f"session_id={session}"},
        data_dir=data_dir, now=APP_NOW,
    )
    assert status == 200
    assert _as_dict(body).get("tenant_id") == "tenant-b"


# acceptance: AC-1
def test_ac1_api_me_without_cookie_returns_401(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    status, _headers, body = handle_request(
        "GET", "/api/auth/me", {}, data_dir=data_dir, now=APP_NOW,
    )
    assert status == 401
    assert _as_dict(body).get("error", {}).get("code") == "UNAUTHENTICATED"


# acceptance: AC-1
def test_ac1_api_login_wrong_password_returns_401(data_dir):
    _seed_two_tenants_with_alice(data_dir)
    status, _headers, body = handle_request(
        "POST", "/api/auth/login", {},
        {"tenant_id": "tenant-a", "username": "alice", "password": "WrongPassw0rd!"},
        data_dir=data_dir, now=APP_NOW,
    )
    assert status == 401
    code = _as_dict(body).get("error", {}).get("code")
    assert isinstance(code, str) and code


# acceptance: AC-1
def test_ac1_api_create_tenant_as_tenant_admin_returns_403(data_dir):
    tenant_admin = _tenant_admin_actor(data_dir)
    session = _session_id(login_user("tenant-a", "boss", PASSWORD,
                                     data_dir=data_dir, now=APP_NOW))
    assert tenant_admin.get("role") == "tenant_admin"
    status, _headers, body = handle_request(
        "POST", "/api/tenants", {"Cookie": f"session_id={session}"},
        {"name": "tenant-x"}, data_dir=data_dir, now=APP_NOW,
    )
    assert status == 403
    assert _as_dict(body).get("error", {}).get("code") == "FORBIDDEN"
