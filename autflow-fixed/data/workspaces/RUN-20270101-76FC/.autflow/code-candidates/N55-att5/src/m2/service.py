"""Business logic for ticket creation and SLA due-date calculation (M2)."""

import json
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from src.m2.models import (
    DEFAULT_SLA_POLICIES,
    DEFAULT_WORK_HOURS,
    PRIORITIES,
    ModelValidationError,
    SlaPolicy,
    SlaPolicyList,
    Ticket,
    TicketCreateRequest,
)

_WRITE_LOCK = threading.RLock()

TICKETS_FILE = "tickets.json"
SLA_FILE = "sla.json"
DEFAULT_TENANT_KEY = "_default"
MAX_LOOP_DAYS = 4000


@dataclass
class ServiceError(Exception):
    """Domain error carrying the frozen HTTP status and error.code semantics."""

    status: int
    code: str
    message: str = ""

    def __post_init__(self) -> None:
        Exception.__init__(self, self.message or self.code)

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message}}

    @property
    def body(self) -> dict:
        return self.to_dict()


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------
def _parse_instant(value: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ServiceError(400, "VALIDATION_ERROR", "时间参数必须为非空 ISO8601 字符串")
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ServiceError(400, "VALIDATION_ERROR", f"非法时间格式: {value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_z(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_now(now: str | None = None) -> datetime:
    for candidate in (now, os.environ.get("APP_NOW")):
        if isinstance(candidate, str) and candidate.strip():
            return _parse_instant(candidate)
    return datetime.now(timezone.utc).replace(microsecond=0)


def _parse_hhmm(value: Any, fallback: str) -> tuple[int, int]:
    text = value if isinstance(value, str) and value.strip() else fallback
    parts = text.strip().split(":")
    if len(parts) < 2:
        return _parse_hhmm(fallback, "09:00") if text.strip() != fallback else (9, 0)
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError:
        return _parse_hhmm(fallback, "09:00") if text.strip() != fallback else (9, 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return _parse_hhmm(fallback, "09:00") if text.strip() != fallback else (9, 0)
    return hour, minute


def _normalize_work_hours(work_hours: Any) -> dict:
    source = work_hours if isinstance(work_hours, dict) else {}
    weekdays = source.get("weekdays")
    if not isinstance(weekdays, list) or not weekdays:
        weekdays = list(DEFAULT_WORK_HOURS["weekdays"])
    cleaned: list[int] = []
    for day in weekdays:
        try:
            number = int(day)
        except (TypeError, ValueError):
            continue
        if 1 <= number <= 7:
            cleaned.append(number)
    if not cleaned:
        cleaned = list(DEFAULT_WORK_HOURS["weekdays"])
    start_h, start_m = _parse_hhmm(source.get("start"), DEFAULT_WORK_HOURS["start"])
    end_h, end_m = _parse_hhmm(source.get("end"), DEFAULT_WORK_HOURS["end"])
    start_minutes = start_h * 60 + start_m
    end_minutes = end_h * 60 + end_m
    if end_minutes <= start_minutes:
        start_time = _parse_hhmm(DEFAULT_WORK_HOURS["start"], "09:00")
        end_time = _parse_hhmm(DEFAULT_WORK_HOURS["end"], "18:00")
        start_h, start_m = start_time
        end_h, end_m = end_time
        start_minutes = start_h * 60 + start_m
        end_minutes = end_h * 60 + end_m
    tz_name = source.get("timezone")
    if tz_name not in (None, "", "UTC"):
        raise ServiceError(400, "VALIDATION_ERROR", "timezone 仅支持 UTC")
    return {
        "weekdays": sorted(set(cleaned)),
        "start_time": (start_h, start_m),
        "end_time": (end_h, end_m),
        "start_minutes": start_minutes,
        "end_minutes": end_minutes,
        "timezone": tz_name if isinstance(tz_name, str) and tz_name.strip() else "UTC",
    }


def _normalize_holidays(holidays: Any) -> set[str]:
    result: set[str] = set()
    if not isinstance(holidays, (list, tuple, set)):
        return result
    for item in holidays:
        if isinstance(item, str) and item.strip():
            result.add(item.strip()[:10])
    return result


def _normalize_policies(policies: Any) -> dict:
    merged: dict[str, dict] = {}
    for priority in PRIORITIES:
        default = DEFAULT_SLA_POLICIES[priority]
        merged[priority] = {
            "priority": priority,
            "first_response_minutes": int(default["first_response_minutes"]),
            "resolution_minutes": int(default["resolution_minutes"]),
        }
    if isinstance(policies, dict):
        for key, value in policies.items():
            if not isinstance(key, str):
                continue
            priority = key.strip().upper()
            if priority not in PRIORITIES:
                continue
            if isinstance(value, dict):
                merged[priority] = _coerce_policy(priority, value, merged[priority])
            else:
                try:
                    policy = SlaPolicy(
                        priority=priority,
                        first_response_minutes=int(value),
                        resolution_minutes=int(value),
                    )
                    policy.validate()
                    merged[priority] = policy.to_dict()
                except (ModelValidationError, TypeError, ValueError):
                    continue
    return merged


def _coerce_policy(priority: str, value: dict, fallback: dict) -> dict:
    response_minutes = _positive_minutes(
        value.get("first_response_minutes"), fallback["first_response_minutes"]
    )
    resolution_minutes = _positive_minutes(
        value.get("resolution_minutes"), fallback["resolution_minutes"]
    )
    return {
        "priority": priority,
        "first_response_minutes": response_minutes,
        "resolution_minutes": resolution_minutes,
    }


def _positive_minutes(value: Any, fallback: int) -> int:
    try:
        if isinstance(value, bool):
            raise TypeError
        number = int(value)
    except (TypeError, ValueError):
        return int(fallback)
    if number <= 0:
        return int(fallback)
    return number


def _is_business_day(day: datetime, weekdays: list[int], holidays: set[str]) -> bool:
    if day.isoweekday() not in weekdays:
        return False
    return day.strftime("%Y-%m-%d") not in holidays


def _window_of(day: datetime, config: dict) -> tuple[datetime, datetime]:
    start_minutes = int(config["start_minutes"])
    end_minutes = int(config["end_minutes"])
    base = day.astimezone(timezone.utc)
    window_start = base.replace(
        hour=start_minutes // 60, minute=start_minutes % 60, second=0, microsecond=0
    )
    window_end = base.replace(
        hour=end_minutes // 60, minute=end_minutes % 60, second=0, microsecond=0
    )
    return window_start, window_end


def _add_business_minutes(
    cursor: datetime, minutes: int, config: dict, holidays: set[str]
) -> datetime:
    remaining = int(max(minutes, 0))
    weekdays = config["weekdays"]
    current = cursor.astimezone(timezone.utc)
    for _ in range(MAX_LOOP_DAYS):
        if not _is_business_day(current, weekdays, holidays):
            current = (current + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            continue
        window_start, window_end = _window_of(current, config)
        if current < window_start:
            current = window_start
        if current >= window_end:
            current = (current + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            continue
        available = int((window_end - current).total_seconds() // 60)
        if remaining <= available:
            return current + timedelta(minutes=remaining)
        remaining -= available
        current = (current + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    return current + timedelta(minutes=remaining)


def calculate_due_times(
    start_iso: str,
    priority: str,
    work_hours: dict,
    holidays: list[str],
    policies: dict,
) -> dict:
    """Compute first response / resolution due times inside business hours."""
    normalized_priority = str(priority).strip().upper() if isinstance(priority, str) else ""
    if normalized_priority not in PRIORITIES:
        raise ServiceError(400, "VALIDATION_ERROR", "priority 必须为 P1、P2、P3、P4 之一")
    start = _parse_instant(start_iso)
    config = _normalize_work_hours(work_hours)
    holiday_set = _normalize_holidays(holidays)
    policy_map = _normalize_policies(policies)
    policy = policy_map[normalized_priority]
    first_response_due = _add_business_minutes(
        start, int(policy["first_response_minutes"]), config, holiday_set
    )
    resolution_due = _add_business_minutes(
        start, int(policy["resolution_minutes"]), config, holiday_set
    )
    return {
        "first_response_due_at": _format_z(first_response_due),
        "resolution_due_at": _format_z(resolution_due),
    }


# ---------------------------------------------------------------------------
# storage helpers
# ---------------------------------------------------------------------------
def _resolve_data_dir(data_dir: str | None = None) -> str:
    if isinstance(data_dir, str) and data_dir.strip():
        return data_dir
    env_dir = os.environ.get("DATA_DIR")
    if isinstance(env_dir, str) and env_dir.strip():
        return env_dir
    return "data"


def _read_json_file(path: str, default: Any, strict: bool = False) -> Any:
    """Read a JSON file.

    When ``strict`` is true the caller treats the file as authoritative storage:
    a missing file still yields ``default`` (first run), but an unreadable or
    corrupted file raises instead of silently returning ``default`` so that a
    later write can never wipe previously stored records.
    """
    name = os.path.basename(path)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except FileNotFoundError:
        return default
    except OSError as exc:
        if strict:
            raise ServiceError(500, "STORAGE_ERROR", f"数据文件 {name} 读取失败: {exc}") from exc
        return default
    if not raw.strip():
        if strict:
            raise ServiceError(500, "STORAGE_ERROR", f"数据文件 {name} 内容为空，拒绝覆盖写")
        return default
    try:
        return json.loads(raw)
    except ValueError as exc:
        if strict:
            raise ServiceError(
                500, "STORAGE_ERROR", f"数据文件 {name} 解析失败，拒绝覆盖写"
            ) from exc
        return default


def _atomic_write_json(path: str, payload: Any) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory, prefix=".tmp-", suffix=".json", delete=False
    )
    tmp_path = handle.name
    try:
        with handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _read_tickets(data_dir: str) -> list[dict]:
    path = os.path.join(data_dir, TICKETS_FILE)
    data = _read_json_file(path, [], strict=True)
    if isinstance(data, dict):
        candidate = data.get("items") if isinstance(data.get("items"), list) else None
        if candidate is None:
            raise ServiceError(500, "STORAGE_ERROR", "工单存储结构非法，拒绝覆盖写")
        return [item for item in candidate if isinstance(item, dict)]
    if not isinstance(data, list):
        raise ServiceError(500, "STORAGE_ERROR", "工单存储结构非法，拒绝覆盖写")
    return [item for item in data if isinstance(item, dict)]


def _backup_file(path: str) -> None:
    """Keep a copy of the previous file content before an atomic overwrite."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError:
        return
    if not raw.strip():
        return
    try:
        with open(f"{path}.bak", "wb") as backup:
            backup.write(raw)
            backup.flush()
            os.fsync(backup.fileno())
    except OSError:
        return


def _write_tickets(data_dir: str, tickets: list[dict]) -> None:
    os.makedirs(data_dir, exist_ok=True)
    path = os.path.join(data_dir, TICKETS_FILE)
    _backup_file(path)
    _atomic_write_json(path, tickets)


def _tenant_sla_config(tenant_id: str, data_dir: str) -> dict:
    path = os.path.join(data_dir, SLA_FILE)
    raw = _read_json_file(path, {}, strict=True)
    if not isinstance(raw, dict):
        raise ServiceError(500, "STORAGE_ERROR", "SLA 数据必须为对象")
    entry = raw.get(tenant_id)
    if not isinstance(entry, dict):
        entry = raw.get(DEFAULT_TENANT_KEY)
    if not isinstance(entry, dict):
        entry = {}
    normalized = _normalize_work_hours(entry.get("work_hours"))
    return {
        "work_hours": {
            "weekdays": normalized["weekdays"],
            "start": f"{normalized['start_time'][0]:02d}:{normalized['start_time'][1]:02d}",
            "end": f"{normalized['end_time'][0]:02d}:{normalized['end_time'][1]:02d}",
            "timezone": normalized["timezone"],
        },
        "holidays": sorted(_normalize_holidays(entry.get("holidays"))),
        "policies": _normalize_policies(entry.get("policies")),
    }


# ---------------------------------------------------------------------------
# actor helpers
# ---------------------------------------------------------------------------
def _require_actor(actor: Any) -> dict:
    if not isinstance(actor, dict):
        raise ServiceError(401, "UNAUTHENTICATED", "未登录或会话无效")
    user_id = actor.get("id") or actor.get("user_id")
    tenant_id = actor.get("tenant_id")
    if not isinstance(user_id, str) or not user_id.strip():
        raise ServiceError(401, "UNAUTHENTICATED", "未登录或会话无效")
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ServiceError(401, "UNAUTHENTICATED", "未登录或会话无效")
    role = actor.get("role")
    return {
        "id": user_id.strip(),
        "user_id": user_id.strip(),
        "tenant_id": tenant_id.strip(),
        "role": role.strip() if isinstance(role, str) else "",
    }


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------
def create_ticket(
    title: str,
    description: str,
    priority: str,
    actor: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """Create a ticket for the acting employee and return the ticket object."""
    resolved_actor = _require_actor(actor)
    if resolved_actor["role"] != "employee":
        raise ServiceError(403, "FORBIDDEN", "只有员工可以创建工单")
    try:
        request = TicketCreateRequest(
            title=title if isinstance(title, str) else "",
            description=description if isinstance(description, str) else "",
            priority=priority if isinstance(priority, str) else "",
        )
        if title is not None and not isinstance(title, str):
            raise ModelValidationError("title 必须为字符串")
        if description is not None and not isinstance(description, str):
            raise ModelValidationError("description 必须为字符串")
        if priority is not None and not isinstance(priority, str):
            raise ModelValidationError("priority 必须为字符串")
        request.validate()
    except ModelValidationError as exc:
        raise ServiceError(400, "VALIDATION_ERROR", str(exc)) from exc

    directory = _resolve_data_dir(data_dir)
    created_at = _resolve_now(now)
    sla_config = _tenant_sla_config(resolved_actor["tenant_id"], directory)
    due = calculate_due_times(
        _format_z(created_at),
        request.priority,
        sla_config["work_hours"],
        sla_config["holidays"],
        sla_config["policies"],
    )
    tenant_prefix = resolved_actor["tenant_id"][:8]
    ticket = Ticket(
        id=f"tkt_{tenant_prefix}_{uuid.uuid4().hex[:12]}",
        tenant_id=resolved_actor["tenant_id"],
        title=request.title,
        description=request.description,
        priority=request.priority,
        status="new",
        created_by=resolved_actor["id"],
        assignee_id=None,
        first_response_due_at=due["first_response_due_at"],
        resolution_due_at=due["resolution_due_at"],
        first_response_at=None,
        resolved_at=None,
        closed_at=None,
        version=1,
        created_at=_format_z(created_at),
        updated_at=_format_z(created_at),
    )
    ticket.validate()
    record = ticket.to_dict()
    with _WRITE_LOCK:
        tickets = _read_tickets(directory)
        tickets.append(record)
        _write_tickets(directory, tickets)
    return record


def list_sla_policies(actor: dict, data_dir: str | None = None) -> dict:
    """Return the P1-P4 SLA policy list of the acting tenant."""
    resolved_actor = _require_actor(actor)
    directory = _resolve_data_dir(data_dir)
    sla_config = _tenant_sla_config(resolved_actor["tenant_id"], directory)
    policies = sla_config["policies"]
    items = [
        SlaPolicy(
            priority=priority,
            first_response_minutes=int(policies[priority]["first_response_minutes"]),
            resolution_minutes=int(policies[priority]["resolution_minutes"]),
        )
        for priority in PRIORITIES
    ]
    return SlaPolicyList(items=items).to_dict()
