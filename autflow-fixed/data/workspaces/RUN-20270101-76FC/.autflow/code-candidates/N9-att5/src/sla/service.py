"""SLA 业务逻辑：工作日历、节假日、期限计算、扫描告警（M5）。

只使用标准库；运行期只读写本地 data/ 目录下的 JSON 文件
（data/sla.json 按 tenant_id 索引，data/tickets.json 为工单对象数组）。
"""

import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.sla.models import (
    ALERT_TYPES,
    DEFAULT_SLA_POLICIES,
    DEFAULT_WORK_HOURS,
    PRIORITIES,
    Alert,
    AlertList,
    Holiday,
    HolidayList,
    ScanResult,
    SlaError,
    SlaPolicy,
    SlaState,
    WorkHours,
    format_hhmm,
    format_utc,
    parse_hhmm,
    parse_instant,
    validate_date,
)

__all__ = [
    "SlaError",
    "get_work_hours",
    "update_work_hours",
    "list_holidays",
    "add_holiday",
    "scan_sla",
    "list_alerts",
    "compute_due_times",
    "get_sla_state",
]

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATA_DIR = _PROJECT_ROOT / "data"
SLA_FILE = "sla.json"
TICKETS_FILE = "tickets.json"
DEFAULT_TENANT_KEY = "_default"
MAX_WORK_LOOP_DAYS = 4000
OPEN_STATUSES = ("new", "open", "pending")
# 设计文档 design_notes：到期前 15 分钟内生成 DUE_SOON（固定阈值，不按优先级窗口缩放）。
DUE_SOON_MINUTES = 15

_WRITE_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def _data_root(data_dir: str | None) -> Path:
    if isinstance(data_dir, (str, os.PathLike)) and str(data_dir).strip():
        return Path(data_dir)
    return _DEFAULT_DATA_DIR


def _read_json(path: Path, default: Any) -> Any:
    """宽松读取：仅用于可由上游重建的数据（如 tickets.json）。"""
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return default
    except OSError:
        return default
    if not text.strip():
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def _backup_corrupt(path: Path) -> None:
    """把损坏文件另存一份 .corrupt 副本，保留唯一历史副本供人工修复。"""
    backup = path.with_name(f"{path.name}.corrupt")
    try:
        backup.write_bytes(path.read_bytes())
    except OSError:
        pass


def _read_json_strict(path: Path, expected: type) -> Any:
    """严格读取 sla.json：区分「文件不存在」与「存在但不可读/不可解析」。

    文件不存在 → 返回空文档；存在但不可读、为空、非法 JSON 或结构不符 →
    先另存 .corrupt 备份，再抛出 SlaError(500, STORAGE_ERROR)，
    禁止静默用空文档覆盖既有租户配置。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        return expected()
    except OSError as exc:
        raise SlaError(500, "STORAGE_ERROR", f"SLA 存储不可读: {path.name}") from exc
    if not text.strip():
        _backup_corrupt(path)
        raise SlaError(500, "STORAGE_ERROR", f"SLA 存储内容为空: {path.name}")
    try:
        payload = json.loads(text)
    except (ValueError, TypeError) as exc:
        _backup_corrupt(path)
        raise SlaError(500, "STORAGE_ERROR", f"SLA 存储解析失败: {path.name}") from exc
    if not isinstance(payload, expected):
        _backup_corrupt(path)
        raise SlaError(500, "STORAGE_ERROR", f"SLA 存储结构非法: {path.name}")
    return payload


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _resolve_now(value: str | None = None) -> datetime:
    for candidate in (value, os.environ.get("APP_NOW")):
        if isinstance(candidate, str) and candidate.strip():
            return parse_instant(candidate)
    return datetime.now(timezone.utc).replace(microsecond=0)


def _require_actor(actor: Any) -> dict:
    if not isinstance(actor, dict):
        raise SlaError(401, "UNAUTHENTICATED", "缺少登录会话")
    tenant_id = actor.get("tenant_id")
    role = actor.get("role")
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise SlaError(401, "UNAUTHENTICATED", "缺少租户上下文")
    if not isinstance(role, str) or not role.strip():
        raise SlaError(401, "UNAUTHENTICATED", "缺少角色上下文")
    actor_id = actor.get("id") or actor.get("user_id") or ""
    return {
        "id": str(actor_id),
        "user_id": str(actor.get("user_id") or actor_id),
        "tenant_id": tenant_id.strip(),
        "role": role.strip().lower(),
    }


def _require_tenant_admin(actor: Any) -> dict:
    resolved = _require_actor(actor)
    if resolved["role"] != "tenant_admin":
        raise SlaError(403, "FORBIDDEN", "仅租户管理员可执行该操作")
    return resolved


def _require_staff_or_admin(actor: Any) -> dict:
    resolved = _require_actor(actor)
    if resolved["role"] not in ("tenant_admin", "agent"):
        raise SlaError(403, "FORBIDDEN", "当前角色无权访问 SLA 告警")
    return resolved


# ---------------------------------------------------------------------------
# 存储读写
# ---------------------------------------------------------------------------
def _load_sla_document(root: Path) -> dict:
    """读取 data/sla.json（按 tenant_id 索引）。损坏时抛 STORAGE_ERROR，不静默清空。"""
    return _read_json_strict(root / SLA_FILE, dict)


def _load_state(root: Path, tenant_id: str) -> SlaState:
    document = _load_sla_document(root)
    raw = document.get(tenant_id)
    if not isinstance(raw, dict):
        fallback = document.get(DEFAULT_TENANT_KEY)
        raw = fallback if isinstance(fallback, dict) else {}
        raw = dict(raw)
        raw["holidays"] = []
        raw["alerts"] = []
    return SlaState.from_dict(tenant_id, raw)


def _save_state(root: Path, state: SlaState) -> None:
    with _WRITE_LOCK:
        document = _load_sla_document(root)
        document[state.tenant_id] = state.to_dict()
        _atomic_write_json(root / SLA_FILE, document)


def _load_tickets(root: Path) -> list[dict]:
    tickets = _read_json(root / TICKETS_FILE, [])
    if not isinstance(tickets, list):
        return []
    return [ticket for ticket in tickets if isinstance(ticket, dict)]


# ---------------------------------------------------------------------------
# SLA 计算
# ---------------------------------------------------------------------------
def _window_bounds(day: datetime, work_hours: WorkHours) -> tuple[datetime, datetime]:
    start_h, start_m = parse_hhmm(work_hours.start)
    end_h, end_m = parse_hhmm(work_hours.end)
    base = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    return base.replace(hour=start_h, minute=start_m), base.replace(hour=end_h, minute=end_m)


def _is_working_day(day: datetime, work_hours: WorkHours, holidays: set[str]) -> bool:
    iso_weekday = day.isoweekday()
    if iso_weekday not in work_hours.weekdays:
        return False
    return day.date().isoformat() not in holidays


def _add_working_minutes(
    start_at: datetime,
    minutes: int,
    work_hours: WorkHours,
    holidays: set[str],
) -> datetime:
    """在租户工作日历内推进 minutes 分钟，跳过非工作日与节假日。"""
    remaining = int(minutes)
    if remaining <= 0:
        return start_at.astimezone(timezone.utc)
    cursor = start_at.astimezone(timezone.utc)
    day = cursor
    for _ in range(MAX_WORK_LOOP_DAYS):
        if not _is_working_day(day, work_hours, holidays):
            day = day + timedelta(days=1)
            day = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            continue
        window_start, window_end = _window_bounds(day, work_hours)
        begin = cursor if cursor > window_start else window_start
        if begin >= window_end:
            day = day + timedelta(days=1)
            day = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
            continue
        available = int((window_end - begin).total_seconds() // 60)
        if remaining <= available:
            return begin + timedelta(minutes=remaining)
        remaining -= available
        day = day + timedelta(days=1)
        day = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    raise SlaError(400, "VALIDATION_ERROR", "SLA 期限计算超出可用工作日范围")


def _due_pair(
    state: SlaState,
    priority: str,
    created_at: str,
) -> tuple[datetime, datetime, SlaPolicy, datetime]:
    created = parse_instant(created_at)
    policy = state.policy(priority)
    holidays = set(state.holidays)
    first_response_due = _add_working_minutes(
        created, policy.first_response_minutes, state.work_hours, holidays
    )
    resolution_due = _add_working_minutes(
        created, policy.resolution_minutes, state.work_hours, holidays
    )
    return created, first_response_due, policy, resolution_due


def _parse_optional_instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return parse_instant(value)
    except SlaError:
        return None


# ---------------------------------------------------------------------------
# 公开接口：工作日历
# ---------------------------------------------------------------------------
def get_work_hours(actor: dict, data_dir: str | None = None) -> dict:
    """读取当前租户的工作时间配置。"""
    resolved = _require_actor(actor)
    root = _data_root(data_dir)
    state = _load_state(root, resolved["tenant_id"])
    return state.work_hours.to_dict()


def update_work_hours(actor: dict, payload: dict, data_dir: str | None = None) -> dict:
    """更新当前租户的工作时间配置（仅租户管理员）。"""
    resolved = _require_tenant_admin(actor)
    if not isinstance(payload, dict):
        raise SlaError(400, "VALIDATION_ERROR", "请求体必须为 JSON 对象")
    work_hours = WorkHours.from_dict(payload, strict=True).validate()
    root = _data_root(data_dir)
    with _WRITE_LOCK:
        state = _load_state(root, resolved["tenant_id"])
        state.work_hours = work_hours
        _save_state(root, state)
    return work_hours.to_dict()


# ---------------------------------------------------------------------------
# 公开接口：节假日
# ---------------------------------------------------------------------------
def list_holidays(actor: dict, data_dir: str | None = None) -> dict:
    """列出当前租户的节假日日期。"""
    resolved = _require_actor(actor)
    root = _data_root(data_dir)
    state = _load_state(root, resolved["tenant_id"])
    return HolidayList(holidays=sorted(set(state.holidays))).to_dict()


def add_holiday(actor: dict, payload: dict, data_dir: str | None = None) -> dict:
    """新增租户节假日（仅租户管理员），重复日期幂等返回。"""
    resolved = _require_tenant_admin(actor)
    if not isinstance(payload, dict):
        raise SlaError(400, "VALIDATION_ERROR", "请求体必须为 JSON 对象")
    raw_date = payload.get("date")
    if raw_date is None:
        raise SlaError(400, "VALIDATION_ERROR", "date 字段必填")
    holiday = Holiday(date=validate_date(raw_date)).validate()
    root = _data_root(data_dir)
    with _WRITE_LOCK:
        state = _load_state(root, resolved["tenant_id"])
        if holiday.date not in state.holidays:
            state.holidays = sorted(set(state.holidays) | {holiday.date})
            _save_state(root, state)
    return holiday.to_dict()


# ---------------------------------------------------------------------------
# 公开接口：期限计算与状态
# ---------------------------------------------------------------------------
def compute_due_times(
    tenant_id: str,
    priority: str,
    created_at: str,
    data_dir: str | None = None,
) -> dict:
    """按租户工作日历/节假日与优先级策略计算首次响应与解决期限。"""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise SlaError(401, "UNAUTHENTICATED", "缺少租户上下文")
    key = str(priority or "").strip().upper()
    if key not in PRIORITIES:
        raise SlaError(400, "VALIDATION_ERROR", f"非法优先级: {priority}")
    root = _data_root(data_dir)
    state = _load_state(root, tenant_id.strip())
    created, first_response_due, policy, resolution_due = _due_pair(state, key, created_at)
    return {
        "tenant_id": tenant_id.strip(),
        "priority": key,
        "created_at": format_utc(created),
        "first_response_minutes": int(policy.first_response_minutes),
        "resolution_minutes": int(policy.resolution_minutes),
        "first_response_due_at": format_utc(first_response_due),
        "resolution_due_at": format_utc(resolution_due),
        "pause_on_pending": False,
    }


def get_sla_state(tenant_id: str, data_dir: str | None = None) -> dict:
    """返回租户完整的 SLA 状态（工作日历、节假日、策略、告警）。"""
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise SlaError(401, "UNAUTHENTICATED", "缺少租户上下文")
    root = _data_root(data_dir)
    state = _load_state(root, tenant_id.strip())
    return state.to_dict()


# ---------------------------------------------------------------------------
# 公开接口：扫描告警
# ---------------------------------------------------------------------------
def _due_soon_threshold_minutes(window_minutes: int) -> int:
    """DUE_SOON 判定阈值：固定 15 分钟（保留参数以兼容既有调用点）。"""
    return DUE_SOON_MINUTES


def _collect_alerts(state: SlaState, tickets: list[dict], now: datetime) -> list[Alert]:
    """扫描租户工单，生成 DUE_SOON / OVERDUE 告警（按 (ticket_id, alert_type) 去重）。"""
    collected: dict[tuple[str, str], Alert] = {}
    for ticket in tickets:
        if str(ticket.get("tenant_id") or "").strip() != state.tenant_id:
            continue
        status = str(ticket.get("status") or "").strip().lower()
        if status not in OPEN_STATUSES:
            continue
        ticket_id = str(ticket.get("id") or "").strip()
        if not ticket_id:
            continue
        priority = str(ticket.get("priority") or "P3").strip().upper()
        if priority not in PRIORITIES:
            priority = "P3"
        policy = state.policy(priority)

        checks: list[tuple[str, str, int, bool]] = [
            (
                "first_response_due_at",
                "first_response_at",
                int(policy.first_response_minutes),
                bool(str(ticket.get("first_response_at") or "").strip()),
            ),
            (
                "resolution_due_at",
                "resolved_at",
                int(policy.resolution_minutes),
                bool(str(ticket.get("resolved_at") or "").strip()),
            ),
        ]
        for due_key, done_key, window_minutes, already_done in checks:
            if already_done:
                continue
            due_at = _parse_optional_instant(ticket.get(due_key))
            if due_at is None:
                continue
            remaining = (due_at - now).total_seconds()
            if remaining < 0:
                alert_type = "OVERDUE"
            elif remaining <= _due_soon_threshold_minutes(window_minutes) * 60:
                alert_type = "DUE_SOON"
            else:
                continue
            alert = Alert(
                ticket_id=ticket_id,
                alert_type=alert_type if alert_type in ALERT_TYPES else "OVERDUE",
                due_at=format_utc(due_at),
                created_at=format_utc(now),
            )
            key = (alert.ticket_id, alert.alert_type)
            existing = collected.get(key)
            if existing is None or alert.due_at < existing.due_at:
                collected[key] = alert
    return sorted(collected.values(), key=lambda item: (item.ticket_id, item.alert_type))


def _merge_alerts(previous: list[Alert], fresh: list[Alert]) -> list[Alert]:
    """增量合并告警：本轮命中的告警更新（保留首次 created_at），历史告警不丢失。

    不整表替换 state.alerts，避免一次扫描抹掉既有的未命中告警。
    """
    merged: dict[tuple[str, str], Alert] = {}
    for alert in previous:
        merged[(alert.ticket_id, alert.alert_type)] = alert
    for alert in fresh:
        key = (alert.ticket_id, alert.alert_type)
        old = merged.get(key)
        if old is not None and old.due_at == alert.due_at and old.created_at:
            alert.created_at = old.created_at
        merged[key] = alert
    return [merged[key] for key in sorted(merged)]


def scan_sla(actor: dict, now: str | None = None, data_dir: str | None = None) -> dict:
    """执行一次 SLA 扫描并落库告警（仅租户管理员）。"""
    resolved = _require_tenant_admin(actor)
    root = _data_root(data_dir)
    tenant_id = resolved["tenant_id"]
    current = _resolve_now(now)
    with _WRITE_LOCK:
        state = _load_state(root, tenant_id)
        tickets = _load_tickets(root)
        previous = list(state.alerts)
        fresh = _collect_alerts(state, tickets, current)
        merged = _merge_alerts(previous, fresh)
        state.alerts = merged
        _save_state(root, state)
    policy = state.policy("P1")
    return ScanResult(
        alerts=state.alerts,
        first_response_minutes=int(policy.first_response_minutes),
        resolution_minutes=int(policy.resolution_minutes),
    ).to_dict()


def list_alerts(actor: dict, data_dir: str | None = None) -> dict:
    """列出当前租户已产生的 SLA 告警。"""
    resolved = _require_staff_or_admin(actor)
    root = _data_root(data_dir)
    state = _load_state(root, resolved["tenant_id"])
    alerts = sorted(state.alerts, key=lambda item: (item.ticket_id, item.alert_type))
    return AlertList(alerts=alerts).to_dict()
