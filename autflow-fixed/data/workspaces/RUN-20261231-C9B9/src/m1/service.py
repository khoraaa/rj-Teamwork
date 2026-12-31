"""M1 身份认证与角色权限：业务逻辑与接口路由。"""
from __future__ import annotations

import secrets
from typing import Any

from .models import (
    AppError,
    MeResponse,
    ROLE_HOME,
    ROLE_MENU,
    ROLES,
    SESSION_TTL_HOURS,
    Session,
    User,
    add_hours,
    is_expired,
    load_sessions,
    load_users,
    now_iso,
    save_sessions,
    validate_role,
)

PATIENT_TEXTS = ("找医生", "我的预约", "候补")
DOCTOR_TEXTS = ("我的排班", "我的病人")
ADMIN_TEXTS = ("排班管理", "预约总览", "统计审计")

ROLE_TEXTS = {
    "patient": PATIENT_TEXTS,
    "doctor": DOCTOR_TEXTS,
    "admin": ADMIN_TEXTS,
}

ROLE_TITLES = {
    "patient": "病人工作台",
    "doctor": "医生工作台",
    "admin": "管理员工作台",
}


def _find_user_by_username(username: str, data_dir: str | None) -> User | None:
    for user in load_users(data_dir):
        if user.username == username:
            return user
    return None


def _find_user_by_id(user_id: str, data_dir: str | None) -> User | None:
    for user in load_users(data_dir):
        if user.id == user_id:
            return user
    return None


def _purge_expired(sessions: list[Session], now: str | None) -> list[Session]:
    return [s for s in sessions if not is_expired(s.expiresAt, now)]


def login(username: str, password: str, data_dir: str | None = None, now: str | None = None) -> dict:
    if not isinstance(username, str) or not isinstance(password, str):
        raise AppError(400, "invalid_credentials", "用户名或密码非法")
    if not username.strip() or not password:
        raise AppError(400, "invalid_credentials", "用户名或密码不能为空")

    user = _find_user_by_username(username.strip(), data_dir)
    if user is None or user.password != password:
        raise AppError(400, "invalid_credentials", "用户名或密码错误")

    current = now_iso(now)
    sessions = _purge_expired(load_sessions(data_dir), now)
    token = secrets.token_hex(16)
    session = Session(
        token=token,
        userId=user.id,
        role=user.role,
        createdAt=current,
        expiresAt=add_hours(now, SESSION_TTL_HOURS),
    )
    sessions.append(session)
    save_sessions(sessions, data_dir)

    return {
        "token": token,
        "user": user.public_dict(),
        "role": user.role,
        "defaultHome": role_home(user.role),
        "menu": role_menu(user.role),
    }


def logout(token: str, data_dir: str | None = None) -> dict:
    if not isinstance(token, str) or not token.strip():
        raise AppError(401, "unauthorized", "未登录")
    sessions = load_sessions(data_dir)
    remaining = [s for s in sessions if s.token != token]
    if len(remaining) == len(sessions):
        raise AppError(401, "unauthorized", "会话不存在或已失效")
    save_sessions(remaining, data_dir)
    return {"ok": True}


def _resolve_session(token: str, data_dir: str | None, now: str | None) -> tuple[Session, User]:
    if not isinstance(token, str) or not token.strip():
        raise AppError(401, "unauthorized", "未登录")
    sessions = load_sessions(data_dir)
    session = next((s for s in sessions if s.token == token), None)
    if session is None:
        raise AppError(401, "unauthorized", "会话不存在或已失效")
    if is_expired(session.expiresAt, now):
        save_sessions([s for s in sessions if s.token != token], data_dir)
        raise AppError(401, "unauthorized", "会话已过期")
    user = _find_user_by_id(session.userId, data_dir)
    if user is None:
        raise AppError(401, "unauthorized", "用户不存在")
    return session, user


def get_me(token: str, data_dir: str | None = None, now=None) -> dict:
    _session, user = _resolve_session(token, data_dir, now)
    return MeResponse(
        role=user.role,
        defaultHome=role_home(user.role),
        menu=role_menu(user.role),
    ).to_dict()


def require_role(token: str, allowed_roles: list[str], data_dir: str | None = None) -> dict:
    _session, user = _resolve_session(token, data_dir, None)
    allowed = [validate_role(r) for r in (allowed_roles or [])]
    if user.role not in allowed:
        raise AppError(403, "forbidden", "无权访问该资源")
    return user.public_dict()


def role_home(role: str) -> str:
    validate_role(role)
    return ROLE_HOME[role]


def role_menu(role: str) -> list[str]:
    validate_role(role)
    return list(ROLE_MENU[role])


def _nav_items(role: str) -> str:
    labels = ROLE_TEXTS[role]
    return "\n".join(f'      <li class="nav-item">{label}</li>' for label in labels)


def render_role_page(role: str) -> str:
    validate_role(role)
    title = ROLE_TITLES[role]
    home = ROLE_HOME[role]
    menu = role_menu(role)
    menu_json = ", ".join(f'"{m}"' for m in menu)
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <title>{title}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 0; padding: 24px; background: #f6f8fa; }}
    header {{ display: flex; justify-content: space-between; align-items: center; }}
    nav ul {{ list-style: none; display: flex; gap: 16px; padding: 0; }}
    .nav-item {{ padding: 6px 12px; background: #fff; border-radius: 6px; border: 1px solid #d0d7de; }}
    main {{ margin-top: 24px; background: #fff; padding: 16px; border-radius: 8px; }}
  </style>
</head>
<body data-role="{role}" data-home="{home}">
  <header>
    <h1>{title}</h1>
    <button id="logout-btn" type="button">退出登录</button>
  </header>
  <nav>
    <ul>
{_nav_items(role)}
    </ul>
  </nav>
  <main>
    <p>当前角色：{role}</p>
    <p>默认首页：{home}</p>
    <p>菜单：{menu_json}</p>
  </main>
  <script>
    document.getElementById('logout-btn').addEventListener('click', async function () {{
      await fetch('/api/auth/logout', {{ method: 'POST', credentials: 'same-origin' }});
      window.location.href = '/';
    }});
  </script>
</body>
</html>
"""


def me(token, data_dir=None, now=None):
    return get_me(token, data_dir, now)


def _response(fn, *args):
    try:
        return 200, fn(*args)
    except AppError as exc:
        return exc.status, {"error": exc.code, "message": exc.message}


def handle_login_request(body, data_dir=None, now=None):
    if not isinstance(body, dict):
        return 400, {"error": "invalid_body"}
    return _response(login, body.get("username"), body.get("password"), data_dir, now)


def handle_logout_request(token, data_dir=None, now=None):
    return _response(logout, token, data_dir)


def handle_me_request(token, data_dir=None, now=None):
    return _response(me, token, data_dir, now)


def handle_role_page_request(role: str, token: str, data_dir: str | None = None) -> str:
    require_role(token, [role], data_dir)
    return render_role_page(role)


def list_roles() -> list[str]:
    return list(ROLES)
