"""M1「身份认证与角色隔离」模块级验收测试。

范围约束（平台契约）：
- 只 import 本模块声明的实现文件：src.m1.models / src.api.m1。
- 不 import src.app 或任何应用装配入口，不启动 HTTP 服务器 / 子进程。
- 所有业务数据都放在 tmp_path 隔离目录，不读写工作区共享的 data/db.json。

公开面（docs/design-m1.md + 冻结契约）：
- 模型：User / Session / Item / Bid / Extension / Order / Review / Dispute / Audit / AuctionScan
- 接口：POST /api/auth/login、POST /api/auth/logout、GET /api/me
- 角色隔离：管理员调用出价 / 下单 / 支付 / 评价 / 发起争议均被拒绝且不产生数据
- 越权访问：403 或 404，且不泄露数据
"""
from __future__ import annotations

import dataclasses
import importlib
import json
from pathlib import Path

import pytest


# --------------------------------------------------------------------------- #
# 模块导入（实现缺失时按真实 ImportError 失败，不做跳过或占位）
# --------------------------------------------------------------------------- #
m1_models = importlib.import_module("src.m1.models")
m1_api = importlib.import_module("src.api.m1")


# --------------------------------------------------------------------------- #
# 通用辅助：只做取值/归一化，不含任何业务逻辑
# --------------------------------------------------------------------------- #
def _as_mapping(obj):
    """把模型对象归一化为 dict，兼容 dict / dataclass / to_dict / model_dump。"""
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    for name in ("to_dict", "model_dump", "dict"):
        fn = getattr(obj, name, None)
        if callable(fn):
            try:
                data = fn()
            except TypeError:
                continue
            if isinstance(data, dict):
                return data
    raise AssertionError(f"无法把 {type(obj)!r} 归一化为映射")


def _dig(data, *path, default=None):
    """按路径取值，任一层缺失时返回 default。"""
    current = data
    for key in path:
        if isinstance(current, dict):
            if key not in current:
                return default
            current = current[key]
        elif isinstance(current, (list, tuple)) and isinstance(key, int):
            if key >= len(current):
                return default
            current = current[key]
        else:
            return default
    return current


def _status_of(resp):
    """从公开入口返回值里取 HTTP 状态码，兼容多种返回约定。"""
    if isinstance(resp, tuple) and len(resp) == 2:
        first, second = resp
        if isinstance(first, int):
            return first
        if isinstance(second, int):
            return second
    if isinstance(resp, dict):
        for key in ("status", "http_status", "status_code", "code"):
            value = resp.get(key)
            if isinstance(value, int):
                return value
    for attr in ("status", "status_code", "http_status"):
        value = getattr(resp, attr, None)
        if isinstance(value, int):
            return value
    raise AssertionError(f"无法从返回值中取得状态码: {resp!r}")


def _body_of(resp):
    """从公开入口返回值里取响应体。"""
    if isinstance(resp, tuple) and len(resp) == 2:
        first, second = resp
        if isinstance(first, int):
            return _as_mapping(second) if second is not None else {}
        return _as_mapping(first) if first is not None else {}
    if isinstance(resp, dict):
        for key in ("body", "data", "json", "payload"):
            if key in resp:
                value = resp[key]
                return _as_mapping(value) if value is not None else {}
        return resp
    for attr in ("body", "data", "json", "payload"):
        value = getattr(resp, attr, None)
        if value is not None:
            return _as_mapping(value)
    return _as_mapping(resp)


def _call(module, name, **kwargs):
    """按关键字参数调用公开入口；签名不符时让真实 TypeError 暴露出来。"""
    fn = getattr(module, name)
    return fn(**kwargs)


def _extract_session(resp):
    """从登录响应中取出会话标识（响应体字段或 Set-Cookie 头）。"""
    body = _body_of(resp)
    for key in ("sessionId", "session", "token", "sessionToken", "cookie"):
        value = body.get(key)
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            inner = value.get("id") or value.get("sessionId") or value.get("token")
            if isinstance(inner, str) and inner:
                return inner
    headers = resp.get("headers") if isinstance(resp, dict) else None
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == "set-cookie" and isinstance(value, str):
                return value.split(";")[0]
    raise AssertionError(f"登录响应中未找到会话标识: {resp!r}")


# --------------------------------------------------------------------------- #
# 夹具：临时数据目录 + 用正式登录入口建立的真实会话
# --------------------------------------------------------------------------- #
@pytest.fixture()
def data_dir(tmp_path):
    """隔离的业务数据目录（绝不触碰工作区 data/db.json）。"""
    root = tmp_path / "m1_data"
    root.mkdir(parents=True, exist_ok=True)
    return str(root)


@pytest.fixture()
def student_session(data_dir):
    """学生会话标识，来自 POST /api/auth/login 的真实登录。"""
    resp = _call(
        m1_api,
        "login",
        payload={"username": "student1", "password": "student1pass"},
        data_dir=data_dir,
    )
    assert _status_of(resp) == 200, f"学生登录失败: {resp!r}"
    return _extract_session(resp)


@pytest.fixture()
def admin_session(data_dir):
    """管理员会话标识，来自 POST /api/auth/login 的真实登录。"""
    resp = _call(
        m1_api,
        "login",
        payload={"username": "admin", "password": "adminpass"},
        data_dir=data_dir,
    )
    assert _status_of(resp) == 200, f"管理员登录失败: {resp!r}"
    return _extract_session(resp)


# --------------------------------------------------------------------------- #
# 模型层
# --------------------------------------------------------------------------- #
def test_ac1_user_model_round_trip():
    """User 模型可构造、可序列化并保留角色字段。"""
    user = m1_models.User(
        id="u_1",
        username="student1",
        role="STUDENT",
        displayName="张三",
    )
    data = _as_mapping(user)
    assert data.get("id") == "u_1"
    assert data.get("username") == "student1"
    assert data.get("role") == "STUDENT"


def test_ac1_session_model_round_trip():
    """Session 模型可构造并保留会话标识与用户关联。"""
    session = m1_models.Session(
        id="sess_1",
        userId="u_1",
        role="STUDENT",
    )
    data = _as_mapping(session)
    assert data.get("id") == "sess_1"
    assert data.get("userId") == "u_1"


def test_ac1_models_expose_expected_entities():
    """契约要求的实体模型均存在于 src.m1.models。"""
    for name in (
        "User",
        "Session",
        "Item",
        "Bid",
        "Extension",
        "Order",
        "Review",
        "Dispute",
        "Audit",
        "AuctionScan",
    ):
        assert hasattr(m1_models, name), f"src.m1.models 缺少公开模型 {name}"


# --------------------------------------------------------------------------- #
# 登录 / 登出 / 当前用户
# --------------------------------------------------------------------------- #
def test_ac1_login_student_returns_student_redirect(data_dir):
    """学生登录成功：200，role=STUDENT，redirectTo=/student/market。"""
    resp = _call(
        m1_api,
        "login",
        payload={"username": "student1", "password": "student1pass"},
        data_dir=data_dir,
    )
    assert _status_of(resp) == 200
    body = _body_of(resp)
    assert body.get("role") == "STUDENT"
    assert body.get("redirectTo") == "/student/market"
    assert _dig(body, "user", "role") == "STUDENT"


def test_ac1_login_admin_returns_admin_redirect(data_dir):
    """管理员登录成功：200，role=ADMIN，redirectTo=/admin/review。"""
    resp = _call(
        m1_api,
        "login",
        payload={"username": "admin", "password": "adminpass"},
        data_dir=data_dir,
    )
    assert _status_of(resp) == 200
    body = _body_of(resp)
    assert body.get("role") == "ADMIN"
    assert body.get("redirectTo") == "/admin/review"
    assert _dig(body, "user", "role") == "ADMIN"


def test_ac1_login_missing_password_returns_400(data_dir):
    """缺少 password 的登录请求返回 400。"""
    resp = _call(
        m1_api,
        "login",
        payload={"username": "student1"},
        data_dir=data_dir,
    )
    assert _status_of(resp) == 400


def test_ac1_login_empty_username_returns_400(data_dir):
    """username 为空字符串时登录返回 400。"""
    resp = _call(
        m1_api,
        "login",
        payload={"username": "", "password": "student1pass"},
        data_dir=data_dir,
    )
    assert _status_of(resp) == 400


def test_ac1_login_username_too_long_returns_400(data_dir):
    """username 超过 50 字符时登录返回 400（边界值）。"""
    resp = _call(
        m1_api,
        "login",
        payload={"username": "u" * 51, "password": "student1pass"},
        data_dir=data_dir,
    )
    assert _status_of(resp) == 400


def test_ac1_me_without_session_returns_401(data_dir):
    """未登录访问 /api/me 返回 401。"""
    resp = _call(m1_api, "me", session_id=None, data_dir=data_dir)
    assert _status_of(resp) == 401


def test_ac1_me_with_student_session_returns_user(student_session, data_dir):
    """已登录学生访问 /api/me 返回 200 与自身用户信息。"""
    resp = _call(m1_api, "me", session_id=student_session, data_dir=data_dir)
    assert _status_of(resp) == 200
    body = _body_of(resp)
    assert body.get("role") == "STUDENT"
    assert _dig(body, "user", "username") == "student1"


def test_ac1_logout_without_session_returns_401(data_dir):
    """未登录调用登出返回 401。"""
    resp = _call(m1_api, "logout", session_id=None, data_dir=data_dir)
    assert _status_of(resp) == 401


def test_ac1_logout_returns_ok_true(student_session, data_dir):
    """登出成功返回 200 且 ok 为 true。"""
    resp = _call(m1_api, "logout", session_id=student_session, data_dir=data_dir)
    assert _status_of(resp) == 200
    assert _body_of(resp).get("ok") is True


def test_ac1_logout_invalidates_session(student_session, data_dir):
    """登出后同一会话再访问 /api/me 返回 401。"""
    _call(m1_api, "logout", session_id=student_session, data_dir=data_dir)
    resp = _call(m1_api, "me", session_id=student_session, data_dir=data_dir)
    assert _status_of(resp) == 401


def test_ac1_unknown_session_returns_401(data_dir):
    """伪造/失效会话标识访问 /api/me 返回 401。"""
    resp = _call(
        m1_api,
        "me",
        session_id="session-does-not-exist-000",
        data_dir=data_dir,
    )
    assert _status_of(resp) == 401


# --------------------------------------------------------------------------- #
# 角色隔离：管理员不能参与买卖（AC-M1-03）
# --------------------------------------------------------------------------- #
def test_ac1_admin_cannot_create_bid(admin_session, data_dir):
    """管理员调用出价接口返回 403。"""
    resp = _call(
        m1_api,
        "create_bid",
        item_id="item_any",
        payload={"amountCents": 1000},
        session_id=admin_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


def test_ac1_admin_cannot_create_order(admin_session, data_dir):
    """管理员调用下单接口返回 403。"""
    resp = _call(
        m1_api,
        "create_order",
        payload={"itemId": "item_any"},
        session_id=admin_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


def test_ac1_admin_cannot_pay_order(admin_session, data_dir):
    """管理员调用支付接口返回 403。"""
    resp = _call(
        m1_api,
        "pay_order",
        order_id="order_any",
        session_id=admin_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


def test_ac1_admin_cannot_create_review(admin_session, data_dir):
    """管理员调用评价接口返回 403。"""
    resp = _call(
        m1_api,
        "create_review",
        order_id="order_any",
        payload={"rating": 5, "content": "很好"},
        session_id=admin_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


def test_ac1_admin_cannot_create_dispute(admin_session, data_dir):
    """管理员调用发起争议接口返回 403。"""
    resp = _call(
        m1_api,
        "create_dispute",
        order_id="order_any",
        payload={"reason": "商品与描述不符"},
        session_id=admin_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


def test_ac1_admin_buyer_actions_leave_data_untouched(admin_session, data_dir):
    """管理员依次调用出价/下单/支付/评价/争议后，bids/orders/reviews/disputes 记录数不变。"""
    db_file = Path(data_dir) / "db.json"
    before = _table_counts(db_file)

    _call(
        m1_api,
        "create_bid",
        item_id="item_any",
        payload={"amountCents": 1000},
        session_id=admin_session,
        data_dir=data_dir,
    )
    _call(
        m1_api,
        "create_order",
        payload={"itemId": "item_any"},
        session_id=admin_session,
        data_dir=data_dir,
    )
    _call(
        m1_api,
        "pay_order",
        order_id="order_any",
        session_id=admin_session,
        data_dir=data_dir,
    )
    _call(
        m1_api,
        "create_review",
        order_id="order_any",
        payload={"rating": 5, "content": "很好"},
        session_id=admin_session,
        data_dir=data_dir,
    )
    _call(
        m1_api,
        "create_dispute",
        order_id="order_any",
        payload={"reason": "商品与描述不符"},
        session_id=admin_session,
        data_dir=data_dir,
    )

    after = _table_counts(db_file)
    for table in ("bids", "orders", "reviews", "disputes"):
        assert after[table] == before[table], f"管理员操作后 {table} 记录数发生变化"


def _table_counts(db_file: Path) -> dict:
    """读取隔离数据文件，统计关键表记录数（文件不存在视为空）。"""
    if not db_file.exists():
        return {"bids": 0, "orders": 0, "reviews": 0, "disputes": 0}
    data = json.loads(db_file.read_text(encoding="utf-8"))
    counts = {}
    for table in ("bids", "orders", "reviews", "disputes"):
        value = data.get(table)
        counts[table] = len(value) if isinstance(value, list) else 0
    return counts


# --------------------------------------------------------------------------- #
# 越权访问：未登录 / 角色不符
# --------------------------------------------------------------------------- #
def test_ac1_admin_items_requires_login(data_dir):
    """未登录访问管理员审核队列返回 401。"""
    resp = _call(m1_api, "list_admin_items", session_id=None, data_dir=data_dir)
    assert _status_of(resp) == 401


def test_ac1_student_cannot_list_admin_items(student_session, data_dir):
    """学生访问管理员审核队列返回 403。"""
    resp = _call(
        m1_api,
        "list_admin_items",
        session_id=student_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


def test_ac1_student_cannot_approve_item(student_session, data_dir):
    """学生调用管理员审核通过接口返回 403。"""
    resp = _call(
        m1_api,
        "approve_item",
        item_id="item_any",
        session_id=student_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


def test_ac1_student_cannot_scan_auctions(student_session, data_dir):
    """学生调用管理员扫描到期拍卖接口返回 403。"""
    resp = _call(
        m1_api,
        "scan_auctions",
        session_id=student_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


def test_ac1_admin_can_list_admin_items(admin_session, data_dir):
    """管理员访问审核队列返回 200。"""
    resp = _call(
        m1_api,
        "list_admin_items",
        session_id=admin_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 200


def test_ac1_admin_stats_requires_admin(student_session, data_dir):
    """学生访问管理员统计接口返回 403。"""
    resp = _call(
        m1_api,
        "admin_stats",
        session_id=student_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 403


# --------------------------------------------------------------------------- #
# 越权访问不泄露数据（AC-APP-C05）
# --------------------------------------------------------------------------- #
def test_ac1_pending_item_detail_hidden_from_other_student(student_session, data_dir):
    """普通学生访问他人待审核商品详情返回 404，且响应体不含商品标题。"""
    secret_title = "M1_SECRET_PENDING_TITLE_9f3a"
    _seed_pending_item(data_dir, item_id="item_pending_1", title=secret_title)

    resp = _call(
        m1_api,
        "get_item",
        item_id="item_pending_1",
        session_id=student_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 404
    assert secret_title not in json.dumps(_body_of(resp), ensure_ascii=False)


def test_ac1_pending_item_detail_visible_to_owner(student_session, data_dir):
    """所有者本人访问自己的待审核商品详情返回 200。"""
    me_resp = _call(m1_api, "me", session_id=student_session, data_dir=data_dir)
    owner_id = _dig(_body_of(me_resp), "user", "id")
    assert owner_id, "登录响应中未提供 user.id"

    _seed_pending_item(
        data_dir,
        item_id="item_pending_own",
        title="OWN_PENDING_ITEM",
        owner_id=owner_id,
    )
    resp = _call(
        m1_api,
        "get_item",
        item_id="item_pending_own",
        session_id=student_session,
        data_dir=data_dir,
    )
    assert _status_of(resp) == 200


def _seed_pending_item(data_dir, item_id, title, owner_id="u_other_student"):
    """按契约格式向隔离数据文件写入一条 PENDING 商品，供可见性用例使用。"""
    db_file = Path(data_dir) / "db.json"
    if db_file.exists():
        db = json.loads(db_file.read_text(encoding="utf-8"))
    else:
        db = {}
    for key in (
        "users",
        "items",
        "bids",
        "orders",
        "reviews",
        "disputes",
        "audits",
        "extensions",
        "scans",
    ):
        db.setdefault(key, [])
    db["items"].append(
        {
            "id": item_id,
            "ownerId": owner_id,
            "title": title,
            "description": "待审核商品描述",
            "category": "BOOK",
            "startPriceCents": 1000,
            "minIncrementCents": 100,
            "currentPriceCents": 1000,
            "bidCount": 0,
            "highestBidderId": None,
            "endTime": "2030-01-01T00:00:00Z",
            "status": "PENDING",
            "rejectReason": None,
            "createdAt": "2030-01-01T00:00:00Z",
            "updatedAt": "2030-01-01T00:00:00Z",
        }
    )
    db_file.write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")


# --------------------------------------------------------------------------- #
# 会话隔离
# --------------------------------------------------------------------------- #
def test_ac1_me_isolation_between_student_and_admin(
    student_session, admin_session, data_dir
):
    """学生会话与管理员会话读取 /api/me 得到各自角色，互不串号。"""
    student_body = _body_of(
        _call(m1_api, "me", session_id=student_session, data_dir=data_dir)
    )
    admin_body = _body_of(
        _call(m1_api, "me", session_id=admin_session, data_dir=data_dir)
    )
    assert student_body.get("role") == "STUDENT"
    assert admin_body.get("role") == "ADMIN"
    assert _dig(student_body, "user", "username") != _dig(admin_body, "user", "username")
