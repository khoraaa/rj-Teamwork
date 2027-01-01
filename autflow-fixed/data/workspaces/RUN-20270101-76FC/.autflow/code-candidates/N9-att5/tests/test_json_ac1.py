# acceptance: AC-1
"""M9 本地 JSON 持久化与并发安全 —— 模块级独立测试（不启动应用服务）。

只导入本模块声明的实现文件 ``src.json.service`` / ``src.json.models``，
所有数据都写入 pytest 临时目录，不触碰工作区 data/ 下的真实文件。
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from src.json import service as json_service


def _data_dir(tmp_path: Path) -> str:
    """为每个用例准备独立的临时数据目录并返回其字符串路径。"""
    target = tmp_path / "data"
    target.mkdir(parents=True, exist_ok=True)
    return str(target)


def _payload(title: str = "printer-down", priority: str = "P2", **extra) -> dict:
    data = {
        "tenant_id": "tenant-a",
        "title": title,
        "description": "无法打印",
        "priority": priority,
        "created_by": "emp-1",
    }
    data.update(extra)
    return data


def _error_code(exc: BaseException) -> str | None:
    """从服务层异常上取 error.code（支持 exc.code 或 exc.error.code）。"""
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        return code
    error = getattr(exc, "error", None)
    if isinstance(error, dict):
        value = error.get("code")
        if isinstance(value, str):
            return value
    if error is not None:
        value = getattr(error, "code", None)
        if isinstance(value, str):
            return value
    return None


# acceptance: AC-1
def test_ac1_read_tickets_missing_file_returns_empty_list(tmp_path):
    """文件尚不存在时 read_tickets 返回空数组，不编造种子数据。"""
    data_dir = _data_dir(tmp_path)

    assert json_service.read_tickets(data_dir) == []


# acceptance: AC-1
def test_ac1_write_then_read_roundtrip_keeps_json_array(tmp_path):
    """write_tickets 写入的对象数组能被 read_tickets 原样读回，且文件是合法 JSON 数组。"""
    data_dir = _data_dir(tmp_path)
    tickets = [
        {"id": "T-1", "tenant_id": "tenant-a", "title": "t1", "status": "open", "version": 2},
        {"id": "T-2", "tenant_id": "tenant-b", "title": "t2", "status": "new", "version": 1},
    ]

    json_service.write_tickets(tickets, data_dir=data_dir)

    file_path = Path(data_dir) / "tickets.json"
    assert file_path.exists()
    with file_path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    assert isinstance(raw, list)
    assert len(raw) == 2
    assert json_service.read_tickets(data_dir) == tickets


# acceptance: AC-1
def test_ac1_create_ticket_persists_and_returns_serializable_dict(tmp_path):
    """create_ticket 生成的工单为可 JSON 化 dict，并被持久化到 tickets.json。"""
    data_dir = _data_dir(tmp_path)

    created = json_service.create_ticket(
        _payload(title="printer-down", priority="P1"),
        data_dir=data_dir,
        now="2025-01-06T09:00:00Z",
    )

    assert isinstance(created, dict)
    assert isinstance(created.get("id"), str) and created["id"].strip()
    assert created["title"] == "printer-down"
    assert created["priority"] == "P1"
    assert created["tenant_id"] == "tenant-a"
    assert created["created_by"] == "emp-1"
    # 返回值必须可 JSON 序列化（数据库行即 JSON 文件内容）
    json.dumps(created, ensure_ascii=False)

    stored = json_service.read_tickets(data_dir)
    assert len(stored) == 1
    assert stored[0]["id"] == created["id"]


# acceptance: AC-1
def test_ac1_get_ticket_returns_stored_ticket(tmp_path):
    """get_ticket 能按 id 读回已创建工单；不存在时返回 None。"""
    data_dir = _data_dir(tmp_path)
    created = json_service.create_ticket(
        _payload(title="laptop-broken"),
        data_dir=data_dir,
        now="2025-01-06T09:00:00Z",
    )

    fetched = json_service.get_ticket(created["id"], data_dir=data_dir)
    assert fetched is not None
    assert fetched["id"] == created["id"]
    assert fetched["title"] == "laptop-broken"

    assert json_service.get_ticket("no-such-ticket", data_dir=data_dir) is None


# acceptance: AC-1
def test_ac1_update_ticket_increments_version_and_persists(tmp_path):
    """update_ticket 修改字段后版本号递增，并把结果写回 JSON 文件。"""
    data_dir = _data_dir(tmp_path)
    created = json_service.create_ticket(
        _payload(title="old-title"),
        data_dir=data_dir,
        now="2025-01-06T09:00:00Z",
    )
    old_version = created.get("version", 1)

    updated = json_service.update_ticket(
        created["id"],
        {"title": "new-title"},
        expected_version=old_version,
        data_dir=data_dir,
        now="2025-01-06T10:00:00Z",
    )

    assert updated["title"] == "new-title"
    assert updated["version"] > old_version

    reread = json_service.get_ticket(created["id"], data_dir=data_dir)
    assert reread is not None
    assert reread["title"] == "new-title"
    assert reread["version"] == updated["version"]


# acceptance: AC-1
def test_ac1_update_ticket_rejects_stale_expected_version(tmp_path):
    """expected_version 与当前版本不一致时抛出冲突错误（VERSION_CONFLICT）。"""
    data_dir = _data_dir(tmp_path)
    created = json_service.create_ticket(
        _payload(title="conflict-case"),
        data_dir=data_dir,
        now="2025-01-06T09:00:00Z",
    )
    current_version = created.get("version", 1)

    with pytest.raises(Exception) as excinfo:
        json_service.update_ticket(
            created["id"],
            {"title": "should-not-apply"},
            expected_version=current_version + 99,
            data_dir=data_dir,
            now="2025-01-06T10:00:00Z",
        )

    code = _error_code(excinfo.value)
    if code is not None:
        assert code == "VERSION_CONFLICT"
    # 冲突后存储内容未被改写
    reread = json_service.get_ticket(created["id"], data_dir=data_dir)
    assert reread is not None
    assert reread["title"] == "conflict-case"


# acceptance: AC-1
def test_ac1_update_ticket_missing_id_raises_not_found(tmp_path):
    """更新不存在的工单抛出未找到错误（NOT_FOUND）。"""
    data_dir = _data_dir(tmp_path)

    with pytest.raises(Exception) as excinfo:
        json_service.update_ticket(
            "missing-ticket-id",
            {"title": "whatever"},
            expected_version=1,
            data_dir=data_dir,
            now="2025-01-06T10:00:00Z",
        )

    code = _error_code(excinfo.value)
    if code is not None:
        assert code == "NOT_FOUND"


# acceptance: AC-1
def test_ac1_list_tickets_returns_items_and_meta_with_pagination(tmp_path):
    """list_tickets 返回 {items, meta}，并正确按 status 筛选与分页切片。"""
    data_dir = _data_dir(tmp_path)
    seed = [
        {
            "id": f"T-open-{i}",
            "tenant_id": "tenant-a",
            "title": f"open-{i}",
            "description": "d",
            "priority": "P2",
            "status": "open",
            "created_by": "emp-1",
            "assignee_id": None,
            "version": 1,
            "first_response_due_at": "2025-01-06T10:00:00Z",
            "resolution_due_at": "2025-01-06T18:00:00Z",
            "created_at": "2025-01-06T09:00:00Z",
            "updated_at": "2025-01-06T09:00:00Z",
        }
        for i in range(1, 4)
    ]
    seed.append(
        {
            "id": "T-new-1",
            "tenant_id": "tenant-a",
            "title": "new-1",
            "description": "d",
            "priority": "P3",
            "status": "new",
            "created_by": "emp-1",
            "assignee_id": None,
            "version": 1,
            "first_response_due_at": "2025-01-06T10:00:00Z",
            "resolution_due_at": "2025-01-06T18:00:00Z",
            "created_at": "2025-01-06T09:00:00Z",
            "updated_at": "2025-01-06T09:00:00Z",
        }
    )
    json_service.write_tickets(seed, data_dir=data_dir)

    result = json_service.list_tickets(data_dir=data_dir, page=1, page_size=2, status="open")

    assert set(result.keys()) >= {"items", "meta"}
    items = result["items"]
    meta = result["meta"]
    assert len(items) <= 2
    assert len(items) == 2
    assert all(item["status"] == "open" for item in items)
    assert meta["page"] == 1
    assert meta["page_size"] == 2
    assert meta["total"] == 3


# acceptance: AC-1
def test_ac1_list_tickets_empty_store_returns_empty_items(tmp_path):
    """空存储下 list_tickets 返回空 items 与 total=0，不抛异常。"""
    data_dir = _data_dir(tmp_path)

    result = json_service.list_tickets(data_dir=data_dir, page=1, page_size=20)

    assert result["items"] == []
    assert result["meta"]["page"] == 1
    assert result["meta"]["page_size"] == 20
    assert result["meta"]["total"] == 0


# acceptance: AC-1
def test_ac1_create_ticket_rejects_invalid_priority(tmp_path):
    """非法 priority 触发校验失败，不得写入存储。"""
    data_dir = _data_dir(tmp_path)

    with pytest.raises(Exception) as excinfo:
        json_service.create_ticket(
            _payload(title="bad-priority", priority="P9"),
            data_dir=data_dir,
            now="2025-01-06T09:00:00Z",
        )

    code = _error_code(excinfo.value)
    if code is not None:
        assert code == "VALIDATION_ERROR"
    assert json_service.read_tickets(data_dir) == []


# acceptance: AC-1
def test_ac1_concurrent_create_ticket_keeps_all_records_and_valid_json(tmp_path):
    """并行创建 10 张工单后全部落盘、文件仍是合法 JSON 数组（无覆盖丢单、无半写文件）。"""
    data_dir = _data_dir(tmp_path)
    titles = [f"concurrent-{i}" for i in range(1, 11)]

    def _create(title: str) -> dict:
        return json_service.create_ticket(
            _payload(title=title),
            data_dir=data_dir,
            now="2025-01-06T09:00:00Z",
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_create, titles))

    created_titles = {item["title"] for item in results}
    assert created_titles == set(titles)

    file_path = Path(data_dir) / "tickets.json"
    with file_path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    assert isinstance(raw, list)
    assert len(raw) == 10
    assert {item["title"] for item in raw} == set(titles)
    assert len({item["id"] for item in raw}) == 10
