"""M8 统计与审计：数据模型与校验。

仅使用 Python 标准库。所有金额字段均为整数分，时间统一使用项目业务时间 APP_NOW。
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

ITEM_STATUSES = (
    "PENDING",
    "BIDDING",
    "REJECTED",
    "CLOSED",
    "SOLD",
    "CANCELLED",
)

ORDER_STATUSES = (
    "PENDING_PAYMENT",
    "PAID",
    "CANCELLED",
    "REFUNDED",
    "COMPLETED",
)

DISPUTE_STATUSES = (
    "OPEN",
    "RESOLVED_REFUND",
    "RESOLVED_RELEASE",
    "REJECTED",
)

AUDIT_ACTIONS = (
    "ITEM_CREATE",
    "ITEM_APPROVE",
    "ITEM_REJECT",
    "BID_CREATE",
    "AUCTION_SCAN",
    "ORDER_CREATE",
    "ORDER_PAY",
    "REVIEW_CREATE",
    "DISPUTE_CREATE",
    "DISPUTE_RESOLVE",
)

# 审计动作 -> 中文标签（供前端/接口展示）
AUDIT_ACTION_LABELS = {
    "ITEM_CREATE": "发布商品",
    "ITEM_APPROVE": "审核通过",
    "ITEM_REJECT": "审核拒绝",
    "BID_CREATE": "出价",
    "AUCTION_SCAN": "到期扫描",
    "ORDER_CREATE": "创建订单",
    "ORDER_PAY": "模拟支付",
    "REVIEW_CREATE": "评价",
    "DISPUTE_CREATE": "发起争议",
    "DISPUTE_RESOLVE": "争议裁决",
}

DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 200

# 进行中的争议状态
OPEN_DISPUTE_STATUSES = ("OPEN",)

# 进行中的拍卖：商品处于竞价中
ACTIVE_AUCTION_ITEM_STATUSES = ("BIDDING",)


# ---------------------------------------------------------------------------
# 业务时间
# ---------------------------------------------------------------------------

def app_now() -> datetime:
    """返回项目业务时间 APP_NOW（UTC aware）。

    环境变量 APP_NOW 支持 ISO8601 字符串（如 2025-01-01T00:00:00Z）。
    未设置时回退到当前 UTC 时间。
    """
    raw = os.environ.get("APP_NOW")
    if raw:
        parsed = parse_datetime(raw)
        if parsed is not None:
            return parsed
    return datetime.now(timezone.utc)


def parse_datetime(value):
    """解析 ISO8601 时间字符串为 UTC aware datetime；失败返回 None。"""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_datetime(value: datetime) -> str:
    """把 datetime 序列化为 ISO8601 UTC 字符串（毫秒精度）。"""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def now_iso() -> str:
    """当前业务时间的 ISO8601 字符串。"""
    return format_datetime(app_now())


# ---------------------------------------------------------------------------
# 校验工具
# ---------------------------------------------------------------------------

class ValidationError(ValueError):
    """参数校验失败（对应 HTTP 400）。"""


def ensure_int(value, field: str, *, minimum=None, maximum=None) -> int:
    """严格整数校验：拒绝 bool、float、字符串数字。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError(f"{field} 必须为整数")
    if minimum is not None and value < minimum:
        raise ValidationError(f"{field} 不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise ValidationError(f"{field} 不能大于 {maximum}")
    return value


def parse_positive_int(value, field: str, default: int) -> int:
    """解析查询参数中的正整数（字符串形式），非法时抛 ValidationError。"""
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValidationError(f"{field} 必须为正整数")
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        if not text.isdigit():
            raise ValidationError(f"{field} 必须为正整数")
        number = int(text)
    else:
        raise ValidationError(f"{field} 必须为正整数")
    if number < 1:
        raise ValidationError(f"{field} 必须为正整数")
    return number


def normalize_pagination(page=None, page_size=None):
    """规范化分页参数，返回 (page, pageSize)。"""
    page_no = parse_positive_int(page, "page", DEFAULT_PAGE)
    size = parse_positive_int(page_size, "pageSize", DEFAULT_PAGE_SIZE)
    if size > MAX_PAGE_SIZE:
        size = MAX_PAGE_SIZE
    return page_no, size


def normalize_action_filter(action) -> str | None:
    """规范化审计动作筛选参数。"""
    if action is None:
        return None
    if not isinstance(action, str):
        raise ValidationError("action 必须为字符串")
    text = action.strip().upper()
    if not text:
        return None
    if text not in AUDIT_ACTIONS:
        raise ValidationError(f"action 非法：{action}")
    return text


def normalize_actor_role_filter(role) -> str | None:
    """规范化角色筛选参数。"""
    if role is None:
        return None
    if not isinstance(role, str):
        raise ValidationError("actorRole 必须为字符串")
    text = role.strip().upper()
    if not text:
        return None
    if text not in ("STUDENT", "ADMIN"):
        raise ValidationError(f"actorRole 非法：{role}")
    return text


# ---------------------------------------------------------------------------
# 统计模型
# ---------------------------------------------------------------------------

def empty_distribution(keys) -> dict:
    """构造所有键计数为 0 的分布字典。"""
    return {key: 0 for key in keys}


def build_item_status_distribution(items) -> dict:
    """统计商品状态分布，保证所有已知状态键存在。"""
    distribution = empty_distribution(ITEM_STATUSES)
    for item in items or []:
        status = item.get("status") if isinstance(item, dict) else None
        if not isinstance(status, str) or not status:
            continue
        distribution[status] = distribution.get(status, 0) + 1
    return distribution


def build_order_status_distribution(orders) -> dict:
    """统计订单状态分布，保证所有已知状态键存在。"""
    distribution = empty_distribution(ORDER_STATUSES)
    for order in orders or []:
        status = order.get("status") if isinstance(order, dict) else None
        if not isinstance(status, str) or not status:
            continue
        distribution[status] = distribution.get(status, 0) + 1
    return distribution


def count_open_disputes(disputes) -> int:
    """统计进行中的争议数量。"""
    total = 0
    for dispute in disputes or []:
        if not isinstance(dispute, dict):
            continue
        if dispute.get("status") in OPEN_DISPUTE_STATUSES:
            total += 1
    return total


def count_active_auctions(items) -> int:
    """统计进行中的拍卖数量（商品处于 BIDDING 状态）。"""
    total = 0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("status") in ACTIVE_AUCTION_ITEM_STATUSES:
            total += 1
    return total


def build_stats(db: dict) -> dict:
    """根据本地数据构建管理员统计视图。"""
    db = db if isinstance(db, dict) else {}
    users = db.get("users") or []
    items = db.get("items") or []
    orders = db.get("orders") or []
    disputes = db.get("disputes") or []
    bids = db.get("bids") or []

    item_distribution = build_item_status_distribution(items)
    order_distribution = build_order_status_distribution(orders)

    return {
        "userCount": len(users),
        "itemCount": len(items),
        "orderCount": len(orders),
        "bidCount": len(bids),
        "itemStatusDistribution": item_distribution,
        "orderStatusDistribution": order_distribution,
        "openDisputeCount": count_open_disputes(disputes),
        "activeAuctionCount": count_active_auctions(items),
        "generatedAt": now_iso(),
    }


# ---------------------------------------------------------------------------
# 审计模型
# ---------------------------------------------------------------------------

def build_audit_record(
    *,
    action: str,
    actor_id=None,
    actor_role=None,
    target_type=None,
    target_id=None,
    detail=None,
    created_at=None,
) -> dict:
    """构造一条审计记录。"""
    if action not in AUDIT_ACTIONS:
        raise ValidationError(f"action 非法：{action}")
    return {
        "id": None,
        "action": action,
        "actionLabel": AUDIT_ACTION_LABELS.get(action, action),
        "actorId": actor_id,
        "actorRole": actor_role,
        "targetType": target_type,
        "targetId": target_id,
        "detail": detail if isinstance(detail, dict) else {},
        "createdAt": created_at or now_iso(),
    }


def audit_sort_key(record: dict):
    """审计记录排序键：按 createdAt 倒序，同一时间按 id 倒序。"""
    created = parse_datetime(record.get("createdAt")) if isinstance(record, dict) else None
    timestamp = created.timestamp() if created is not None else 0.0
    record_id = record.get("id") if isinstance(record, dict) else None
    if isinstance(record_id, int):
        id_key = record_id
    else:
        id_key = 0
    return (timestamp, id_key)


def sort_audits_desc(records) -> list:
    """按时间倒序排序审计记录。"""
    items = [r for r in (records or []) if isinstance(r, dict)]
    return sorted(items, key=audit_sort_key, reverse=True)


def filter_audits(records, *, action=None, actor_id=None, actor_role=None, target_type=None, target_id=None) -> list:
    """按条件筛选审计记录。"""
    result = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        if action and record.get("action") != action:
            continue
        if actor_id is not None and record.get("actorId") != actor_id:
            continue
        if actor_role and record.get("actorRole") != actor_role:
            continue
        if target_type and record.get("targetType") != target_type:
            continue
        if target_id is not None and record.get("targetId") != target_id:
            continue
        result.append(record)
    return result


def paginate(records, page: int, page_size: int) -> dict:
    """对列表分页，返回 {items, page, pageSize, total, totalPages}。"""
    total = len(records)
    total_pages = (total + page_size - 1) // page_size if page_size > 0 else 0
    start = (page - 1) * page_size
    end = start + page_size
    return {
        "items": list(records[start:end]) if start < total else [],
        "page": page,
        "pageSize": page_size,
        "total": total,
        "totalPages": total_pages,
    }
