"""前端界面与交互规范（M9）数据模型与校验。

纯数据/常量与校验函数，不依赖第三方库；金额一律整数分。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

ROUTE_LOGIN = "/login"
ROUTE_STUDENT_MARKET = "/student/market"
ROUTE_STUDENT_ITEM_DETAIL = "/student/items/{id}"
ROUTE_STUDENT_MY_ITEMS = "/student/my-items"
ROUTE_STUDENT_ORDERS = "/student/orders"
ROUTE_ADMIN_REVIEW = "/admin/review"
ROUTE_ADMIN_AUCTIONS = "/admin/auctions"
ROUTE_ADMIN_DISPUTES = "/admin/disputes"
ROUTE_ADMIN_STATS = "/admin/stats"
ROUTE_ADMIN_AUDITS = "/admin/audits"

STUDENT_ROUTES: Tuple[str, ...] = (
    ROUTE_STUDENT_MARKET,
    ROUTE_STUDENT_ITEM_DETAIL,
    ROUTE_STUDENT_MY_ITEMS,
    ROUTE_STUDENT_ORDERS,
)
ADMIN_ROUTES: Tuple[str, ...] = (
    ROUTE_ADMIN_REVIEW,
    ROUTE_ADMIN_AUCTIONS,
    ROUTE_ADMIN_DISPUTES,
    ROUTE_ADMIN_STATS,
    ROUTE_ADMIN_AUDITS,
)
ALL_PAGE_ROUTES: Tuple[str, ...] = (ROUTE_LOGIN,) + STUDENT_ROUTES + ADMIN_ROUTES

STUDENT_NAV: Tuple[Tuple[str, str], ...] = (
    ("/student/market", "学生集市"),
    ("/student/my-items", "我的商品"),
    ("/student/orders", "我的订单"),
)
ADMIN_NAV: Tuple[Tuple[str, str], ...] = (
    ("/admin/review", "审核队列"),
    ("/admin/auctions", "拍卖管理"),
    ("/admin/disputes", "争议处理"),
    ("/admin/stats", "统计与审计"),
)

# 语义色
COLOR_GREEN = "#1a7f37"
COLOR_ORANGE = "#b45309"
COLOR_RED = "#c62828"
COLOR_PRICE = "#1b1b1b"

STATUS_BADGE_CLASS = "status-badge"
CURRENT_PRICE_CLASS = "current-price"
ITEM_GRID_CLASS = "item-grid"
ITEM_CARD_CLASS = "item-card"
ADMIN_SIDEBAR_CLASS = "admin-sidebar"
OUTBID_TOAST_CLASS = "outbid-toast"
ORDER_STEPS_CLASS = "order-steps"
DISPUTE_TIMELINE_CLASS = "dispute-timeline"

STATUS_SEMANTICS: Dict[str, Tuple[str, str]] = {
    "BIDDING": (COLOR_GREEN, "竞价中"),
    "PENDING": (COLOR_ORANGE, "待审核"),
    "ENDING_SOON": (COLOR_ORANGE, "即将结束"),
    "REJECTED": (COLOR_RED, "已拒绝"),
    "DISPUTED": (COLOR_RED, "争议中"),
    "VIOLATION": (COLOR_RED, "违规"),
    "SOLD": (COLOR_GREEN, "已成交"),
    "CLOSED": (COLOR_GREEN, "已关闭"),
    "PENDING_PAYMENT": (COLOR_ORANGE, "待付款"),
    "PAID": (COLOR_GREEN, "已支付"),
    "COMPLETED": (COLOR_GREEN, "已完成"),
    "REFUNDED": (COLOR_RED, "已退款"),
}

ENDING_SOON_SECONDS = 120

ORDER_STEP_NODES: Tuple[str, ...] = ("待付款", "已支付", "已完成")
ORDER_STATUS_STEP_INDEX: Dict[str, int] = {
    "PENDING_PAYMENT": 0,
    "PAID": 1,
    "COMPLETED": 2,
    "REFUNDED": 2,
}

DISPUTE_STATUS_LABELS: Dict[str, str] = {
    "OPEN": "待裁决",
    "RESOLVED_REFUND": "已退款",
    "RESOLVED_RELEASE": "已放款",
    "REJECTED": "已驳回",
}

CATEGORY_LABELS: Dict[str, str] = {
    "BOOK": "图书",
    "ELECTRONICS": "电子",
    "DAILY": "日用",
    "OTHER": "其他",
}
CATEGORIES: Tuple[str, ...] = tuple(CATEGORY_LABELS.keys())


class ValidationError(ValueError):
    """输入校验失败。"""


def is_int_cents(value: Any) -> bool:
    if isinstance(value, bool) or isinstance(value, float):
        return False
    return isinstance(value, int) and value > 0


def validate_title(title: Any) -> str:
    if not isinstance(title, str):
        raise ValidationError("title 必须为字符串")
    text = title.strip()
    if not (1 <= len(text) <= 100):
        raise ValidationError("title 长度需在 1-100 字符之间")
    return text


def validate_description(description: Any) -> str:
    if not isinstance(description, str):
        raise ValidationError("description 必须为字符串")
    text = description.strip()
    if not (1 <= len(text) <= 2000):
        raise ValidationError("description 长度需在 1-2000 字符之间")
    return text


def validate_category(category: Any) -> str:
    if not isinstance(category, str) or category not in CATEGORIES:
        raise ValidationError("category 必须为 BOOK/ELECTRONICS/DAILY/OTHER")
    return category


def validate_cents(value: Any, field: str) -> int:
    if not is_int_cents(value):
        raise ValidationError("%s 必须为正整数（分）" % field)
    return int(value)


def validate_reason(reason: Any) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise ValidationError("reason 必填")
    return reason.strip()


def format_price(cents: int) -> str:
    if not isinstance(cents, int) or isinstance(cents, bool):
        raise ValidationError("金额必须为整数分")
    sign = "-" if cents < 0 else ""
    yuan, fen = divmod(abs(cents), 100)
    return "%s¥%d.%02d" % (sign, yuan, fen)


def format_countdown(seconds: int) -> str:
    if not isinstance(seconds, int) or isinstance(seconds, bool):
        raise ValidationError("秒数必须为整数")
    if seconds < 0:
        seconds = 0
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return "%02d:%02d:%02d" % (hours, minutes, secs)
    return "%02d:%02d" % (minutes, secs)


def status_semantic(status: str) -> Tuple[str, str]:
    return STATUS_SEMANTICS.get(status, (COLOR_GREEN, status))


def is_ending_soon(remaining_seconds: int) -> bool:
    return 0 <= remaining_seconds <= ENDING_SOON_SECONDS


def order_step_index(status: str) -> int:
    return ORDER_STATUS_STEP_INDEX.get(status, 0)


def dispute_status_label(status: str) -> str:
    return DISPUTE_STATUS_LABELS.get(status, status)


PAGE_META: Dict[str, Dict[str, Any]] = {
    ROUTE_LOGIN: {
        "title": "登录",
        "description": "使用校园账号登录，学生进入集市，管理员进入工作台。",
        "primaryAction": "登录",
        "filters": [],
        "emptyState": "请输入账号与密码后登录。",
        "layout": "auth",
    },
    ROUTE_STUDENT_MARKET: {
        "title": "学生集市",
        "description": "浏览校园二手好物，参与竞价，出价即有机会中标。",
        "primaryAction": "发布商品",
        "filters": ["关键词", "分类", "价格区间", "状态", "排序"],
        "emptyState": "暂无符合条件的商品，换个筛选条件试试。",
        "layout": "market",
    },
    ROUTE_STUDENT_ITEM_DETAIL: {
        "title": "商品详情",
        "description": "查看商品信息与出价记录，按规则出价参与竞价。",
        "primaryAction": "我要出价",
        "filters": [],
        "emptyState": "该商品暂无出价记录，快来抢占第一口价。",
        "layout": "market",
    },
    ROUTE_STUDENT_MY_ITEMS: {
        "title": "我的商品",
        "description": "管理我发布的商品，查看审核状态与竞价进展。",
        "primaryAction": "发布商品",
        "filters": ["状态"],
        "emptyState": "你还没有发布任何商品。",
        "layout": "market",
    },
    ROUTE_STUDENT_ORDERS: {
        "title": "我的订单",
        "description": "查看中标订单，完成模拟支付并对已支付订单进行评价。",
        "primaryAction": "模拟支付",
        "filters": ["订单状态"],
        "emptyState": "你还没有订单。",
        "layout": "market",
    },
    ROUTE_ADMIN_REVIEW: {
        "title": "审核队列",
        "description": "审核学生提交的商品，通过或拒绝并记录原因。",
        "primaryAction": "审核通过",
        "filters": ["状态", "关键词"],
        "emptyState": "当前没有待审核商品。",
        "layout": "workbench",
    },
    ROUTE_ADMIN_AUCTIONS: {
        "title": "拍卖管理",
        "description": "扫描到期拍卖，关闭商品并选出最高出价者。",
        "primaryAction": "立即扫描到期拍卖",
        "filters": ["状态"],
        "emptyState": "暂无进行中的拍卖。",
        "layout": "workbench",
    },
    ROUTE_ADMIN_DISPUTES: {
        "title": "争议处理",
        "description": "查看买卖双方诉求，裁决退款、放款或驳回。",
        "primaryAction": "退款",
        "filters": ["争议状态"],
        "emptyState": "当前没有争议工单。",
        "layout": "workbench",
    },
    ROUTE_ADMIN_STATS: {
        "title": "统计与审计",
        "description": "查看平台关键指标与操作审计记录。",
        "primaryAction": "刷新统计",
        "filters": ["时间范围"],
        "emptyState": "暂无统计数据。",
        "layout": "workbench",
    },
    ROUTE_ADMIN_AUDITS: {
        "title": "操作审计",
        "description": "按时间倒序查询关键操作审计记录。",
        "primaryAction": "查询",
        "filters": ["操作类型", "操作人", "时间范围"],
        "emptyState": "暂无审计记录。",
        "layout": "workbench",
    },
}


def page_meta(route: str) -> Dict[str, Any]:
    return PAGE_META.get(route, {
        "title": "页面",
        "description": "",
        "primaryAction": "",
        "filters": [],
        "emptyState": "暂无数据。",
        "layout": "market",
    })


def nav_for_role(role: Optional[str]) -> List[Dict[str, str]]:
    if role == "ADMIN":
        return [{"href": href, "label": label} for href, label in ADMIN_NAV]
    if role == "STUDENT":
        return [{"href": href, "label": label} for href, label in STUDENT_NAV]
    return []


def default_route_for_role(role: Optional[str]) -> str:
    if role == "ADMIN":
        return ROUTE_ADMIN_REVIEW
    if role == "STUDENT":
        return ROUTE_STUDENT_MARKET
    return ROUTE_LOGIN


def item_card_view(item: Dict[str, Any], now: int) -> Dict[str, Any]:
    end_time = int(item.get("endTime") or 0)
    remaining = max(0, end_time - int(now))
    status = str(item.get("status") or "PENDING")
    color, label = status_semantic(status)
    if status == "BIDDING" and is_ending_soon(remaining):
        color, label = status_semantic("ENDING_SOON")
    current_price = item.get("currentPriceCents")
    if current_price is None:
        current_price = item.get("startPriceCents", 0)
    current_price = int(current_price)
    return {
        "id": item.get("id"),
        "title": item.get("title", ""),
        "category": item.get("category", "OTHER"),
        "categoryLabel": CATEGORY_LABELS.get(item.get("category", "OTHER"), "其他"),
        "currentPriceCents": current_price,
        "currentPriceText": format_price(current_price),
        "bidCount": int(item.get("bidCount") or 0),
        "endTime": end_time,
        "remainingSeconds": remaining,
        "countdownText": format_countdown(remaining),
        "status": status,
        "statusLabel": label,
        "statusColor": color,
        "endingSoon": status == "BIDDING" and is_ending_soon(remaining),
    }


def order_card_view(order: Dict[str, Any]) -> Dict[str, Any]:
    status = str(order.get("status") or "PENDING_PAYMENT")
    color, label = status_semantic(status)
    amount = int(order.get("amountCents") or 0)
    step_index = order_step_index(status)
    return {
        "id": order.get("id"),
        "itemId": order.get("itemId"),
        "itemTitle": order.get("itemTitle", ""),
        "amountCents": amount,
        "amountText": format_price(amount),
        "status": status,
        "statusLabel": label,
        "statusColor": color,
        "stepIndex": step_index,
        "steps": [
            {"label": node, "done": idx <= step_index, "current": idx == step_index}
            for idx, node in enumerate(ORDER_STEP_NODES)
        ],
        "canPay": status == "PENDING_PAYMENT",
        "canReview": status == "PAID",
        "canDispute": status in ("PAID", "COMPLETED"),
    }


def dispute_timeline_view(dispute: Dict[str, Any]) -> Dict[str, Any]:
    status = str(dispute.get("status") or "OPEN")
    color, label = status_semantic("DISPUTED" if status == "OPEN" else status)
    created_at = int(dispute.get("createdAt") or 0)
    return {
        "id": dispute.get("id"),
        "orderId": dispute.get("orderId"),
        "status": status,
        "statusLabel": dispute_status_label(status),
        "statusColor": color,
        "createdAt": created_at,
        "createdAtText": format_time(created_at),
        "entries": [
            {"label": "发起争议", "text": format_time(created_at)},
            {"label": "当前状态", "text": dispute_status_label(status)},
        ],
    }


def format_time(ts: int) -> str:
    """秒级时间戳 -> YYYY-MM-DD HH:MM:SS（UTC，纯整数运算）。"""
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        return "-"
    days, rem = divmod(ts, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    year, month, day = _civil_from_days(days)
    return "%04d-%02d-%02d %02d:%02d:%02d" % (year, month, day, hours, minutes, seconds)


def _civil_from_days(days: int) -> Tuple[int, int, int]:
    z = days + 719468
    era = (z if z >= 0 else z - 146096) // 146097
    doe = z - era * 146097
    yoe = (doe - doe // 1460 + doe // 36524 - doe // 146096) // 365
    y = yoe + era * 400
    doy = doe - (365 * yoe + yoe // 4 - yoe // 100)
    mp = (5 * doy + 2) // 153
    d = doy - (153 * mp + 2) // 5 + 1
    m = mp + 3 if mp < 10 else mp - 9
    return (y + 1 if m <= 2 else y), m, d
