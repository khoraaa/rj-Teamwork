"""M3 业务实现：工单流转、版本冲突与并发解决。

仅使用 Python 标准库。数据落在 ``<data_dir>/tickets.json``（工单对象数组），
所有写入均在进程内锁保护下完成「读取-修改-原子替换」，并做版本号冲突检测。
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from typing import Any

def _load_models():
    """加载 models 模块：包内相对导入 → 绝对导入 → 同目录按文件加载。"""
    try:
        from . import models as module  # type: ignore
        return module
    except ImportError:
        pass
    try:
        from src.m3 import models as module  # type: ignore
        return module
    except ImportError:
        pass
    import importlib.util
    import sys

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "models.py")
    spec = importlib.util.spec_from_file_location("m3_models", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["m3_models"] = module
    spec.loader.exec_module(module)
    return module


_models = _load_models()

ERROR_FORBIDDEN = _models.ERROR_FORBIDDEN
ERROR_INVALID_TRANSITION = _models.ERROR_INVALID_TRANSITION
ERROR_NOT_FOUND = _models.ERROR_NOT_FOUND
ERROR_UNAUTHENTICATED = _models.ERROR_UNAUTHENTICATED
ERROR_VALIDATION_ERROR = _models.ERROR_VALIDATION_ERROR
ERROR_VERSION_CONFLICT = _models.ERROR_VERSION_CONFLICT
PRIORITY_P3 = _models.PRIORITY_P3
ROLE_AGENT = _models.ROLE_AGENT
ROLE_EMPLOYEE = _models.ROLE_EMPLOYEE
ROLE_PLATFORM_ADMIN = _models.ROLE_PLATFORM_ADMIN
ROLE_TENANT_ADMIN = _models.ROLE_TENANT_ADMIN
STATUS_CLOSED = _models.STATUS_CLOSED
STATUS_NEW = _models.STATUS_NEW
STATUS_OPEN = _models.STATUS_OPEN
STATUS_PENDING = _models.STATUS_PENDING
STATUS_RESOLVED = _models.STATUS_RESOLVED
M3Error = _models.M3Error
Ticket = _models.Ticket
normalize_priority = _models.normalize_priority
normalize_role = _models.normalize_role
normalize_status = _models.normalize_status
require_resolution_note = _models.require_resolution_note
resolve_now = _models.resolve_now
to_version = _models.to_version
validate_transition = _models.validate_transition

TICKETS_FILE = "tickets.json"

_PROTECTED_PATCH_KEYS = ("id", "tenant_id", "created_by", "created_at", "version")
_EMPLOYEE_HIDDEN_KEYS = ("internal_notes", "internal_comments", "internal_comments_count")

# ------------------------------------------------------------------ 文件锁
_LOCKS_GUARD = threading.Lock()
_DIR_LOCKS: dict = {}


def _dir_lock(data_dir: str) -> threading.RLock:
    key = os.path.abspath(str(data_dir))
    with _LOCKS_GUARD:
        lock = _DIR_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DIR_LOCKS[key] = lock
        return lock


def tickets_path(data_dir: str) -> str:
    return os.path.join(os.path.abspath(str(data_dir)), TICKETS_FILE)


def load_tickets(data_dir: str) -> list:
    """读取工单数组；损坏或不可读的既有文件不得当作空数据。"""
    path = tickets_path(data_dir)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except OSError as exc:
        raise M3Error("INTERNAL_ERROR", "无法读取工单数据", 500) from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise M3Error("INTERNAL_ERROR", "工单数据损坏", 500) from exc
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise M3Error("INTERNAL_ERROR", "工单数据必须为对象数组", 500)
    return data


def save_tickets(data_dir: str, tickets: Any) -> None:
    """原子写入工单数组：临时文件 + fsync + os.replace，避免半写文件。"""
    directory = os.path.abspath(str(data_dir))
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, TICKETS_FILE)
    fd, tmp_path = tempfile.mkstemp(prefix=".tickets-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(list(tickets), fh, ensure_ascii=True, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def find_ticket(ticket_id: str, data_dir: str) -> dict | None:
    """按 id 查找工单（不做权限过滤）。"""
    if ticket_id is None:
        return None
    target = str(ticket_id)
    for ticket in load_tickets(data_dir):
        if str(ticket.get("id")) == target:
            return ticket
    return None


# ------------------------------------------------------------------ 上下文
def _actor_context(actor: Any) -> dict:
    if not isinstance(actor, dict):
        raise M3Error(ERROR_UNAUTHENTICATED, "缺少登录上下文", 401)
    actor_id = actor.get("id") or actor.get("user_id")
    tenant_id = actor.get("tenant_id")
    role = normalize_role(actor.get("role"))
    if not actor_id or not role:
        raise M3Error(ERROR_UNAUTHENTICATED, "会话无效", 401)
    if role != ROLE_PLATFORM_ADMIN and not tenant_id:
        raise M3Error(ERROR_UNAUTHENTICATED, "会话缺少租户上下文", 401)
    return {
        "actor_id": str(actor_id),
        "tenant_id": str(tenant_id) if tenant_id else "",
        "role": role,
    }


def _empty_payload() -> dict:
    return {
        "id": "",
        "tenant_id": "",
        "title": "",
        "description": "",
        "priority": PRIORITY_P3,
        "status": STATUS_NEW,
        "created_by": "",
        "assignee_id": None,
        "version": 1,
        "created_at": "",
        "updated_at": "",
        "first_response_due_at": None,
        "resolution_due_at": None,
        "first_responded_at": None,
        "resolved_at": None,
        "closed_at": None,
        "resolution_note": None,
    }


def _normalize_ticket(raw: dict) -> dict:
    """补齐标准字段，保留扩展字段；工单所属员工统一使用 created_by。"""
    ticket = _empty_payload()
    ticket.update(copy.deepcopy(raw))
    ticket["id"] = str(ticket.get("id") or "")
    ticket["tenant_id"] = str(ticket.get("tenant_id") or "")
    ticket["status"] = normalize_status(ticket.get("status")) or STATUS_NEW
    ticket["created_by"] = str(ticket.get("created_by") or "")
    ticket["version"] = to_version(ticket.get("version"), 1)
    if ticket.get("assignee_id") in ("", None):
        ticket["assignee_id"] = None
    else:
        ticket["assignee_id"] = str(ticket["assignee_id"])
    return ticket


def _locate(tickets: list, ticket_id: str, ctx: dict) -> tuple:
    """定位工单并做租户/角色可见性隔离，返回 (index, ticket)。"""
    role = ctx["role"]
    if role == ROLE_PLATFORM_ADMIN:
        raise M3Error(ERROR_FORBIDDEN, "平台管理员不能读取租户工单", 403)
    target = "" if ticket_id is None else str(ticket_id)
    found_index = -1
    found_ticket = None
    for index, item in enumerate(tickets):
        if str(item.get("id")) == target and target != "":
            found_index = index
            found_ticket = item
            break
    if found_ticket is None:
        raise M3Error(ERROR_NOT_FOUND, "工单不存在", 404)
    if str(found_ticket.get("tenant_id") or "") != ctx["tenant_id"]:
        raise M3Error(ERROR_NOT_FOUND, "工单不存在", 404)
    if role == ROLE_EMPLOYEE and str(found_ticket.get("created_by") or "") != ctx["actor_id"]:
        raise M3Error(ERROR_NOT_FOUND, "工单不存在", 404)
    return found_index, _normalize_ticket(found_ticket)


def _visible(ticket: dict, ctx: dict) -> dict:
    """按角色裁剪返回体：员工看不到内部评论与其他内部字段。"""
    out = copy.deepcopy(ticket)
    if ctx["role"] == ROLE_EMPLOYEE:
        comments = out.get("comments")
        if isinstance(comments, list):
            out["comments"] = [
                item
                for item in comments
                if not (isinstance(item, dict) and str(item.get("visibility") or "").lower() == "internal")
            ]
        for key in _EMPLOYEE_HIDDEN_KEYS:
            out.pop(key, None)
    return out


def _is_assignee(ticket: dict, ctx: dict) -> bool:
    return bool(ticket.get("assignee_id")) and str(ticket.get("assignee_id")) == ctx["actor_id"]


def _require_staff_action(ticket: dict, ctx: dict, action: str, allow_employee: bool = False) -> None:
    """坐席只能处理指派给自己的工单；租户管理员可管理本租户；员工默认无权。"""
    role = ctx["role"]
    if role == ROLE_TENANT_ADMIN:
        return
    if role == ROLE_AGENT:
        if _is_assignee(ticket, ctx):
            return
        raise M3Error(ERROR_FORBIDDEN, f"坐席只能处理指派给自己的工单：{action}", 403)
    if role == ROLE_EMPLOYEE:
        if allow_employee and str(ticket.get("created_by") or "") == ctx["actor_id"]:
            return
        raise M3Error(ERROR_FORBIDDEN, f"当前角色无权执行：{action}", 403)
    raise M3Error(ERROR_FORBIDDEN, f"当前角色无权执行：{action}", 403)


def _require_tenant_admin(ctx: dict, action: str) -> None:
    if ctx["role"] != ROLE_TENANT_ADMIN:
        raise M3Error(ERROR_FORBIDDEN, f"仅租户管理员可执行：{action}", 403)


def _check_version(ticket: dict, expected: Any) -> None:
    if expected is None or (isinstance(expected, str) and not expected.strip()):
        return
    current = to_version(ticket.get("version"), 1)
    if to_version(expected) != current:
        raise M3Error(
            ERROR_VERSION_CONFLICT,
            f"版本冲突：期望 {expected}，当前 {current}",
            409,
        )


def _bump(ticket: dict, timestamp: str) -> None:
    ticket["version"] = to_version(ticket.get("version"), 1) + 1
    ticket["updated_at"] = timestamp


# ------------------------------------------------------------------ 公开接口
def get_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict:
    """读取单个工单详情（跨租户 404、平台管理员 403、员工仅自己创建）。"""
    ctx = _actor_context(actor)
    with _dir_lock(data_dir):
        tickets = load_tickets(data_dir)
        _, ticket = _locate(tickets, ticket_id, ctx)
    return _visible(_normalize_ticket(ticket), ctx)


def update_ticket(ticket_id: str, patch: dict, actor: dict, data_dir: str, now: str | None = None) -> dict:
    """PATCH 更新工单；旧版本更新返回 409 VERSION_CONFLICT。"""
    ctx = _actor_context(actor)
    if not isinstance(patch, dict):
        raise M3Error(ERROR_VALIDATION_ERROR, "请求体必须是 JSON 对象", 400)
    timestamp = resolve_now(now)
    with _dir_lock(data_dir):
        tickets = load_tickets(data_dir)
        index, ticket = _locate(tickets, ticket_id, ctx)
        if patch.get("version") is None:
            raise M3Error(ERROR_VALIDATION_ERROR, "PATCH 必须携带 version", 400)
        _check_version(ticket, patch.get("version"))
        allowed = {"version", "title", "description", "priority"}
        if set(patch) - allowed:
            raise M3Error(ERROR_VALIDATION_ERROR, "PATCH 仅允许修改标题、描述和优先级；状态流转使用专用接口", 400)

        role = ctx["role"]
        if role == ROLE_AGENT and not _is_assignee(ticket, ctx) and ticket.get("assignee_id") is not None:
            raise M3Error(ERROR_FORBIDDEN, "坐席只能处理指派给自己的工单：update", 403)

        for key in _PROTECTED_PATCH_KEYS:
            if key in patch and key != "version":
                raise M3Error(ERROR_VALIDATION_ERROR, f"字段不可修改：{key}", 400)

        new_assignee = None
        if "assignee_id" in patch:
            if role != ROLE_TENANT_ADMIN:
                raise M3Error(ERROR_FORBIDDEN, "仅租户管理员可变更负责人", 403)
            value = patch.get("assignee_id")
            new_assignee = None if value in (None, "") else str(value)

        if "title" in patch:
            title = patch.get("title")
            if not isinstance(title, str) or not title.strip():
                raise M3Error(ERROR_VALIDATION_ERROR, "title 不能为空", 400)
            ticket["title"] = title.strip()

        if "description" in patch:
            description = patch.get("description")
            if description is None:
                description = ""
            if not isinstance(description, str):
                raise M3Error(ERROR_VALIDATION_ERROR, "description 必须是字符串", 400)
            ticket["description"] = description

        if "priority" in patch:
            if role == ROLE_EMPLOYEE:
                pass  # 员工可调整自己工单的优先级
            ticket["priority"] = normalize_priority(patch.get("priority"), ticket.get("priority") or PRIORITY_P3)

        if "status" in patch and patch.get("status") is not None:
            target_status = normalize_status(patch.get("status"))
            if target_status and target_status != ticket["status"]:
                validate_transition(ticket["status"], target_status)
                _require_staff_action(ticket, ctx, "status")
                ticket["status"] = target_status
                if target_status == STATUS_RESOLVED:
                    ticket["resolved_at"] = timestamp
                elif target_status == STATUS_CLOSED:
                    ticket["closed_at"] = timestamp

        if new_assignee is not None or ("assignee_id" in patch and new_assignee is None):
            ticket["assignee_id"] = new_assignee

        for key, value in patch.items():
            if key in ("version", "title", "description", "priority", "status", "assignee_id"):
                continue
            if key in _PROTECTED_PATCH_KEYS:
                continue
            ticket[key] = value

        _bump(ticket, timestamp)
        tickets[index] = ticket
        save_tickets(data_dir, tickets)
    return _visible(ticket, ctx)


def assign_ticket(
    ticket_id: str,
    actor: dict,
    data_dir: str,
    assignee_id: str | None = None,
    now: str | None = None,
) -> dict:
    """指派工单给坐席：new→open（已 open 时仅改派负责人）。"""
    ctx = _actor_context(actor)
    timestamp = resolve_now(now)
    with _dir_lock(data_dir):
        tickets = load_tickets(data_dir)
        index, ticket = _locate(tickets, ticket_id, ctx)
        target_status = STATUS_OPEN
        if ticket["status"] not in (STATUS_NEW, STATUS_OPEN):
            raise M3Error(ERROR_INVALID_TRANSITION, "仅新建或处理中工单可指派", 409)
        if ticket["status"] != STATUS_OPEN:
            validate_transition(ticket["status"], target_status)
        _require_tenant_admin(ctx, "assign")
        assignee = assignee_id if assignee_id not in (None, "") else ticket.get("assignee_id")
        ticket["assignee_id"] = str(assignee) if assignee else ctx["actor_id"]
        ticket["status"] = target_status
        if not ticket.get("opened_at"):
            ticket["opened_at"] = timestamp
        _bump(ticket, timestamp)
        tickets[index] = ticket
        save_tickets(data_dir, tickets)
    return _visible(ticket, ctx)


def suspend_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict:
    """挂起工单：open→pending。"""
    ctx = _actor_context(actor)
    timestamp = resolve_now(now)
    with _dir_lock(data_dir):
        tickets = load_tickets(data_dir)
        index, ticket = _locate(tickets, ticket_id, ctx)
        validate_transition(ticket["status"], STATUS_PENDING)
        _require_staff_action(ticket, ctx, "suspend")
        ticket["status"] = STATUS_PENDING
        _bump(ticket, timestamp)
        tickets[index] = ticket
        save_tickets(data_dir, tickets)
    return _visible(ticket, ctx)


def resume_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict:
    """恢复工单：pending→open。"""
    ctx = _actor_context(actor)
    timestamp = resolve_now(now)
    with _dir_lock(data_dir):
        tickets = load_tickets(data_dir)
        index, ticket = _locate(tickets, ticket_id, ctx)
        if ticket["status"] != STATUS_PENDING:
            raise M3Error(ERROR_INVALID_TRANSITION, "只有挂起工单可恢复", 409)
        validate_transition(ticket["status"], STATUS_OPEN)
        _require_staff_action(ticket, ctx, "resume")
        ticket["status"] = STATUS_OPEN
        _bump(ticket, timestamp)
        tickets[index] = ticket
        save_tickets(data_dir, tickets)
    return _visible(ticket, ctx)


def resolve_ticket(
    ticket_id: str,
    actor: dict,
    data_dir: str,
    resolution_note: str | None = None,
    version: int | None = None,
    now: str | None = None,
) -> dict:
    """解决工单：open→resolved，必须带解决说明；并发/旧版本返回 409 VERSION_CONFLICT。"""
    ctx = _actor_context(actor)
    timestamp = resolve_now(now)
    with _dir_lock(data_dir):
        tickets = load_tickets(data_dir)
        index, ticket = _locate(tickets, ticket_id, ctx)
        _check_version(ticket, version)
        _require_staff_action(ticket, ctx, "resolve")
        validate_transition(ticket["status"], STATUS_RESOLVED)
        note = require_resolution_note(resolution_note)
        ticket["status"] = STATUS_RESOLVED
        ticket["resolution_note"] = note
        ticket["resolved_at"] = timestamp
        ticket["resolved_by"] = ctx["actor_id"]
        _bump(ticket, timestamp)
        tickets[index] = ticket
        save_tickets(data_dir, tickets)
    return _visible(ticket, ctx)


def close_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict:
    """关闭工单：resolved→closed。"""
    ctx = _actor_context(actor)
    timestamp = resolve_now(now)
    with _dir_lock(data_dir):
        tickets = load_tickets(data_dir)
        index, ticket = _locate(tickets, ticket_id, ctx)
        validate_transition(ticket["status"], STATUS_CLOSED)
        _require_staff_action(ticket, ctx, "close")
        ticket["status"] = STATUS_CLOSED
        ticket["closed_at"] = timestamp
        ticket["closed_by"] = ctx["actor_id"]
        _bump(ticket, timestamp)
        tickets[index] = ticket
        save_tickets(data_dir, tickets)
    return _visible(ticket, ctx)


def reopen_ticket(ticket_id: str, actor: dict, data_dir: str, now: str | None = None) -> dict:
    """重新打开工单：resolved/closed→open。"""
    ctx = _actor_context(actor)
    timestamp = resolve_now(now)
    with _dir_lock(data_dir):
        tickets = load_tickets(data_dir)
        index, ticket = _locate(tickets, ticket_id, ctx)
        if ticket["status"] not in (STATUS_RESOLVED, STATUS_CLOSED):
            raise M3Error(ERROR_INVALID_TRANSITION, "只有已解决或关闭工单可重开", 409)
        validate_transition(ticket["status"], STATUS_OPEN)
        _require_staff_action(ticket, ctx, "reopen", allow_employee=True)
        ticket["status"] = STATUS_OPEN
        ticket["reopened_at"] = timestamp
        ticket["closed_at"] = None
        ticket["resolved_at"] = None
        _bump(ticket, timestamp)
        tickets[index] = ticket
        save_tickets(data_dir, tickets)
    return _visible(ticket, ctx)


__all__ = [
    "TICKETS_FILE",
    "tickets_path",
    "load_tickets",
    "save_tickets",
    "find_ticket",
    "get_ticket",
    "update_ticket",
    "assign_ticket",
    "suspend_ticket",
    "resume_ticket",
    "resolve_ticket",
    "close_ticket",
    "reopen_ticket",
]
