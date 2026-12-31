"""M6 统计与审计：数据模型与校验。

本模块只依赖 Python 标准库，提供：
- 审计记录（AuditLog）模型与校验
- 统计汇总（StatsSummary）模型与校验
- 审计动作常量与统一时间工具（APP_NOW 口径）
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

TZ = timezone(timedelta(hours=8))

# 审计动作常量（冻结契约中要求的 action 取值）
ACTION_SCHEDULE_CREATE = "schedule.create"
ACTION_APPOINTMENT_CREATE = "appointment.create"
ACTION_APPOINTMENT_CANCEL = "appointment.cancel"
ACTION_APPOINTMENT_COMPLETE = "appointment.complete"
ACTION_WAITLIST_JOIN = "waitlist.join"
ACTION_WAITLIST_PROMOTE = "waitlist.promote"

KNOWN_ACTIONS = (
    ACTION_SCHEDULE_CREATE,
    ACTION_APPOINTMENT_CREATE,
    ACTION_APPOINTMENT_CANCEL,
    ACTION_APPOINTMENT_COMPLETE,
    ACTION_WAITLIST_JOIN,
    ACTION_WAITLIST_PROMOTE,
)

# 统计汇总必须包含的数值字段
STATS_FIELDS = (
    "bookedCount",
    "cancelledCount",
    "completedCount",
    "waitingCount",
    "scheduleCount",
)

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ValidationError(ValueError):
    """参数非法（对应 HTTP 400）。"""


class NotFoundError(LookupError):
    """对象不存在（对应 HTTP 404）。"""


class ConflictError(RuntimeError):
    """状态冲突（对应 HTTP 409）。"""


class ForbiddenError(PermissionError):
    """越权（对应 HTTP 403）。"""


class UnauthorizedError(RuntimeError):
    """未登录（对应 HTTP 401）。"""


def now() -> datetime:
    """统一业务时间：优先读取 APP_NOW，其次 APP_NOW 环境变量，最后系统时间。"""
    raw = os.environ.get("APP_NOW")
    if raw:
        parsed = parse_iso_datetime(raw)
        if parsed is not None:
            return parsed
    return datetime.now(TZ)


def parse_iso_datetime(value: Any) -> Optional[datetime]:
    """解析带时区 ISO 时间字符串；无时区按 +08:00 处理。"""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=TZ)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TZ)
    return parsed


def format_iso_datetime(value: datetime) -> str:
    """输出带时区的 ISO 时间字符串（+08:00 口径）。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=TZ)
    return value.astimezone(TZ).isoformat()


def today_str() -> str:
    """当前业务日期（APP_NOW 的 +08:00 日期）。"""
    return now().astimezone(TZ).date().isoformat()


def validate_date_str(value: Any, field_name: str = "date") -> str:
    """校验 YYYY-MM-DD 日期字符串。"""
    if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
        raise ValidationError(f"{field_name} 必须为 YYYY-MM-DD 格式")
    text = value.strip()
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ValidationError(f"{field_name} 不是合法日期") from exc
    return text


def validate_optional_date_str(value: Any, field_name: str = "date") -> Optional[str]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return validate_date_str(value, field_name)


def validate_optional_str(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} 必须为字符串")
    text = value.strip()
    return text or None


def validate_limit(value: Any, default: int = 200, maximum: int = 1000) -> int:
    """校验审计日志条数限制参数。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        raise ValidationError("limit 必须为正整数")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValidationError("limit 必须为正整数") from exc
    if parsed <= 0 or parsed > maximum:
        raise ValidationError(f"limit 必须在 1-{maximum} 之间")
    return parsed


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


@dataclass
class AuditLog:
    """审计记录。"""

    id: str
    action: str
    actorId: Optional[str] = None
    actorRole: Optional[str] = None
    targetType: Optional[str] = None
    targetId: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)
    createdAt: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "actorId": self.actorId,
            "actorRole": self.actorRole,
            "targetType": self.targetType,
            "targetId": self.targetId,
            "detail": dict(self.detail),
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AuditLog":
        if not isinstance(data, dict):
            raise ValidationError("审计记录格式非法")
        action = data.get("action")
        if not isinstance(action, str) or not action.strip():
            raise ValidationError("审计记录缺少 action")
        detail = data.get("detail")
        if not isinstance(detail, dict):
            detail = {}
        return cls(
            id=str(data.get("id") or new_id("audit")),
            action=action.strip(),
            actorId=data.get("actorId"),
            actorRole=data.get("actorRole"),
            targetType=data.get("targetType"),
            targetId=data.get("targetId"),
            detail=dict(detail),
            createdAt=str(data.get("createdAt") or format_iso_datetime(now())),
        )


def resolve_now(value: Any = None) -> datetime:
    """把外部传入的 now（ISO 字符串 / datetime / None）统一解析为带时区 datetime。

    None 时回落到 ``now()``（APP_NOW 口径）。
    """
    if value is None:
        return now()
    parsed = parse_iso_datetime(value)
    if parsed is None:
        raise ValidationError("now 必须为带时区的 ISO 时间字符串")
    return parsed


def build_audit_log(
    action: str,
    actor: Optional[Dict[str, Any]] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    detail: Optional[Dict[str, Any]] = None,
    now: Any = None,
) -> AuditLog:
    """构造一条审计记录（不落盘）。``now`` 可显式指定业务时间（APP_NOW 口径）。"""
    if not isinstance(action, str) or not action.strip():
        raise ValidationError("action 不能为空")
    actor = actor or {}
    if not isinstance(actor, dict):
        raise ValidationError("actor 必须为对象")
    if detail is not None and not isinstance(detail, dict):
        raise ValidationError("detail 必须为对象")
    return AuditLog(
        id=new_id("audit"),
        action=action.strip(),
        actorId=actor.get("id") or actor.get("userId") or actor.get("username"),
        actorRole=actor.get("role"),
        targetType=target_type,
        targetId=target_id,
        detail=dict(detail or {}),
        createdAt=format_iso_datetime(resolve_now(now)),
    )


@dataclass
class StatsSummary:
    """统计汇总。"""

    bookedCount: int = 0
    cancelledCount: int = 0
    completedCount: int = 0
    waitingCount: int = 0
    scheduleCount: int = 0

    def to_dict(self) -> Dict[str, int]:
        return {
            "bookedCount": int(self.bookedCount),
            "cancelledCount": int(self.cancelledCount),
            "completedCount": int(self.completedCount),
            "waitingCount": int(self.waitingCount),
            "scheduleCount": int(self.scheduleCount),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StatsSummary":
        if not isinstance(data, dict):
            raise ValidationError("统计汇总格式非法")
        values: Dict[str, int] = {}
        for name in STATS_FIELDS:
            raw = data.get(name, 0)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise ValidationError(f"{name} 必须为数值")
            values[name] = int(raw)
        return cls(**values)


def compute_stats(
    appointments: Iterable[Dict[str, Any]],
    waitlist: Iterable[Dict[str, Any]],
    schedules: Iterable[Dict[str, Any]],
) -> StatsSummary:
    """根据预约、候补、排班记录计算统计汇总。"""
    summary = StatsSummary()
    for item in appointments or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        if status == "booked":
            summary.bookedCount += 1
        elif status == "cancelled":
            summary.cancelledCount += 1
        elif status == "completed":
            summary.completedCount += 1
    for item in waitlist or []:
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").strip().lower()
        if status == "waiting":
            summary.waitingCount += 1
    for _ in schedules or []:
        summary.scheduleCount += 1
    return summary


def _audit_sort_key(item: Dict[str, Any]) -> str:
    """审计记录排序键：优先按解析后的时间（APP_NOW 口径），无法解析时退回原始字符串。"""
    raw = item.get("createdAt")
    parsed = parse_iso_datetime(raw)
    if parsed is not None:
        return format_iso_datetime(parsed)
    return str(raw or "")


def filter_audit_logs(
    logs: Iterable[Dict[str, Any]],
    action: Optional[str] = None,
    actorId: Optional[str] = None,
    targetId: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """按条件过滤审计记录，按时间倒序返回。"""
    result: List[Dict[str, Any]] = []
    for item in logs or []:
        if not isinstance(item, dict):
            continue
        if action and str(item.get("action") or "") != action:
            continue
        if actorId and str(item.get("actorId") or "") != actorId:
            continue
        if targetId and str(item.get("targetId") or "") != targetId:
            continue
        result.append(item)
    result.sort(key=_audit_sort_key, reverse=True)
    if limit is not None:
        result = result[:limit]
    return result
