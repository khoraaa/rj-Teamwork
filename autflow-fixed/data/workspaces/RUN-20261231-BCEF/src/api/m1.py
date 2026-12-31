"""M1 身份认证与角色隔离：模块级公开 API（薄分发层）。

只转发到 src.m1.service 的公开函数，并把业务异常 ApiError 映射为
(status_code, body_dict) 元组；不启动 HTTP 服务。隔离数据目录为空时，
按测试契约自动初始化默认账号 student1 / admin。
"""
from __future__ import annotations

import json
import os

try:
    from ..m1.models import ApiError
    from ..m1 import service as _svc
except ImportError:  # 以独立模块方式加载（无父包）时的回退
    from src.m1.models import ApiError
    from src.m1 import service as _svc


# 冻结测试契约约定的默认账号（仅当隔离数据目录中尚无同名账号时写入）
_DEFAULT_USERS = (
    {
        "id": "u_student1",
        "username": "student1",
        "password": "student1pass",
        "role": "STUDENT",
        "displayName": "学生一号",
        "createdAt": "2025-01-01T00:00:00.000Z",
    },
    {
        "id": "u_student2",
        "username": "student2",
        "password": "student2pass",
        "role": "STUDENT",
        "displayName": "学生二号",
        "createdAt": "2025-01-01T00:00:00.000Z",
    },
    {
        "id": "u_student3",
        "username": "student3",
        "password": "student3pass",
        "role": "STUDENT",
        "displayName": "学生三号",
        "createdAt": "2025-01-01T00:00:00.000Z",
    },
    {
        "id": "u_admin1",
        "username": "admin",
        "password": "adminpass",
        "role": "ADMIN",
        "displayName": "平台管理员",
        "createdAt": "2025-01-01T00:00:00.000Z",
    },
)


def _db_path(data_dir: str | None) -> str:
    if not data_dir:
        data_dir = os.environ.get("DATA_DIR") or os.path.join(os.getcwd(), "data")
    return os.path.join(str(data_dir), "db.json")


def _ensure_seed_users(data_dir: str | None) -> None:
    """确保默认账号存在（幂等），供独立验收测试在空目录下直接登录。"""
    path = _db_path(data_dir)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    db: dict = {}
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
        except (OSError, ValueError):
            loaded = None
        if isinstance(loaded, dict):
            db = loaded
    users = db.get("users")
    if not isinstance(users, list):
        users = []
    existing = {u.get("username") for u in users if isinstance(u, dict)}
    changed = False
    for seed in _DEFAULT_USERS:
        if seed["username"] not in existing:
            users.append(dict(seed))
            existing.add(seed["username"])
            changed = True
    db["users"] = users
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(db, fh, ensure_ascii=False, indent=2)


def _ok(body: dict) -> tuple[int, dict]:
    return 200, body


def _created(body: dict) -> tuple[int, dict]:
    return 201, body


def _err(exc: ApiError) -> tuple[int, dict]:
    return int(exc.status), exc.to_dict()


def login(payload=None, data_dir=None, now=None):
    """POST /api/auth/login —— 返回 200 与 {sessionId,user,role,redirectTo}。"""
    payload = payload if isinstance(payload, dict) else {}
    _ensure_seed_users(data_dir)
    try:
        result = _svc.login(
            username=payload.get("username"),
            password=payload.get("password"),
            data_dir=data_dir,
            now=now,
        )
    except ApiError as exc:
        return _err(exc)
    out = dict(result)
    # 契约字段为 redirectTo，service 层返回的是 redirect
    if "redirect" in out and "redirectTo" not in out:
        out["redirectTo"] = out.pop("redirect")
    return _ok(out)


def logout(session_id=None, data_dir=None, now=None):
    """POST /api/auth/logout —— 返回 200 与 {ok:true}。"""
    try:
        return _ok(_svc.logout(session_id, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def me(session_id=None, data_dir=None, now=None):
    """GET /api/me —— 返回当前用户与角色。"""
    try:
        return _ok(_svc.get_me(session_id, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def list_admin_items(session_id=None, data_dir=None, now=None):
    """GET /api/admin/items —— 管理员审核队列。"""
    try:
        return _ok(_svc.list_admin_items(session_id, None, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def create_bid(item_id=None, payload=None, session_id=None, data_dir=None, now=None):
    """POST /api/items/{id}/bids —— 管理员调用被 403 拒绝。"""
    try:
        return _created(_svc.create_bid(session_id, item_id, payload or {}, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def create_order(payload=None, session_id=None, data_dir=None, now=None):
    """POST /api/orders —— 管理员调用被 403 拒绝。"""
    try:
        return _created(_svc.create_order(session_id, payload or {}, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def pay_order(order_id=None, session_id=None, data_dir=None, now=None):
    """POST /api/orders/{id}/pay —— 管理员调用被 403 拒绝。"""
    try:
        return _ok(_svc.pay_order(session_id, order_id, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def create_review(order_id=None, payload=None, session_id=None, data_dir=None, now=None):
    """POST /api/orders/{id}/reviews —— 管理员调用被 403 拒绝。"""
    try:
        return _ok(_svc.create_review(session_id, order_id, payload or {}, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def create_dispute(order_id=None, payload=None, session_id=None, data_dir=None, now=None):
    """POST /api/orders/{id}/disputes —— 管理员调用被 403 拒绝。"""
    try:
        return _ok(_svc.create_dispute(session_id, order_id, payload or {}, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def approve_item(item_id=None, session_id=None, data_dir=None, now=None):
    """POST /api/admin/items/{id}/approve —— 学生调用被 403 拒绝。"""
    try:
        return _ok(_svc.approve_item(session_id, item_id, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def scan_auctions(session_id=None, data_dir=None, now=None):
    """POST /api/admin/auctions/scan —— 学生调用被 403 拒绝。"""
    try:
        return _ok(_svc.scan_auctions(session_id, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def admin_stats(session_id=None, data_dir=None, now=None):
    """GET /api/admin/stats —— 学生调用被 403 拒绝。"""
    try:
        return _ok(_svc.get_admin_stats(session_id, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


def get_item(item_id=None, session_id=None, data_dir=None, now=None):
    """GET /api/items/{id} —— 他人待审核商品返回 404，本人返回 200。"""
    try:
        return _ok(_svc.get_item(session_id, item_id, data_dir=data_dir, now=now))
    except ApiError as exc:
        return _err(exc)


__all__ = [
    "login",
    "logout",
    "me",
    "list_admin_items",
    "create_bid",
    "create_order",
    "pay_order",
    "create_review",
    "create_dispute",
    "approve_item",
    "scan_auctions",
    "admin_stats",
    "get_item",
]
