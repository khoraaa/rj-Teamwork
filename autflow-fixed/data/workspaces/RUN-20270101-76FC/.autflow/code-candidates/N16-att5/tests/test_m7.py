"""M7「统计、审计与平台管理」模块级验收测试（冻结版，不启动应用服务）。

被测模块公开协议（人工冻结）：
    src.m7.service.get_stats_overview(actor: dict, data_dir: str | None = None, now: str | None = None) -> dict
    src.m7.service.list_audit_logs(actor: dict, data_dir: str | None = None) -> dict
    src.m7.service.list_tenants(actor: dict, data_dir: str | None = None) -> dict

数据格式（共享 JSON 存储契约）：
    <data_dir>/tickets.json  工单对象数组（tenant_id/status/created_by/first_response_due_at/...）
    <data_dir>/tenants.json  租户对象数组（id/name）
    <data_dir>/audit.json    审计条目数组（tenant_id/action/actor_id/ticket_id/created_at）

本文件只 import 本模块声明的实现文件 src.m7.service，不 import 其它模块实现，
也不启动应用、不读写工作区真实 data/ 目录。
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from src.m7.service import get_stats_overview, list_audit_logs, list_tenants

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
ALL_STATUSES = ("new", "open", "pending", "resolved", "closed")
BEFORE_ALL = "2025-01-05T00:00:00Z"
AFTER_ALL = "2025-01-10T12:00:00Z"


# ---------------------------------------------------------------------------
# 通用辅助（不做任何业务逻辑，只做返回模型兼容读取与临时数据落盘）
# ---------------------------------------------------------------------------


def _as_dict(value: Any) -> dict:
    """把公开接口返回值统一读成 dict（兼容 dict / to_dict / model_dump / dataclass）。"""
    if isinstance(value, dict):
        return value
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return value.to_dict()
    if hasattr(value, "model_dump") and callable(value.model_dump):
        return value.model_dump()
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    raise AssertionError(f"公开接口返回了无法识别的类型: {type(value)!r}")


def _actor(role: str, tenant_id: str, user_id: str) -> dict:
    return {"id": user_id, "user_id": user_id, "tenant_id": tenant_id, "role": role}


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _ticket(
    ticket_id: str,
    tenant_id: str,
    status: str,
    *,
    title: str | None = None,
    created_by: str = "emp-1",
    priority: str = "P1",
    first_response_due_at: str = "2025-01-06T09:30:00Z",
    resolution_due_at: str = "2025-01-06T13:00:00Z",
    first_response_at: str | None = None,
    resolution_at: str | None = None,
) -> dict:
    return {
        "id": ticket_id,
        "tenant_id": tenant_id,
        "title": title if title is not None else f"title-{ticket_id}",
        "description": f"description-{ticket_id}",
        "priority": priority,
        "status": status,
        "created_by": created_by,
        "assignee_id": None,
        "version": 1,
        "first_response_due_at": first_response_due_at,
        "resolution_due_at": resolution_due_at,
        "first_response_at": first_response_at,
        "resolution_at": resolution_at,
        "created_at": "2025-01-06T08:00:00Z",
        "updated_at": "2025-01-06T08:00:00Z",
    }


def _default_tickets() -> list[dict]:
    return [
        _ticket("tkt-a-new", TENANT_A, "new"),
        _ticket(
            "tkt-a-open",
            TENANT_A,
            "open",
            first_response_due_at="2025-01-06T10:00:00Z",
            resolution_due_at="2025-01-06T18:00:00Z",
            first_response_at="2025-01-06T09:20:00Z",
        ),
        _ticket(
            "tkt-a-resolved",
            TENANT_A,
            "resolved",
            first_response_at="2025-01-06T09:10:00Z",
            resolution_at="2025-01-06T11:00:00Z",
        ),
        _ticket(
            "tkt-b-secret",
            TENANT_B,
            "new",
            title="tenant-b-secret",
            created_by="emp-b",
        ),
    ]


def _default_tenants() -> list[dict]:
    return [
        {"id": TENANT_A, "name": "Tenant A"},
        {"id": TENANT_B, "name": "Tenant B"},
    ]


def _default_audit() -> list[dict]:
    return [
        {
            "tenant_id": TENANT_A,
            "action": "ASSIGN",
            "actor_id": "agent-1",
            "ticket_id": "tkt-a-open",
            "created_at": "2025-01-06T09:25:00Z",
        },
        {
            "tenant_id": TENANT_A,
            "action": "RESOLVE",
            "actor_id": "agent-1",
            "ticket_id": "tkt-a-resolved",
            "created_at": "2025-01-06T11:00:00Z",
        },
        {
            "tenant_id": TENANT_B,
            "action": "ASSIGN",
            "actor_id": "agent-b",
            "ticket_id": "tkt-b-secret",
            "created_at": "2025-01-06T09:40:00Z",
        },
    ]


def _seed(
    base: Path,
    *,
    tickets: list[dict] | None = None,
    tenants: list[dict] | None = None,
    audit: list[dict] | None = None,
) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    _write_json(base / "tickets.json", _default_tickets() if tickets is None else tickets)
    _write_json(base / "tenants.json", _default_tenants() if tenants is None else tenants)
    _write_json(base / "audit.json", _default_audit() if audit is None else audit)
    return base


def _assert_forbidden(call) -> None:
    """越权调用应被拒绝：抛 FORBIDDEN 业务异常，或返回 error.code=FORBIDDEN 的 JSON。"""
    try:
        result = call()
    except Exception as exc:  # 业务错误类型（ServiceError 家族）允许在此抛出
        code = getattr(exc, "code", None)
        status = getattr(exc, "http_status", None)
        if status is None:
            status = getattr(exc, "status_code", None)
        assert code == "FORBIDDEN" or status == 403, f"越权调用应返回 FORBIDDEN，实际抛出 {exc!r}"
        return
    payload = _as_dict(result)
    error = payload.get("error")
    assert isinstance(error, dict) and error.get("code") == "FORBIDDEN", (
        f"越权调用应返回 error.code=FORBIDDEN，实际返回 {payload!r}"
    )


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return _seed(tmp_path / "data")


@pytest.fixture
def tenant_admin() -> dict:
    return _actor("tenant_admin", TENANT_A, "admin-a")


@pytest.fixture
def platform_admin() -> dict:
    return _actor("platform_admin", "platform", "platform-1")


# ---------------------------------------------------------------------------
# 统计概览（AC-M7-01）
# ---------------------------------------------------------------------------


# acceptance: AC-M7-01
def test_ac1_stats_overview_total_counts_only_own_tenant(data_dir, tenant_admin):
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(data_dir), now=BEFORE_ALL))
    assert stats["total"] == 3


# acceptance: AC-M7-01
def test_ac1_stats_overview_by_status_has_all_five_keys(data_dir, tenant_admin):
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(data_dir), now=BEFORE_ALL))
    by_status = stats["by_status"]
    assert isinstance(by_status, dict)
    for status in ALL_STATUSES:
        assert status in by_status, f"by_status 缺少状态键 {status}"


# acceptance: AC-M7-01
def test_ac1_stats_overview_by_status_counts(data_dir, tenant_admin):
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(data_dir), now=BEFORE_ALL))
    by_status = stats["by_status"]
    assert by_status["new"] == 1
    assert by_status["open"] == 1
    assert by_status["resolved"] == 1
    assert by_status["pending"] == 0
    assert by_status["closed"] == 0


# acceptance: AC-M7-01
def test_ac1_stats_overview_sla_overdue_is_non_negative_int(data_dir, tenant_admin):
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(data_dir), now=BEFORE_ALL))
    overdue = stats["sla_overdue"]
    assert isinstance(overdue, int) and not isinstance(overdue, bool)
    assert overdue >= 0


# acceptance: AC-M7-01
def test_ac1_stats_overview_no_overdue_before_deadlines(data_dir, tenant_admin):
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(data_dir), now=BEFORE_ALL))
    assert stats["sla_overdue"] == 0


# acceptance: AC-M7-01
def test_ac1_stats_overview_counts_overdue_after_deadline(data_dir, tenant_admin):
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(data_dir), now=AFTER_ALL))
    overdue = stats["sla_overdue"]
    assert isinstance(overdue, int) and not isinstance(overdue, bool)
    assert overdue >= 1


# acceptance: AC-M7-01
def test_ac1_stats_overview_excludes_other_tenant_secret_ticket(data_dir, tenant_admin):
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(data_dir), now=BEFORE_ALL))
    serialized = json.dumps(stats, ensure_ascii=False)
    assert "tenant-b-secret" not in serialized
    assert "tkt-b-secret" not in serialized
    assert stats["total"] == 3


# acceptance: AC-M7-01
def test_ac1_stats_overview_empty_tenant_returns_zeros(tmp_path, tenant_admin):
    empty_dir = _seed(tmp_path / "empty", tickets=[], audit=[])
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(empty_dir), now=BEFORE_ALL))
    assert stats["total"] == 0
    assert stats["by_status"]["new"] == 0
    assert stats["sla_overdue"] == 0


# acceptance: AC-M7-01
def test_ac1_stats_overview_unknown_tenant_returns_zero(tmp_path):
    seeded = _seed(tmp_path / "unknown-tenant")
    ghost = _actor("tenant_admin", "tenant-zzz", "admin-z")
    stats = _as_dict(get_stats_overview(ghost, data_dir=str(seeded), now=BEFORE_ALL))
    assert stats["total"] == 0


# acceptance: AC-M7-01
def test_ac1_stats_overview_works_without_now(data_dir, tenant_admin):
    stats = _as_dict(get_stats_overview(tenant_admin, data_dir=str(data_dir)))
    assert stats["total"] == 3
    assert isinstance(stats["sla_overdue"], int)


# acceptance: AC-M7-01
def test_ac1_stats_overview_forbidden_for_employee(data_dir):
    employee = _actor("employee", TENANT_A, "emp-1")
    _assert_forbidden(lambda: get_stats_overview(employee, data_dir=str(data_dir), now=BEFORE_ALL))


# ---------------------------------------------------------------------------
# 审计日志
# ---------------------------------------------------------------------------


# acceptance: AC-M7-01
def test_ac1_audit_logs_entries_expose_required_fields(data_dir, tenant_admin):
    result = _as_dict(list_audit_logs(tenant_admin, data_dir=str(data_dir)))
    entries = result["entries"]
    assert isinstance(entries, list)
    assert len(entries) >= 2
    for entry in entries:
        entry_dict = _as_dict(entry)
        for field in ("action", "actor_id", "ticket_id", "created_at"):
            assert field in entry_dict, f"审计条目缺少字段 {field}: {entry_dict!r}"


# acceptance: AC-M7-01
def test_ac1_audit_logs_contains_assign_and_resolve(data_dir, tenant_admin):
    result = _as_dict(list_audit_logs(tenant_admin, data_dir=str(data_dir)))
    actions = {_as_dict(entry)["action"] for entry in result["entries"]}
    assert "ASSIGN" in actions
    assert "RESOLVE" in actions


# acceptance: AC-M7-01
def test_ac1_audit_logs_isolated_by_tenant(data_dir, tenant_admin):
    result = _as_dict(list_audit_logs(tenant_admin, data_dir=str(data_dir)))
    entries = [_as_dict(entry) for entry in result["entries"]]
    assert len(entries) == 2
    assert {entry["ticket_id"] for entry in entries} == {"tkt-a-open", "tkt-a-resolved"}
    assert "tkt-b-secret" not in json.dumps(result, ensure_ascii=False)


# acceptance: AC-M7-01
def test_ac1_audit_logs_empty_returns_empty_entries(tmp_path, tenant_admin):
    empty_dir = _seed(tmp_path / "audit-empty", audit=[])
    result = _as_dict(list_audit_logs(tenant_admin, data_dir=str(empty_dir)))
    assert result["entries"] == []


# acceptance: AC-M7-01
def test_ac1_audit_logs_forbidden_for_employee(data_dir):
    employee = _actor("employee", TENANT_A, "emp-1")
    _assert_forbidden(lambda: list_audit_logs(employee, data_dir=str(data_dir)))


# ---------------------------------------------------------------------------
# 平台租户列表与汇总指标（AC-M7-03）
# ---------------------------------------------------------------------------


# acceptance: AC-M7-03
def test_ac1_list_tenants_items_have_required_fields(data_dir, platform_admin):
    result = _as_dict(list_tenants(platform_admin, data_dir=str(data_dir)))
    items = [_as_dict(item) for item in result["items"]]
    assert len(items) >= 2
    for item in items:
        for field in ("id", "name", "ticket_count"):
            assert field in item, f"租户条目缺少字段 {field}: {item!r}"
    assert {item["id"] for item in items} >= {TENANT_A, TENANT_B}


# acceptance: AC-M7-03
def test_ac1_list_tenants_ticket_count_matches_tickets_file(data_dir, platform_admin):
    result = _as_dict(list_tenants(platform_admin, data_dir=str(data_dir)))
    counts = {item["id"]: item["ticket_count"] for item in (_as_dict(i) for i in result["items"])}
    assert counts[TENANT_A] == 3
    assert counts[TENANT_B] == 1


# acceptance: AC-M7-03
def test_ac1_list_tenants_response_hides_ticket_title_and_description(data_dir, platform_admin):
    result = _as_dict(list_tenants(platform_admin, data_dir=str(data_dir)))
    serialized = json.dumps(result, ensure_ascii=False)
    assert "tenant-b-secret" not in serialized
    assert "title-tkt-a-new" not in serialized
    assert "description-tkt-a-new" not in serialized


# acceptance: AC-M7-03
def test_ac1_list_tenants_forbidden_for_tenant_admin(data_dir, tenant_admin):
    _assert_forbidden(lambda: list_tenants(tenant_admin, data_dir=str(data_dir)))
