"""M4「评论、首次响应与客户可见性」模块级验收测试。

AC-1：M4 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

本文件只调用契约公开接口：
- src.m4.service.add_comment
- src.m4.service.get_ticket_detail
- src.m4.service.resolve_ticket
- src.m4.service.ServiceError

所有数据准备都通过契约约定的临时数据目录（data_dir=tmp_path）完成，
不读写工作区 data/ 下的真实文件，也不 import 任何应用装配入口。
"""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from src.m4.service import (
    ServiceError,
    add_comment,
    get_ticket_detail,
    resolve_ticket,
)

TENANT_ID = "tenant-m4-ac1"
EMPLOYEE_ID = "user-employee-m4"
AGENT_ID = "user-agent-m4"
TICKET_ID = "ticket-m4-ac1-0001"


def _as_mapping(obj: Any) -> dict:
    """兼容 dict / Pydantic / dataclass / 带 to_dict 的普通模型对象。"""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return obj.model_dump()
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return dataclasses.asdict(obj)
    if hasattr(obj, "dict") and callable(obj.dict):
        return obj.dict()
    raise TypeError(f"无法把 {type(obj)!r} 转为映射：公开接口应返回可 JSON 化的对象")


def _as_list(value: Any) -> list:
    if isinstance(value, (list, tuple)):
        return list(value)
    raise TypeError(f"期望数组，实际得到 {type(value)!r}")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _assert_utc_iso_z(value: Any) -> None:
    assert isinstance(value, str), f"时间字段应为字符串，实际为 {value!r}"
    assert value.endswith("Z"), f"时间字段应以 Z 结尾，实际为 {value!r}"
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert parsed.tzinfo is not None


@pytest.fixture()
def data_dir(tmp_path: Path) -> str:
    """按契约格式（data/tickets.json 为工单对象数组）准备隔离数据目录。"""
    now_dt = datetime.now(timezone.utc)
    created_at = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    first_response_due_at = (now_dt + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    resolution_due_at = (now_dt + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")

    ticket = {
        "id": TICKET_ID,
        "tenant_id": TENANT_ID,
        "title": "printer-down",
        "description": "无法打印",
        "priority": "P2",
        "status": "open",
        "created_by": EMPLOYEE_ID,
        "assignee_id": AGENT_ID,
        "version": 1,
        "first_response_due_at": first_response_due_at,
        "resolution_due_at": resolution_due_at,
        "first_response_at": None,
        "resolved_at": None,
        "resolution_note": None,
        "created_at": created_at,
        "updated_at": created_at,
        "comments": [],
    }
    (tmp_path / "tickets.json").write_text(
        json.dumps([ticket], ensure_ascii=False), encoding="utf-8"
    )
    return str(tmp_path)


def _employee_actor() -> dict:
    return {
        "id": EMPLOYEE_ID,
        "user_id": EMPLOYEE_ID,
        "tenant_id": TENANT_ID,
        "role": "employee",
    }


def _agent_actor() -> dict:
    return {
        "id": AGENT_ID,
        "user_id": AGENT_ID,
        "tenant_id": TENANT_ID,
        "role": "agent",
    }


# acceptance: AC-1
def test_ac1_case(data_dir: str) -> None:
    """M4 公开接口在不启动应用服务的情况下完成「评论 → 首次响应 → 解决」核心行为。"""
    now = _utc_now()

    # 1) 初始详情：尚未首次响应。
    detail_before = _as_mapping(
        get_ticket_detail(_agent_actor(), TICKET_ID, data_dir=data_dir)
    )
    assert detail_before["id"] == TICKET_ID
    assert detail_before["first_response_at"] is None

    # 2) 坐席提交公开评论：返回 Comment 结构。
    comment = _as_mapping(
        add_comment(
            _agent_actor(),
            TICKET_ID,
            "已收到",
            visibility="public",
            data_dir=data_dir,
            now=now,
        )
    )
    assert comment["ticket_id"] == TICKET_ID
    assert comment["tenant_id"] == TENANT_ID
    assert comment["author_id"] == AGENT_ID
    assert comment["author_role"] == "agent"
    assert comment["body"] == "已收到"
    assert comment["visibility"] == "public"
    _assert_utc_iso_z(comment["created_at"])

    # 3) 再次读取详情：first_response_at 已写入，评论可见。
    detail_after = _as_mapping(
        get_ticket_detail(_agent_actor(), TICKET_ID, data_dir=data_dir)
    )
    assert detail_after["first_response_at"] is not None
    _assert_utc_iso_z(detail_after["first_response_at"])
    bodies = [_as_mapping(c).get("body") for c in _as_list(detail_after["comments"])]
    assert "已收到" in bodies

    # 4) 坐席解决工单：状态流转为 resolved 并写入解决说明。
    resolved = _as_mapping(
        resolve_ticket(
            _agent_actor(),
            TICKET_ID,
            "已修复并交付",
            data_dir=data_dir,
            now=now,
        )
    )
    assert resolved["id"] == TICKET_ID
    assert resolved["status"] == "resolved"
    assert resolved["resolution_note"] == "已修复并交付"
    assert resolved["resolved_at"] is not None
    _assert_utc_iso_z(resolved["resolved_at"])
    assert isinstance(resolved["version"], int) and resolved["version"] >= 1


# acceptance: AC-1
def test_ac1_internal_comment_hidden_from_employee(data_dir: str) -> None:
    """公开接口在隔离数据目录下完成内部评论可见性过滤的核心行为。"""
    now = _utc_now()

    comment = _as_mapping(
        add_comment(
            _agent_actor(),
            TICKET_ID,
            "internal-note",
            visibility="internal",
            data_dir=data_dir,
            now=now,
        )
    )
    assert comment["visibility"] == "internal"
    assert comment["body"] == "internal-note"

    detail = _as_mapping(
        get_ticket_detail(_employee_actor(), TICKET_ID, data_dir=data_dir)
    )
    assert detail["id"] == TICKET_ID
    bodies = [_as_mapping(c).get("body") for c in _as_list(detail["comments"])]
    assert "internal-note" not in bodies
    assert "internal-note" not in json.dumps(detail, ensure_ascii=False)


# acceptance: AC-1
def test_ac1_employee_cannot_resolve_via_service(data_dir: str) -> None:
    """异常路径：员工通过公开 service 入口解决工单被拒绝（ServiceError）。"""
    with pytest.raises(ServiceError):
        resolve_ticket(
            _employee_actor(),
            TICKET_ID,
            "客户自行解决",
            data_dir=data_dir,
            now=_utc_now(),
        )


# acceptance: AC-1
def test_ac1_missing_ticket_raises_service_error(data_dir: str) -> None:
    """边界路径：不存在的工单在公开 service 入口抛出 ServiceError。"""
    with pytest.raises(ServiceError):
        get_ticket_detail(_agent_actor(), "ticket-does-not-exist", data_dir=data_dir)
