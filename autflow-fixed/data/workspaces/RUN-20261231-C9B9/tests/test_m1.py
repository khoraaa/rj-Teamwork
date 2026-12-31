"""M1「身份认证与角色权限」模块级验收测试（不启动应用服务）。

覆盖：登录（POST /api/auth/login）、获取会话（GET /api/me）、登出
（POST /api/auth/logout）三个已声明入口，以及 401 非法/缺失会话的断言。

模块边界：只 import 本模块声明的实现文件（src.m1.models、src.m1.service），
不 import 其他模块实现，不启动 HTTP 服务；数据目录统一使用 tmp_path 隔离。
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from src.m1 import models as m1_models
from src.m1 import service as m1_service

APP_NOW = "2030-03-05T08:00:00+08:00"

# 三类角色各自固定的专属首页与菜单文本（来自 AC-M1-05）
ROLE_HOME = {"patient": "/patient", "doctor": "/doctor", "admin": "/admin"}


def _as_mapping(obj):
    """兼容 dict / 带 to_dict() 的普通类 / pydantic / dataclass 的取值适配。"""
    if isinstance(obj, dict):
        return obj
    for attr in ("model_dump", "dict", "to_dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            data = fn()
            if isinstance(data, dict):
                return data
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise AssertionError(f"无法将返回值转换为映射: {obj!r}")


def _extract_token(payload):
    """从登录返回体中取出会话令牌（token / sessionId / session 均可）。"""
    mapping = _as_mapping(payload)
    for key in ("token", "sessionId", "session", "sessionToken"):
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    nested = mapping.get("session")
    if isinstance(nested, dict):
        for key in ("token", "id", "sessionId"):
            value = nested.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    raise AssertionError(f"登录响应中未找到会话令牌: {mapping!r}")


# ---------------------------------------------------------------------------
# 正常路径：登录 / 会话 / 登出
# ---------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_login_returns_session_and_role(tmp_path):
    """公开接口 login 成功返回会话令牌与角色，且不启动应用服务。"""
    data_dir = str(tmp_path / "m1_data")
    result = _as_mapping(
        m1_service.login(
            username="patient1", password="patient1", data_dir=data_dir, now=APP_NOW
        )
    )
    assert _extract_token(result), f"登录响应缺少会话令牌: {result!r}"
    assert result.get("role") == "patient", f"登录响应缺少 role: {result!r}"


# acceptance: AC-1
def test_ac1_me_returns_role_default_home_and_menu(tmp_path):
    """登录后获取会话：GET /api/me 返回 {role, defaultHome, menu}。"""
    data_dir = str(tmp_path / "m1_data")
    login_result = _as_mapping(
        m1_service.login(
            username="patient1", password="patient1", data_dir=data_dir, now=APP_NOW
        )
    )
    token = _extract_token(login_result)

    me = _as_mapping(
        m1_service.me(token=token, data_dir=data_dir, now=APP_NOW)
    )
    assert me.get("role") == "patient"
    assert me.get("defaultHome") == ROLE_HOME["patient"]
    menu = me.get("menu")
    assert isinstance(menu, list) and menu, f"menu 必须为非空字符串数组: {me!r}"
    assert all(isinstance(item, str) for item in menu), f"menu 元素必须为字符串: {menu!r}"


# acceptance: AC-1
def test_ac1_logout_invalidates_session(tmp_path):
    """登出返回 ok=true，且登出后同一令牌不可再获取会话。"""
    data_dir = str(tmp_path / "m1_data")
    login_result = _as_mapping(
        m1_service.login(
            username="patient1", password="patient1", data_dir=data_dir, now=APP_NOW
        )
    )
    token = _extract_token(login_result)

    out = _as_mapping(m1_service.logout(token=token, data_dir=data_dir))
    assert out.get("ok") is True, f"登出响应应为 {{'ok': True}}: {out!r}"

    with pytest.raises(Exception):
        m1_service.me(token=token, data_dir=data_dir, now=APP_NOW)


# ---------------------------------------------------------------------------
# 边界：三类角色各自的默认首页与菜单互不相同
# ---------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_three_roles_have_distinct_home_and_menu(tmp_path):
    """三类角色登录后 defaultHome 分别为 /patient、/doctor、/admin，菜单集合互不相同。"""
    data_dir = str(tmp_path / "m1_data")
    menus = {}
    for username, role in (
        ("patient1", "patient"),
        ("doctor1", "doctor"),
        ("admin1", "admin"),
    ):
        login_result = _as_mapping(
            m1_service.login(
                username=username, password=username, data_dir=data_dir, now=APP_NOW
            )
        )
        token = _extract_token(login_result)
        me = _as_mapping(m1_service.me(token=token, data_dir=data_dir, now=APP_NOW))
        assert me.get("role") == role, f"{username} 的 role 应为 {role}: {me!r}"
        assert me.get("defaultHome") == ROLE_HOME[role], (
            f"{role} 的 defaultHome 应为 {ROLE_HOME[role]}: {me!r}"
        )
        menu = me.get("menu")
        assert isinstance(menu, list) and all(isinstance(i, str) for i in menu)
        menus[role] = frozenset(menu)

    assert menus["patient"] != menus["doctor"]
    assert menus["patient"] != menus["admin"]
    assert menus["doctor"] != menus["admin"]


# ---------------------------------------------------------------------------
# 异常路径：非法会话 / 非法参数
# ---------------------------------------------------------------------------
# acceptance: AC-1
def test_ac1_me_with_invalid_token_returns_401(tmp_path):
    """非法会话令牌访问会话接口必须返回 HTTP 401。"""
    data_dir = str(tmp_path / "m1_data")
    status, body = m1_service.handle_me_request(
        token="session-not-a-real-token", data_dir=data_dir, now=APP_NOW
    )
    assert status == 401, f"非法会话应返回 401，实际 {status}: {body!r}"
    assert isinstance(_as_mapping(body), dict)


# acceptance: AC-1
def test_ac1_me_without_token_returns_401(tmp_path):
    """未携带会话访问受保护接口返回 401 且响应体为 JSON 结构。"""
    data_dir = str(tmp_path / "m1_data")
    status, body = m1_service.handle_me_request(
        token=None, data_dir=data_dir, now=APP_NOW
    )
    assert status == 401, f"未登录应返回 401，实际 {status}: {body!r}"
    payload = _as_mapping(body)
    assert isinstance(payload, dict)
    # 响应体必须可 JSON 序列化（接口统一 JSON）
    assert json.loads(json.dumps(payload, ensure_ascii=False)) == payload


# acceptance: AC-1
def test_ac1_login_missing_password_returns_400(tmp_path):
    """登录缺少必填字段返回 400。"""
    data_dir = str(tmp_path / "m1_data")
    status, body = m1_service.handle_login_request(
        body={"username": "patient1", "password": ""},
        data_dir=data_dir,
        now=APP_NOW,
    )
    assert status == 400, f"非法登录参数应返回 400，实际 {status}: {body!r}"


# acceptance: AC-1
def test_ac1_logout_without_token_returns_401(tmp_path):
    """未携带会话调用登出接口返回 401。"""
    data_dir = str(tmp_path / "m1_data")
    status, body = m1_service.handle_logout_request(
        token=None, data_dir=data_dir, now=APP_NOW
    )
    assert status == 401, f"未登录登出应返回 401，实际 {status}: {body!r}"
