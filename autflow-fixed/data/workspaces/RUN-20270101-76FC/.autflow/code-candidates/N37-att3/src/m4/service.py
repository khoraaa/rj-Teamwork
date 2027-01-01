"""M4「评论、首次响应与客户可见性」业务逻辑。

公开入口：
- ServiceError
- add_comment(actor, ticket_id, body, visibility="public", data_dir=None, now=None) -> dict
- get_ticket_detail(actor, ticket_id, data_dir=None) -> dict
- resolve_ticket(actor, ticket_id, resolution_note, version=None, data_dir=None, now=None) -> dict

所有数据读写都在 data_dir/tickets.json（工单对象数组）上进行，
写入使用「进程内互斥 + 版本号 + 原子替换」，不会产生半写文件。
"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import tempfile
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from src.m4.models import (
    RESOLVABLE_STATUSES,
    STAFF_ROLES,
    VALID_ROLES,
    Comment,
    ModelValidationError,
    TicketDetail,
    TicketRecord,
    comment_visible_to_role,
    normalize_timestamp,
    utc_now_string,
    validate_comment_fields,
    validate_resolution_note,
)

TICKETS_FILENAME = "tickets.json"
DEFAULT_DATA_DIR = "data"

_LOCK_REGISTRY_ATTR = "_sla_tickets_lock_registry"
_LOCK_BOOTSTRAP_ATTR = "_sla_tickets_lock_bootstrap"


class ServiceError(Exception):
    """业务错误，携带固定 error.code 与 HTTP 状态码。"""

    def __init__(self, code: str, message: str = "", status: int = 400) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status
        self.status_code = status

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}

    def __repr__(self) -> str:  # pragma: no cover - 调试辅助
        return f"ServiceError(code={self.code!r}, status={self.status!r}, message={self.message!r})"


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _resolve_data_dir(data_dir: str | None) -> str:
    if data_dir:
        return str(data_dir)
    env_dir = os.environ.get("DATA_DIR")
    if env_dir:
        return env_dir
    return DEFAULT_DATA_DIR


def _resolve_now(now: str | None) -> str:
    if now is not None:
        try:
            return normalize_timestamp(now)
        except ModelValidationError as exc:
            raise ServiceError("VALIDATION_ERROR", str(exc), 400) from exc
    env_now = os.environ.get("APP_NOW")
    if env_now is not None and env_now.strip():
        try:
            return normalize_timestamp(env_now)
        except ModelValidationError as exc:
            # 与 now 参数保持一致的严格语义：APP_NOW 非法时直接失败，
            # 不静默回退到系统真实时钟，避免与其他模块的时间基准不一致。
            raise ServiceError(
                "INTERNAL_ERROR", f"APP_NOW 配置非法: {env_now!r}", 500
            ) from exc
    return utc_now_string()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def _shared_lock_table() -> tuple[dict[str, threading.RLock], threading.Lock]:
    """进程级唯一的锁表（挂到 builtins 命名空间，跨模块共享）。

    工单创建、流转、评论、统计、页面等模块都读写同一份 data/tickets.json，
    各自维护私有锁表会让 read-modify-write 相互覆盖。锁表放进 builtins 后，
    任何模块调用 ticket_lock(path) 拿到的都是同一把锁。
    """
    table = getattr(builtins, _LOCK_REGISTRY_ATTR, None)
    if isinstance(table, dict):
        return table["locks"], table["guard"]
    bootstrap = getattr(builtins, _LOCK_BOOTSTRAP_ATTR, None)
    if bootstrap is None:
        bootstrap = threading.Lock()
        setattr(builtins, _LOCK_BOOTSTRAP_ATTR, bootstrap)
    with bootstrap:
        table = getattr(builtins, _LOCK_REGISTRY_ATTR, None)
        if not isinstance(table, dict):
            table = {"locks": {}, "guard": threading.Lock()}
            setattr(builtins, _LOCK_REGISTRY_ATTR, table)
    return table["locks"], table["guard"]


def _lock_for(path: Path) -> threading.RLock:
    # 锁键必须是稳定的绝对路径：不依赖 data/ 目录是否已创建，
    # 否则目录创建前后会得到两把不同的锁，导致读-改-写互斥失效。
    key = os.path.abspath(str(path))
    locks, guard = _shared_lock_table()
    with guard:
        lock = locks.get(key)
        if lock is None:
            lock = threading.RLock()
            locks[key] = lock
        return lock


def _tickets_path(data_dir: str) -> Path:
    return Path(data_dir) / TICKETS_FILENAME


def _read_tickets(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:  # pragma: no cover - 极端 IO 故障
        raise ServiceError("INTERNAL_ERROR", f"无法读取工单存储: {exc}", 500) from exc
    if not text.strip():
        return []
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ServiceError("INTERNAL_ERROR", "工单存储文件损坏", 500) from exc
    if not isinstance(payload, list):
        raise ServiceError("INTERNAL_ERROR", "工单存储必须为对象数组", 500)
    return [item for item in payload if isinstance(item, dict)]


def _write_tickets_atomic(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=".tickets-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(records, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


@contextmanager
def ticket_lock(path: str | os.PathLike[str]) -> Iterator[None]:
    """按绝对路径键控的进程内互斥锁，供所有读写 data/tickets.json 的模块复用。"""
    with _lock_for(Path(path)):
        yield


@contextmanager
def _file_lock(path: Path) -> Iterator[None]:
    """POSIX 文件锁兜底，覆盖未复用 ticket_lock 的同进程/跨进程写入方。"""
    handle = None
    try:
        # 锁文件放在系统临时目录，避免在 data/ 下产生非 JSON 文件。
        digest = hashlib.sha1(os.path.abspath(str(path)).encode("utf-8")).hexdigest()[:16]
        lock_path = Path(tempfile.gettempdir()) / f"sla-tickets-{digest}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+b")
    except OSError:  # pragma: no cover - 无法创建锁文件时退化为纯进程内锁
        handle = None
    if handle is None:
        yield
        return
    try:
        try:
            import fcntl
        except ImportError:  # pragma: no cover - 非 POSIX 平台
            fcntl = None
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


@contextmanager
def _ticket_transaction(data_dir: str) -> Iterator[tuple[Path, list[dict[str, Any]]]]:
    """在共享互斥锁下读取工单数组；退出时由调用方决定是否写回。"""
    path = _tickets_path(data_dir)
    with ticket_lock(path):
        with _file_lock(path):
            yield path, _read_tickets(path)


def _require_actor(actor: Any) -> dict[str, Any]:
    """校验并规范化 actor={id,user_id,tenant_id,role}。"""
    if not isinstance(actor, dict) or not actor:
        raise ServiceError("UNAUTHENTICATED", "未登录", 401)
    user_id = actor.get("user_id") or actor.get("id")
    tenant_id = actor.get("tenant_id")
    role = actor.get("role")
    if not user_id or not tenant_id or not role:
        raise ServiceError("UNAUTHENTICATED", "会话上下文不完整", 401)
    if role not in VALID_ROLES:
        raise ServiceError("FORBIDDEN", f"未知角色: {role}", 403)
    return {
        "id": str(user_id),
        "user_id": str(user_id),
        "tenant_id": str(tenant_id),
        "role": str(role),
    }


def _require_ticket_actor(actor: Any) -> dict[str, Any]:
    """工单相关操作的角色前置校验：平台管理员不能读取/操作租户工单。"""
    who = _require_actor(actor)
    if who["role"] == "platform_admin":
        raise ServiceError("FORBIDDEN", "平台管理员不能访问租户工单内容", 403)
    return who


def _find_index(records: list[dict[str, Any]], ticket_id: str, tenant_id: str) -> int | None:
    if not isinstance(ticket_id, str) or not ticket_id.strip():
        return None
    for index, item in enumerate(records):
        if str(item.get("id") or "") == ticket_id and str(item.get("tenant_id") or "") == tenant_id:
            return index
    return None


def _ensure_can_read(who: dict[str, Any], record: TicketRecord) -> None:
    """员工只能查看自己提交的工单（不可见统一 404，不泄露存在性）。"""
    if who["role"] == "employee" and record.created_by != who["user_id"]:
        raise ServiceError("NOT_FOUND", "工单不存在", 404)


def _ensure_can_comment(who: dict[str, Any], record: TicketRecord, visibility: str) -> None:
    role = who["role"]
    if role == "employee":
        if record.created_by != who["user_id"]:
            raise ServiceError("NOT_FOUND", "工单不存在", 404)
        if visibility != "public":
            raise ServiceError("FORBIDDEN", "员工不能提交内部评论", 403)
        return
    if role == "agent":
        if str(record.assignee_id or "") != who["user_id"]:
            raise ServiceError("FORBIDDEN", "坐席只能处理指派给自己的工单", 403)
        return
    if role == "tenant_admin":
        return
    raise ServiceError("FORBIDDEN", "当前角色不能评论工单", 403)


def _ensure_can_resolve(who: dict[str, Any], record: TicketRecord) -> None:
    role = who["role"]
    if role == "employee":
        raise ServiceError("FORBIDDEN", "普通客户不能解决工单", 403)
    if role == "agent":
        if str(record.assignee_id or "") != who["user_id"]:
            raise ServiceError("FORBIDDEN", "坐席只能处理指派给自己的工单", 403)
        return
    if role == "tenant_admin":
        return
    raise ServiceError("FORBIDDEN", "当前角色不能解决工单", 403)


def _visible_comment_dicts(record: TicketRecord, role: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for comment in record.comments:
        if comment_visible_to_role(comment, role):
            result.append(comment.to_dict())
    return result


def _detail_dict(record: TicketRecord, role: str) -> dict[str, Any]:
    return TicketDetail.from_record(record.to_dict(), _visible_comment_dicts(record, role)).to_dict()


def _apply(
    data_dir: str,
    mutate: Callable[[list[dict[str, Any]]], Any],
) -> Any:
    """在锁内执行读-改-写：mutate 返回 (是否写回, 返回值)。"""
    with _ticket_transaction(data_dir) as (path, records):
        should_write, value = mutate(records)
        if should_write:
            _write_tickets_atomic(path, records)
        return value


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------


def add_comment(
    actor: dict,
    ticket_id: str,
    body: str,
    visibility: str = "public",
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """新增工单评论；坐席/租户管理员首次评论时记录 first_response_at。"""
    who = _require_ticket_actor(actor)
    try:
        clean_body, clean_visibility = validate_comment_fields(body, visibility)
    except ModelValidationError as exc:
        raise ServiceError("VALIDATION_ERROR", str(exc), 400) from exc
    directory = _resolve_data_dir(data_dir)
    moment = _resolve_now(now)

    def mutate(records: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
        index = _find_index(records, ticket_id, who["tenant_id"])
        if index is None:
            raise ServiceError("NOT_FOUND", "工单不存在", 404)
        record = TicketRecord.from_dict(records[index])
        _ensure_can_read(who, record)
        _ensure_can_comment(who, record, clean_visibility)

        comment = Comment(
            id=_new_id("comment"),
            ticket_id=record.id,
            tenant_id=record.tenant_id,
            author_id=who["user_id"],
            author_role=who["role"],
            body=clean_body,
            visibility=clean_visibility,
            created_at=moment,
        )
        record.comments.append(comment)
        if who["role"] in STAFF_ROLES and not record.first_response_at:
            record.first_response_at = moment
        record.version = max(1, int(record.version or 1)) + 1
        record.updated_at = moment
        records[index] = record.to_dict()
        return True, comment.to_dict()

    return _apply(directory, mutate)


def get_ticket_detail(
    actor: dict,
    ticket_id: str,
    data_dir: str | None = None,
) -> dict:
    """读取工单详情；comments 按 actor 角色过滤（员工看不到 internal 评论）。"""
    who = _require_ticket_actor(actor)
    directory = _resolve_data_dir(data_dir)

    def mutate(records: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
        index = _find_index(records, ticket_id, who["tenant_id"])
        if index is None:
            raise ServiceError("NOT_FOUND", "工单不存在", 404)
        record = TicketRecord.from_dict(records[index])
        _ensure_can_read(who, record)
        return False, _detail_dict(record, who["role"])

    return _apply(directory, mutate)


def resolve_ticket(
    actor: dict,
    ticket_id: str,
    resolution_note: str,
    version: int | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """解决工单：必须带解决说明；员工（普通客户）返回 403；旧版本返回 409。"""
    who = _require_ticket_actor(actor)
    # 员工（普通客户）的 403 判定放在工单存在性与归属校验之后：
    # 同租户其他员工的工单先返回 404（不泄露存在性），本人工单再返回 403。
    try:
        note = validate_resolution_note(resolution_note)
    except ModelValidationError as exc:
        raise ServiceError("VALIDATION_ERROR", str(exc), 400) from exc
    expected_version: int | None
    if version is None:
        expected_version = None
    else:
        try:
            expected_version = int(version)
        except (TypeError, ValueError) as exc:
            raise ServiceError("VALIDATION_ERROR", "version 必须为整数", 400) from exc
    directory = _resolve_data_dir(data_dir)
    moment = _resolve_now(now)

    def mutate(records: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
        index = _find_index(records, ticket_id, who["tenant_id"])
        if index is None:
            raise ServiceError("NOT_FOUND", "工单不存在", 404)
        record = TicketRecord.from_dict(records[index])
        _ensure_can_read(who, record)
        _ensure_can_resolve(who, record)
        if expected_version is not None and expected_version != int(record.version or 1):
            raise ServiceError("VERSION_CONFLICT", "工单版本已变化，请重新读取后再试", 409)
        if record.status not in RESOLVABLE_STATUSES:
            raise ServiceError(
                "INVALID_TRANSITION",
                f"状态 {record.status} 不允许直接解决",
                409,
            )
        record.status = "resolved"
        record.resolved_at = moment
        record.resolution_note = note
        record.updated_at = moment
        record.version = max(1, int(record.version or 1)) + 1
        records[index] = record.to_dict()
        return True, _detail_dict(record, who["role"])

    return _apply(directory, mutate)


__all__ = [
    "DEFAULT_DATA_DIR",
    "ServiceError",
    "TICKETS_FILENAME",
    "add_comment",
    "get_ticket_detail",
    "resolve_ticket",
    "ticket_lock",
]
