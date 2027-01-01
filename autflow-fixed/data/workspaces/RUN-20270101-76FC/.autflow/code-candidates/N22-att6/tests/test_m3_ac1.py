"""AC-1：M3 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只调用 M3 冻结公开接口（src.m3.service 的 service 函数与 src.m3.models.M3Error），
不导入应用装配入口，也不启动任何 HTTP 服务。
业务数据全部放在 tmp_path 隔离数据目录中，不读写工作区 data/ 下的文件。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from src.m3.models import M3Error
from src.m3.service import (
    assign_ticket,
    close_ticket,
    get_ticket,
    reopen_ticket,
    resolve_ticket,
    resume_ticket,
    suspend_ticket,
    update_ticket,
)

TENANT_ID = "tenant-a"
ADMIN_ACTOR = {
    "id": "u-admin",
    "user_id": "u-admin",
    "tenant_id": TENANT_ID,
    "role": "tenant_admin",
}
AGENT_ACTOR = {
    "id": "u-agent",
    "user_id": "u-agent",
    "tenant_id": TENANT_ID,
    "role": "agent",
}

TICKET_ID = "t-1001"
CONFLICT_TICKET_ID = "t-1002"


def _seed_ticket(ticket_id: str, status: str = "new") -> dict[str, Any]:
    """按共享工单存储契约构造一条工单对象（data/tickets.json 为工单对象数组）。"""
    return {
        "id": ticket_id,
        "title": "printer-down",
        "description": "无法打印",
        "priority": "P2",
        "status": status,
        "tenant_id": TENANT_ID,
        "created_by": "u-employee",
        "assignee_id": None,
        "version": 1,
        "first_response_due_at": "2025-01-06T10:00:00Z",
        "resolution_due_at": "2025-01-06T14:00:00Z",
        "created_at": "2025-01-06T09:00:00Z",
        "updated_at": "2025-01-06T09:00:00Z",
        "resolution_note": None,
        "resolved_at": None,
        "closed_at": None,
    }


def _error_code(exc: BaseException) -> str | None:
    """从 M3Error 提取契约错误码（优先取错误载荷中的 error.code，其次取 code 属性）。"""
    for method_name in ("to_dict", "as_dict", "model_dump", "dict"):
        method = getattr(exc, method_name, None)
        if callable(method):
            try:
                payload = method()
            except TypeError:
                continue
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, dict) and isinstance(error.get("code"), str):
                    return error["code"]
                if isinstance(payload.get("code"), str):
                    return payload["code"]
    for attr_name in ("code", "error_code"):
        value = getattr(exc, attr_name, None)
        if isinstance(value, str):
            return value
    return None


@pytest.fixture()
def data_dir(tmp_path: Path) -> str:
    """隔离数据目录：按契约写入两张 new 状态工单，供 M3 公开接口流转使用。"""
    root = tmp_path / "data"
    root.mkdir()
    tickets = [_seed_ticket(TICKET_ID), _seed_ticket(CONFLICT_TICKET_ID)]
    (root / "tickets.json").write_text(
        json.dumps(tickets, ensure_ascii=False), encoding="utf-8"
    )
    return str(root)


# acceptance: AC-1
def test_ac1_case(data_dir: str) -> None:
    """不启动应用服务，仅用 M3 公开 service 接口完成核心流转与冲突判定。"""
    # 1. 读取初始工单：new 状态、version=1
    current = get_ticket(TICKET_ID, ADMIN_ACTOR, data_dir)
    assert current["id"] == TICKET_ID
    assert current["status"] == "new"
    assert current["version"] == 1

    # 2. 租户管理员指派 -> open，且 assignee_id 记录为坐席 ID
    assigned = assign_ticket(
        TICKET_ID, ADMIN_ACTOR, data_dir, assignee_id=AGENT_ACTOR["id"],
        now="2025-01-06T09:05:00Z",
    )
    assert assigned["status"] == "open"
    assert assigned["assignee_id"] == AGENT_ACTOR["id"]
    version_after_assign = assigned["version"]
    assert version_after_assign > current["version"]

    # 3. 坐席挂起 -> pending
    suspended = suspend_ticket(
        TICKET_ID, AGENT_ACTOR, data_dir, now="2025-01-06T09:10:00Z"
    )
    assert suspended["status"] == "pending"
    assert suspended["version"] > version_after_assign

    # 4. 坐席恢复 -> open
    resumed = resume_ticket(
        TICKET_ID, AGENT_ACTOR, data_dir, now="2025-01-06T09:15:00Z"
    )
    assert resumed["status"] == "open"

    # 5. 坐席带 resolution_note 解决 -> resolved，version 恰好增加 1
    version_before_resolve = resumed["version"]
    resolved = resolve_ticket(
        TICKET_ID, AGENT_ACTOR, data_dir, resolution_note="已更换硒鼓",
        now="2025-01-06T09:20:00Z",
    )
    assert resolved["status"] == "resolved"
    assert resolved["version"] == version_before_resolve + 1

    # 6. 租户管理员关闭 -> closed
    closed = close_ticket(
        TICKET_ID, ADMIN_ACTOR, data_dir, now="2025-01-06T09:25:00Z"
    )
    assert closed["status"] == "closed"

    # 7. 重新打开 -> open，且再次读取详情与返回值一致
    reopened = reopen_ticket(
        TICKET_ID, ADMIN_ACTOR, data_dir, now="2025-01-06T09:30:00Z"
    )
    assert reopened["status"] == "open"
    final = get_ticket(TICKET_ID, ADMIN_ACTOR, data_dir)
    assert final["status"] == "open"

    # 8. 非法流转：new 工单直接 resolve -> INVALID_TRANSITION
    with pytest.raises(M3Error) as resolve_exc:
        resolve_ticket(
            CONFLICT_TICKET_ID, ADMIN_ACTOR, data_dir, resolution_note="test",
            now="2025-01-06T09:35:00Z",
        )
    assert _error_code(resolve_exc.value) == "INVALID_TRANSITION"

    # 9. 非法流转：new 工单直接 close -> INVALID_TRANSITION
    with pytest.raises(M3Error) as close_exc:
        close_ticket(
            CONFLICT_TICKET_ID, ADMIN_ACTOR, data_dir, now="2025-01-06T09:36:00Z"
        )
    assert _error_code(close_exc.value) == "INVALID_TRANSITION"

    # 10. 指派后缺少解决说明 resolve -> VALIDATION_ERROR
    assign_ticket(
        CONFLICT_TICKET_ID, ADMIN_ACTOR, data_dir, assignee_id=AGENT_ACTOR["id"],
        now="2025-01-06T09:40:00Z",
    )
    with pytest.raises(M3Error) as validation_exc:
        resolve_ticket(
            CONFLICT_TICKET_ID, AGENT_ACTOR, data_dir, resolution_note=None,
            now="2025-01-06T09:45:00Z",
        )
    assert _error_code(validation_exc.value) == "VALIDATION_ERROR"

    # 11. 版本冲突：先按当前 version 更新成功，再复用旧 version 更新 -> VERSION_CONFLICT
    before_patch = get_ticket(CONFLICT_TICKET_ID, AGENT_ACTOR, data_dir)
    stale_version = before_patch["version"]
    updated = update_ticket(
        CONFLICT_TICKET_ID,
        {"title": "更新一", "version": stale_version},
        AGENT_ACTOR,
        data_dir,
        now="2025-01-06T09:50:00Z",
    )
    assert updated["title"] == "更新一"
    assert updated["version"] == stale_version + 1

    with pytest.raises(M3Error) as conflict_exc:
        update_ticket(
            CONFLICT_TICKET_ID,
            {"title": "更新二", "version": stale_version},
            AGENT_ACTOR,
            data_dir,
            now="2025-01-06T09:55:00Z",
        )
    assert _error_code(conflict_exc.value) == "VERSION_CONFLICT"
    assert get_ticket(CONFLICT_TICKET_ID, AGENT_ACTOR, data_dir)["title"] == "更新一"

    # 12. 不存在的工单：公开接口以 NOT_FOUND 语义失败
    with pytest.raises(M3Error) as not_found_exc:
        get_ticket("t-missing", ADMIN_ACTOR, data_dir)
    assert _error_code(not_found_exc.value) == "NOT_FOUND"
