"""M6「角色权限边界与平台隔离」模块级验收测试（AC-M6-MOD / AC-1）。

只调用 docs/design-m6.md 声明的 src.m6 公开接口：
- src.m6.service.create_tenant(actor, payload, data_dir=None, now=None)
- src.m6.service.get_ticket_for_actor(actor, ticket_id, data_dir=None)
- src.m6.service.suspend_ticket(actor, ticket_id, data_dir=None, now=None)
- src.m6.service.authorize_ticket_operation(actor, ticket, operation)
错误类型来自 src.m6.models.ServiceError（按 code / status 属性断言）。
不启动应用服务、不 import 其它模块实现；数据全部落在 pytest tmp_path 临时目录。
"""

from __future__ import annotations

import dataclasses
import json
import pytest

from src.m6 import service as m6_service
from src.m6.models import ServiceError

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"

EMP1 = "user-emp1"
EMP2 = "user-emp2"
AGENT1 = "user-agent1"
AGENT2 = "user-agent2"
TADMIN = "user-tadmin"
PADMIN = "user-padmin"

TICKET_ID = "ticket-1001"
TICKET_TITLE = "employee1-private"
STATUSES = ("new", "open", "pending", "resolved", "closed")


# ---------------------------------------------------------------------------
# 通用 helper（仅做类型兼容与读取，不实现任何业务规则）
# ---------------------------------------------------------------------------


class _Actor(dict):
    """actor 映射：既有 id/user_id/tenant_id/role 键，也支持属性访问。"""

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - 属性缺失时按真实错误抛出
            raise AttributeError(name) from exc

    def to_dict(self) -> dict:
        return dict(self)


def _actor(user_id: str, tenant_id, role: str) -> _Actor:
    return _Actor(id=user_id, user_id=user_id, tenant_id=tenant_id, role=role)


def _as_dict(obj) -> dict:
    """把字典 / dataclass / 带 to_dict 的模型统一转成映射。"""
    if isinstance(obj, dict):
        return obj
    for name in ("to_dict", "model_dump", "dict"):
        fn = getattr(obj, name, None)
        if callable(fn):
            data = fn()
            if isinstance(data, dict):
                return data
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    raise AssertionError(f"无法把返回值转换为映射: {obj!r}")


def _error_code(exc: BaseException):
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        return code
    error = getattr(exc, "error", None)
    if isinstance(error, dict) and isinstance(error.get("code"), str):
        return error["code"]
    to_dict = getattr(exc, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, dict):
            inner = data.get("error")
            if isinstance(inner, dict):
                return inner.get("code")
    return None


def _error_status(exc: BaseException):
    for attr in ("status", "http_status", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    return None


def _error_text(exc: BaseException) -> str:
    parts = [str(exc), repr(getattr(exc, "message", "")), repr(getattr(exc, "details", ""))]
    to_dict = getattr(exc, "to_dict", None)
    if callable(to_dict):
        parts.append(json.dumps(to_dict(), ensure_ascii=False, default=str))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 隔离测试数据（写入 tmp_path，不触碰工作区 data/）
# ---------------------------------------------------------------------------


def _write_json(path, payload) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _ticket(ticket_id, tenant_id, created_by, assignee_id, title, description, status="open"):
    return {
        "id": ticket_id,
        "tenant_id": tenant_id,
        "title": title,
        "description": description,
        "priority": "P3",
        "status": status,
        "created_by": created_by,
        "assignee_id": assignee_id,
        "version": 1,
        "created_at": "2025-01-06T09:00:00Z",
        "updated_at": "2025-01-06T09:00:00Z",
    }


def _seed(data_dir) -> None:
    tickets = [
        _ticket(TICKET_ID, TENANT_A, EMP1, AGENT1, TICKET_TITLE, "employee1-private-desc"),
        _ticket("ticket-2002", TENANT_B, "user-b-emp", "user-b-agent", "tenant-b-secret",
                "tenant-b-secret-desc"),
    ]
    users = [
        {"id": EMP1, "tenant_id": TENANT_A, "username": "employee1", "role": "employee"},
        {"id": EMP2, "tenant_id": TENANT_A, "username": "employee2", "role": "employee"},
        {"id": AGENT1, "tenant_id": TENANT_A, "username": "agent1", "role": "agent"},
        {"id": AGENT2, "tenant_id": TENANT_A, "username": "agent2", "role": "agent"},
        {"id": TADMIN, "tenant_id": TENANT_A, "username": "tenant-admin", "role": "tenant_admin"},
        {"id": PADMIN, "tenant_id": None, "username": "platform-admin", "role": "platform_admin"},
    ]
    _write_json(data_dir / "tickets.json", tickets)
    _write_json(data_dir / "users.json", users)


@pytest.fixture()
def data_dir(tmp_path):
    _seed(tmp_path)
    return tmp_path


def _stored_ticket(data_dir, ticket_id: str) -> dict:
    payload = json.loads((data_dir / "tickets.json").read_text(encoding="utf-8"))
    for item in payload:
        if item.get("id") == ticket_id:
            return item
    raise AssertionError(f"tickets.json 中找不到工单 {ticket_id}")


# ---------------------------------------------------------------------------
# 1. 租户管理员不能创建平台租户（403 FORBIDDEN）
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_create_tenant_forbidden_for_tenant_admin(data_dir):
    actor = _actor(TADMIN, TENANT_A, "tenant_admin")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.create_tenant(actor, {"name": "illegal-tenant"}, data_dir=str(data_dir))
    assert _error_code(excinfo.value) == "FORBIDDEN"


# acceptance: AC-1
def test_ac1_create_tenant_forbidden_status_403(data_dir):
    actor = _actor(TADMIN, TENANT_A, "tenant_admin")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.create_tenant(actor, {"name": "illegal-tenant"}, data_dir=str(data_dir))
    assert _error_status(excinfo.value) == 403


# acceptance: AC-1
def test_ac1_create_tenant_allowed_for_platform_admin(data_dir):
    actor = _actor(PADMIN, None, "platform_admin")
    created = m6_service.create_tenant(
        actor, {"name": "acme-tenant"}, data_dir=str(data_dir), now="2025-01-06T09:00:00Z"
    )
    assert _as_dict(created)["name"] == "acme-tenant"


# ---------------------------------------------------------------------------
# 2. 平台管理员不能读取租户工单正文（403 FORBIDDEN 且不泄露 title）
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_platform_admin_cannot_read_ticket(data_dir):
    actor = _actor(PADMIN, None, "platform_admin")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir))
    assert _error_code(excinfo.value) == "FORBIDDEN"


# acceptance: AC-1
def test_ac1_platform_admin_read_error_status_403(data_dir):
    actor = _actor(PADMIN, None, "platform_admin")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir))
    assert _error_status(excinfo.value) == 403


# acceptance: AC-1
def test_ac1_platform_admin_read_error_hides_title(data_dir):
    actor = _actor(PADMIN, None, "platform_admin")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir))
    assert TICKET_TITLE not in _error_text(excinfo.value)


# ---------------------------------------------------------------------------
# 3. 员工不能查看同租户其他员工的工单（404 NOT_FOUND 且不泄露 title）
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_employee_cannot_read_other_employee_ticket(data_dir):
    actor = _actor(EMP2, TENANT_A, "employee")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir))
    assert _error_code(excinfo.value) == "NOT_FOUND"


# acceptance: AC-1
def test_ac1_employee_other_ticket_error_status_404(data_dir):
    actor = _actor(EMP2, TENANT_A, "employee")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir))
    assert _error_status(excinfo.value) == 404


# acceptance: AC-1
def test_ac1_employee_other_ticket_error_hides_title(data_dir):
    actor = _actor(EMP2, TENANT_A, "employee")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir))
    assert TICKET_TITLE not in _error_text(excinfo.value)


# ---------------------------------------------------------------------------
# 4. 跨租户读取返回 404（不泄露存在性）
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_cross_tenant_read_not_found(data_dir):
    actor = _actor("user-b-agent", TENANT_B, "agent")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir))
    assert _error_code(excinfo.value) == "NOT_FOUND"


# acceptance: AC-1
def test_ac1_cross_tenant_read_error_hides_title(data_dir):
    actor = _actor("user-b-agent", TENANT_B, "agent")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir))
    assert TICKET_TITLE not in _error_text(excinfo.value)


# ---------------------------------------------------------------------------
# 5. 合法可见：创建者员工 / 被指派坐席 / 本租户管理员
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_creator_employee_can_read_own_ticket(data_dir):
    actor = _actor(EMP1, TENANT_A, "employee")
    data = _as_dict(m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir)))
    assert data["id"] == TICKET_ID
    assert data["title"] == TICKET_TITLE
    assert data["status"] in STATUSES


# acceptance: AC-1
def test_ac1_assigned_agent_can_read_ticket(data_dir):
    actor = _actor(AGENT1, TENANT_A, "agent")
    data = _as_dict(m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir)))
    assert data["assignee_id"] == AGENT1


# acceptance: AC-1
def test_ac1_tenant_admin_can_read_own_tenant_ticket(data_dir):
    actor = _actor(TADMIN, TENANT_A, "tenant_admin")
    data = _as_dict(m6_service.get_ticket_for_actor(actor, TICKET_ID, data_dir=str(data_dir)))
    assert data["tenant_id"] == TENANT_A


# acceptance: AC-1
def test_ac1_unknown_ticket_id_not_found(data_dir):
    actor = _actor(TADMIN, TENANT_A, "tenant_admin")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.get_ticket_for_actor(actor, "ticket-missing", data_dir=str(data_dir))
    assert _error_code(excinfo.value) == "NOT_FOUND"


# ---------------------------------------------------------------------------
# 6. 挂起：未指派坐席 403 FORBIDDEN，被指派坐席成功
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_unassigned_agent_cannot_suspend_ticket(data_dir):
    actor = _actor(AGENT2, TENANT_A, "agent")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.suspend_ticket(actor, TICKET_ID, data_dir=str(data_dir))
    assert _error_code(excinfo.value) == "FORBIDDEN"


# acceptance: AC-1
def test_ac1_unassigned_agent_suspend_status_403(data_dir):
    actor = _actor(AGENT2, TENANT_A, "agent")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.suspend_ticket(actor, TICKET_ID, data_dir=str(data_dir))
    assert _error_status(excinfo.value) == 403


# acceptance: AC-1
def test_ac1_unassigned_agent_suspend_keeps_ticket_unchanged(data_dir):
    actor = _actor(AGENT2, TENANT_A, "agent")
    with pytest.raises(ServiceError):
        m6_service.suspend_ticket(actor, TICKET_ID, data_dir=str(data_dir))
    stored = _stored_ticket(data_dir, TICKET_ID)
    assert stored["status"] == "open"


# acceptance: AC-1
def test_ac1_assigned_agent_can_suspend_ticket(data_dir):
    actor = _actor(AGENT1, TENANT_A, "agent")
    result = m6_service.suspend_ticket(
        actor, TICKET_ID, data_dir=str(data_dir), now="2025-01-06T10:00:00Z"
    )
    assert _as_dict(result)["status"] == "pending"


# acceptance: AC-1
def test_ac1_employee_cannot_suspend_ticket(data_dir):
    actor = _actor(EMP1, TENANT_A, "employee")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.suspend_ticket(actor, TICKET_ID, data_dir=str(data_dir))
    assert _error_code(excinfo.value) == "FORBIDDEN"


# ---------------------------------------------------------------------------
# 7. authorize_ticket_operation 权限判定
# ---------------------------------------------------------------------------


# acceptance: AC-1
def test_ac1_authorize_allows_assigned_agent_suspend(data_dir):
    ticket = _stored_ticket(data_dir, TICKET_ID)
    actor = _actor(AGENT1, TENANT_A, "agent")
    snapshot = dict(ticket)
    m6_service.authorize_ticket_operation(actor, ticket, "suspend")
    assert ticket == snapshot


# acceptance: AC-1
def test_ac1_authorize_denies_unassigned_agent_suspend(data_dir):
    ticket = _stored_ticket(data_dir, TICKET_ID)
    actor = _actor(AGENT2, TENANT_A, "agent")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.authorize_ticket_operation(actor, ticket, "suspend")
    assert _error_code(excinfo.value) == "FORBIDDEN"


# acceptance: AC-1
def test_ac1_authorize_denies_platform_admin_suspend(data_dir):
    ticket = _stored_ticket(data_dir, TICKET_ID)
    actor = _actor(PADMIN, None, "platform_admin")
    with pytest.raises(ServiceError) as excinfo:
        m6_service.authorize_ticket_operation(actor, ticket, "suspend")
    assert _error_code(excinfo.value) == "FORBIDDEN"
