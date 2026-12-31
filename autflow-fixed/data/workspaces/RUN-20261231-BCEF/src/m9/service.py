"""前端界面与交互规范（M9）业务逻辑与页面渲染。

纯标准库实现：页面渲染、页面路由、同源 JSON 接口适配。
所有金额为整数分；时间统一读取项目业务时间 APP_NOW。
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import models as M

# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _now() -> int:
    """项目业务时间 APP_NOW（秒级整数时间戳）。"""
    raw = os.environ.get("APP_NOW")
    if raw is not None and str(raw).strip() != "":
        try:
            return int(str(raw).strip())
        except ValueError:
            pass
    return int(time.time())


def _esc(value: Any) -> str:
    text = "" if value is None else str(value)
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


def _json_for_script(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text.replace("</", "<\\/").replace("<!--", "<\\!--")


def _as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _as_list(value: Any) -> List[Any]:
    if isinstance(value, list):
        return value
    return []


def _as_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _first(mapping: Dict[str, Any], keys: Tuple[str, ...], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _status_of(item: Dict[str, Any]) -> str:
    return str(_first(item, ("status", "state"), "PENDING") or "PENDING")


def _item_id(item: Dict[str, Any]) -> str:
    return str(_first(item, ("id", "itemId"), "") or "")


def _item_title(item: Dict[str, Any]) -> str:
    return str(_first(item, ("title", "name"), "") or "")


def _item_category(item: Dict[str, Any]) -> str:
    return str(_first(item, ("category",), "OTHER") or "OTHER")


def _item_start_price(item: Dict[str, Any]) -> int:
    return _as_int(_first(item, ("startPriceCents", "startPrice"), 0), 0)


def _item_current_price(item: Dict[str, Any]) -> int:
    current = _first(item, ("currentPriceCents", "currentPrice"), None)
    if current is None:
        return _item_start_price(item)
    return _as_int(current, 0)


def _item_min_increment(item: Dict[str, Any]) -> int:
    return _as_int(_first(item, ("minIncrementCents", "minIncrement"), 0), 0)


def _item_end_time(item: Dict[str, Any]) -> int:
    return _as_int(_first(item, ("endTime", "endTimeSeconds"), 0), 0)


def _item_bid_count(item: Dict[str, Any]) -> int:
    return _as_int(_first(item, ("bidCount", "bidsCount"), 0), 0)


def _item_owner(item: Dict[str, Any]) -> str:
    return str(_first(item, ("sellerId", "ownerId", "userId", "createdBy"), "") or "")


def _item_reject_reason(item: Dict[str, Any]) -> str:
    return str(_first(item, ("rejectReason", "reason"), "") or "")


def _item_description(item: Dict[str, Any]) -> str:
    return str(_first(item, ("description", "desc"), "") or "")


def _item_winner(item: Dict[str, Any]) -> str:
    return str(_first(item, ("winnerId", "highestBidderId", "topBidderId"), "") or "")


def _order_id(order: Dict[str, Any]) -> str:
    return str(_first(order, ("id", "orderId"), "") or "")


def _order_item_id(order: Dict[str, Any]) -> str:
    return str(_first(order, ("itemId",), "") or "")


def _order_buyer(order: Dict[str, Any]) -> str:
    return str(_first(order, ("buyerId", "userId", "studentId"), "") or "")


def _order_status(order: Dict[str, Any]) -> str:
    return str(_first(order, ("status", "state"), "PENDING_PAYMENT") or "PENDING_PAYMENT")


def _order_amount(order: Dict[str, Any]) -> int:
    return _as_int(_first(order, ("amountCents", "amount", "priceCents"), 0), 0)


def _order_item_title(order: Dict[str, Any], items_by_id: Dict[str, Dict[str, Any]]) -> str:
    title = _first(order, ("itemTitle", "title"), None)
    if title:
        return str(title)
    item = items_by_id.get(_order_item_id(order))
    if item:
        return _item_title(item)
    return ""


def _dispute_id(dispute: Dict[str, Any]) -> str:
    return str(_first(dispute, ("id", "disputeId"), "") or "")


def _dispute_order_id(dispute: Dict[str, Any]) -> str:
    return str(_first(dispute, ("orderId",), "") or "")


def _dispute_status(dispute: Dict[str, Any]) -> str:
    return str(_first(dispute, ("status", "state"), "OPEN") or "OPEN")


def _dispute_created_at(dispute: Dict[str, Any]) -> int:
    return _as_int(_first(dispute, ("createdAt", "createdAtSeconds"), 0), 0)


def _dispute_reason(dispute: Dict[str, Any]) -> str:
    return str(_first(dispute, ("reason", "description", "claim"), "") or "")


def _dispute_initiator(dispute: Dict[str, Any]) -> str:
    return str(_first(dispute, ("initiatorId", "userId", "createdBy"), "") or "")


def _user_id(user: Dict[str, Any]) -> str:
    return str(_first(user, ("id", "userId", "username"), "") or "")


def _user_role(user: Dict[str, Any]) -> str:
    return str(_first(user, ("role",), "STUDENT") or "STUDENT").upper()


def _user_name(user: Dict[str, Any]) -> str:
    return str(_first(user, ("name", "displayName", "username", "id"), "") or "")


# ---------------------------------------------------------------------------
# 数据访问（由宿主应用注入）
# ---------------------------------------------------------------------------

class _Store:
    """对宿主数据层的薄封装，兼容多种注入方式。"""

    def __init__(self, app: Any = None, data: Any = None) -> None:
        self.app = app
        self.data = data

    def _load(self) -> Dict[str, Any]:
        if isinstance(self.data, dict):
            return self.data
        if callable(self.data):
            try:
                loaded = self.data()
                if isinstance(loaded, dict):
                    return loaded
            except Exception:
                pass
        if self.app is not None:
            for attr in ("db", "data", "store", "state"):
                candidate = getattr(self.app, attr, None)
                if isinstance(candidate, dict):
                    return candidate
                if callable(candidate):
                    try:
                        loaded = candidate()
                        if isinstance(loaded, dict):
                            return loaded
                    except Exception:
                        pass
            for attr in ("load_db", "load_data", "read_db", "get_db", "get_data"):
                fn = getattr(self.app, attr, None)
                if callable(fn):
                    try:
                        loaded = fn()
                        if isinstance(loaded, dict):
                            return loaded
                    except Exception:
                        pass
        return {}

    def items(self) -> List[Dict[str, Any]]:
        return [x for x in _as_list(self._load().get("items")) if isinstance(x, dict)]

    def orders(self) -> List[Dict[str, Any]]:
        return [x for x in _as_list(self._load().get("orders")) if isinstance(x, dict)]

    def disputes(self) -> List[Dict[str, Any]]:
        return [x for x in _as_list(self._load().get("disputes")) if isinstance(x, dict)]

    def users(self) -> List[Dict[str, Any]]:
        return [x for x in _as_list(self._load().get("users")) if isinstance(x, dict)]

    def bids(self) -> List[Dict[str, Any]]:
        return [x for x in _as_list(self._load().get("bids")) if isinstance(x, dict)]

    def audits(self) -> List[Dict[str, Any]]:
        return [x for x in _as_list(self._load().get("audits")) if isinstance(x, dict)]

    def extensions(self) -> List[Dict[str, Any]]:
        return [x for x in _as_list(self._load().get("extensions")) if isinstance(x, dict)]

    def reviews(self) -> List[Dict[str, Any]]:
        return [x for x in _as_list(self._load().get("reviews")) if isinstance(x, dict)]

    def scan_result(self) -> Dict[str, Any]:
        scans = [x for x in _as_list(self._load().get("auctionScans")) if isinstance(x, dict)]
        if scans:
            return scans[-1]
        return _as_dict(self._load().get("lastScanResult"))


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------

def _session_user(app: Any, session: Any) -> Optional[Dict[str, Any]]:
    if isinstance(session, dict):
        user = session.get("user")
        if isinstance(user, dict):
            return user
        for key in ("userId", "uid", "username"):
            if session.get(key):
                return {"id": str(session[key]), "role": str(session.get("role") or "STUDENT")}
        return None
    if app is not None:
        for attr in ("current_user", "get_current_user", "session_user"):
            fn = getattr(app, attr, None)
            if callable(fn):
                try:
                    user = fn(session)
                    if isinstance(user, dict):
                        return user
                except Exception:
                    pass
    return None


def _role(user: Optional[Dict[str, Any]]) -> Optional[str]:
    if not user:
        return None
    return _user_role(user)


def _uid(user: Optional[Dict[str, Any]]) -> str:
    if not user:
        return ""
    return _user_id(user)


# ---------------------------------------------------------------------------
# 样式
# ---------------------------------------------------------------------------

BASE_CSS = """
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
    "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  color: #1b1b1b;
  background: #f5f6f8;
  font-size: 14px;
  line-height: 1.6;
}
a { color: inherit; text-decoration: none; }
button { font-family: inherit; font-size: 14px; cursor: pointer; }
input, select, textarea { font-family: inherit; font-size: 14px; }
h1 { font-size: 22px; margin: 0 0 6px; }
h2 { font-size: 17px; margin: 0 0 10px; }
h3 { font-size: 15px; margin: 0 0 8px; }
.page-desc { color: #5b6472; margin: 0 0 16px; }
.btn {
  display: inline-flex; align-items: center; justify-content: center;
  padding: 8px 16px; border-radius: 8px; border: 1px solid #d0d5dd;
  background: #fff; color: #1b1b1b; font-weight: 600;
}
.btn:hover { background: #f2f4f7; }
.btn-primary { background: #1a7f37; border-color: #1a7f37; color: #fff; }
.btn-primary:hover { background: #156b2e; }
.btn-warn { background: #b45309; border-color: #b45309; color: #fff; }
.btn-danger { background: #c62828; border-color: #c62828; color: #fff; }
.btn-sm { padding: 5px 10px; font-size: 13px; border-radius: 6px; }
.btn[disabled] { opacity: .5; cursor: not-allowed; }
.status-badge {
  display: inline-block; padding: 2px 10px; border-radius: 999px;
  font-size: 12px; font-weight: 600; border: 1px solid currentColor;
  background: rgba(0,0,0,.03);
}
.current-price { color: #1b1b1b; font-weight: 700; font-size: 18px; }
.empty-state {
  padding: 36px 16px; text-align: center; color: #5b6472;
  background: #fff; border: 1px dashed #d0d5dd; border-radius: 12px;
}
.loading-state { padding: 24px; text-align: center; color: #5b6472; }
.error-state {
  padding: 16px; border-radius: 10px; background: #fdecea;
  color: #c62828; border: 1px solid #f5c2c0;
}
.toast {
  position: fixed; right: 20px; bottom: 20px; z-index: 999;
  padding: 10px 16px; border-radius: 10px; background: #1b1b1b; color: #fff;
  box-shadow: 0 6px 20px rgba(0,0,0,.18); pointer-events: none;
}
.outbid-toast {
  position: fixed; left: 50%; top: 16px; transform: translateX(-50%);
  z-index: 998; padding: 10px 18px; border-radius: 10px;
  background: #b45309; color: #fff; font-weight: 600;
  box-shadow: 0 6px 20px rgba(0,0,0,.18); pointer-events: none;
}
.extended-tag {
  display: inline-block; margin-left: 8px; padding: 2px 8px; border-radius: 6px;
  background: #fff4e5; color: #b45309; font-size: 12px; font-weight: 600;
  border: 1px solid #f0c48a;
}
.filter-bar {
  display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end;
  padding: 14px; background: #fff; border-radius: 12px; margin-bottom: 16px;
  border: 1px solid #e4e7ec;
}
.filter-field { display: flex; flex-direction: column; gap: 4px; }
.filter-field label { font-size: 12px; color: #5b6472; }
.filter-field input, .filter-field select {
  padding: 6px 10px; border: 1px solid #d0d5dd; border-radius: 8px; min-width: 120px;
}
.page-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }
.page-head-actions { display: flex; gap: 8px; flex-wrap: wrap; }
"""

MARKET_CSS = """
.market-shell { max-width: 1180px; margin: 0 auto; padding: 0 20px 48px; }
.market-topbar {
  display: flex; align-items: center; justify-content: space-between;
  padding: 16px 0; margin-bottom: 8px;
}
.market-brand { font-size: 20px; font-weight: 800; color: #1a7f37; }
.market-nav { display: flex; gap: 6px; flex-wrap: wrap; }
.market-nav a {
  padding: 6px 14px; border-radius: 999px; font-weight: 600; color: #344054;
}
.market-nav a:hover { background: #e8f5ec; color: #1a7f37; }
.market-nav a.active { background: #1a7f37; color: #fff; }
.market-hero {
  background: linear-gradient(135deg, #e8f5ec, #f7fbf8);
  border-radius: 16px; padding: 22px 24px; margin-bottom: 18px;
  border: 1px solid #cfe8d6;
}
.item-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
  gap: 16px;
}
.item-card {
  background: #fff; border-radius: 14px; overflow: hidden;
  border: 1px solid #e4e7ec; display: flex; flex-direction: column;
  transition: box-shadow .15s ease, transform .15s ease;
}
.item-card:hover { box-shadow: 0 8px 24px rgba(16,24,40,.10); transform: translateY(-2px); }
.item-thumb {
  height: 120px; display: flex; align-items: center; justify-content: center;
  font-size: 15px; font-weight: 700; color: #1a7f37; background: #eef7f1;
  letter-spacing: 1px;
}
.item-card-body { padding: 12px 14px 14px; display: flex; flex-direction: column; gap: 6px; flex: 1; }
.item-card-title { font-weight: 700; font-size: 15px; color: #1b1b1b; }
.item-card-meta { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.item-card-foot { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 12px; color: #5b6472; }
.countdown { font-variant-numeric: tabular-nums; font-weight: 600; color: #344054; }
.detail-layout { display: grid; grid-template-columns: 1.4fr 1fr; gap: 20px; }
.panel { background: #fff; border: 1px solid #e4e7ec; border-radius: 14px; padding: 18px; }
.bid-list { list-style: none; margin: 0; padding: 0; }
.bid-list li { padding: 8px 0; border-bottom: 1px solid #f0f2f5; display: flex; justify-content: space-between; }
.bid-list li:last-child { border-bottom: none; }
.order-card { background: #fff; border: 1px solid #e4e7ec; border-radius: 14px; padding: 16px; margin-bottom: 14px; }
.order-steps { display: flex; align-items: center; gap: 8px; margin: 12px 0; }
.order-step { display: flex; align-items: center; gap: 6px; font-size: 13px; color: #98a2b3; }
.order-step .dot { width: 10px; height: 10px; border-radius: 50%; background: #d0d5dd; }
.order-step.done { color: #1a7f37; }
.order-step.done .dot { background: #1a7f37; }
.order-step.current { font-weight: 700; }
.order-step-line { flex: 1; height: 2px; background: #e4e7ec; min-width: 18px; }
.dispute-timeline { list-style: none; margin: 10px 0 0; padding: 0 0 0 14px; border-left: 2px solid #f0c48a; }
.dispute-timeline li { position: relative; padding: 4px 0 10px 12px; font-size: 13px; color: #344054; }
.dispute-timeline li::before {
  content: ""; position: absolute; left: -20px; top: 10px;
  width: 8px; height: 8px; border-radius: 50%; background: #b45309;
}
.step-tabs { display: flex; gap: 8px; margin-bottom: 14px; flex-wrap: wrap; }
.step-tabs a { padding: 6px 14px; border-radius: 8px; background: #fff; border: 1px solid #e4e7ec; font-weight: 600; }
.step-tabs a.active { background: #1a7f37; color: #fff; border-color: #1a7f37; }
"""

WORKBENCH_CSS = """
.admin-shell { display: flex; min-height: 100vh; }
.admin-sidebar {
  width: 220px; flex: 0 0 220px; background: #101828; color: #d0d5dd;
  padding: 20px 14px; display: flex; flex-direction: column; gap: 4px;
}
.admin-sidebar .brand { color: #fff; font-weight: 800; font-size: 17px; padding: 0 10px 16px; }
.admin-sidebar a {
  display: block; padding: 9px 12px; border-radius: 8px; color: #d0d5dd; font-weight: 600;
}
.admin-sidebar a:hover { background: #1d2939; color: #fff; }
.admin-sidebar a.active { background: #1a7f37; color: #fff; }
.admin-main { flex: 1; padding: 24px 28px 48px; min-width: 0; }
.admin-topbar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 18px; }
.admin-table {
  width: 100%; border-collapse: collapse; background: #fff;
  border: 1px solid #e4e7ec; border-radius: 10px; overflow: hidden;
}
.admin-table th, .admin-table td {
  padding: 10px 12px; text-align: left; border-bottom: 1px solid #f0f2f5; font-size: 13px;
}
.admin-table th { background: #f9fafb; color: #475467; font-weight: 700; }
.admin-table tr:last-child td { border-bottom: none; }
.kpi-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 14px; margin-bottom: 20px; }
.kpi-card { background: #fff; border: 1px solid #e4e7ec; border-radius: 12px; padding: 16px; }
.kpi-card .kpi-label { color: #5b6472; font-size: 12px; }
.kpi-card .kpi-value { font-size: 24px; font-weight: 800; color: #1b1b1b; margin-top: 4px; }
.workbench-panel { background: #fff; border: 1px solid #e4e7ec; border-radius: 12px; padding: 16px; margin-bottom: 16px; }
"""

AUTH_CSS = """
.auth-shell { min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 24px; }
.auth-card { width: 100%; max-width: 380px; background: #fff; border-radius: 16px; padding: 28px; border: 1px solid #e4e7ec; box-shadow: 0 10px 30px rgba(16,24,40,.08); }
.auth-field { display: flex; flex-direction: column; gap: 6px; margin-bottom: 14px; }
.auth-field input { padding: 9px 12px; border: 1px solid #d0d5dd; border-radius: 8px; }
"""


def _style_block(extra: str) -> str:
    return "<style>%s%s</style>" % (BASE_CSS, extra)


# ---------------------------------------------------------------------------
# 页面骨架
# ---------------------------------------------------------------------------

def _nav_html(role: Optional[str], active: str) -> str:
    links = []
    for href, label in (M.ADMIN_NAV if role == "ADMIN" else M.STUDENT_NAV if role == "STUDENT" else ()):
        cls = "active" if href == active else ""
        links.append('<a href="%s" class="%s">%s</a>' % (_esc(href), cls, _esc(label)))
    return "".join(links)


def _student_shell(role: Optional[str], active: str, title: str, body: str, script: str = "") -> str:
    nav = _nav_html(role, active)
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>%s - 校园二手集市</title>%s</head><body>"
        "<div class=\"market-shell\">"
        "<header class=\"market-topbar\">"
        "<div class=\"market-brand\">校园二手集市</div>"
        "<nav class=\"market-nav\">%s</nav>"
        "</header>"
        "%s"
        "</div>%s</body></html>"
    ) % (_esc(title), _style_block(MARKET_CSS), nav, body, script)


def _admin_shell(role: Optional[str], active: str, title: str, body: str, script: str = "") -> str:
    nav = _nav_html(role, active)
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>%s - 管理员工作台</title>%s</head><body>"
        "<div class=\"admin-shell\">"
        "<aside class=\"admin-sidebar\">"
        "<div class=\"brand\">管理员工作台</div>%s"
        "</aside>"
        "<main class=\"admin-main\">%s</main>"
        "</div>%s</body></html>"
    ) % (_esc(title), _style_block(WORKBENCH_CSS), nav, body, script)


def _auth_shell(title: str, body: str, script: str = "") -> str:
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>%s - 校园二手集市</title>%s</head><body>"
        "<div class=\"auth-shell\"><div class=\"auth-card\">%s</div></div>%s</body></html>"
    ) % (_esc(title), _style_block(AUTH_CSS), body, script)


def _page_head(route: str, actions_html: str = "") -> str:
    meta = M.page_meta(route)
    return (
        "<div class=\"page-head\"><div>"
        "<h1>%s</h1>"
        "<p class=\"page-desc\">%s</p>"
        "</div><div class=\"page-head-actions\">%s</div></div>"
    ) % (_esc(meta.get("title", "")), _esc(meta.get("description", "")), actions_html)


def _empty_state(text: str) -> str:
    return '<div class="empty-state">%s</div>' % _esc(text)


def _error_state(text: str) -> str:
    return '<div class="error-state">%s</div>' % _esc(text)


def _loading_state(text: str = "加载中…") -> str:
    return '<div class="loading-state">%s</div>' % _esc(text)


def _status_badge(status: str, label: Optional[str] = None, color: Optional[str] = None) -> str:
    c, l = M.status_semantic(status)
    if label:
        l = label
    if color:
        c = color
    return '<span class="status-badge" style="color:%s">%s</span>' % (_esc(c), _esc(l))


# ---------------------------------------------------------------------------
# 学生端页面
# ---------------------------------------------------------------------------

def _visible_items_for_student(items: List[Dict[str, Any]], user: Dict[str, Any]) -> List[Dict[str, Any]]:
    uid = _uid(user)
    result = []
    for item in items:
        status = _status_of(item)
        if status in ("PENDING", "REJECTED"):
            if _item_owner(item) == uid:
                result.append(item)
            continue
        result.append(item)
    return result


def _item_card_html(item: Dict[str, Any], now: int) -> str:
    view = M.item_card_view(item, now)
    cat_label = view.get("categoryLabel", "其他")
    return (
        '<article class="item-card" data-item-id="%s">'
        '<a class="item-card-link" href="/student/items/%s">'
        '<div class="item-thumb">%s</div>'
        '<div class="item-card-body">'
        '<div class="item-card-title">%s</div>'
        '<div class="item-card-meta">'
        '<span class="current-price">%s</span>'
        '%s'
        '</div>'
        '<div class="item-card-foot">'
        '<span>出价 %d 次</span>'
        '<span class="countdown" data-end-time="%d">%s</span>'
        '</div>'
        '</div></a></article>'
    ) % (
        _esc(view.get("id")),
        _esc(view.get("id")),
        _esc(cat_label),
        _esc(view.get("title")),
        _esc(view.get("currentPriceText")),
        _status_badge(view.get("status", ""), view.get("statusLabel"), view.get("statusColor")),
        _as_int(view.get("bidCount"), 0),
        _as_int(view.get("endTime"), 0),
        _esc(view.get("countdownText")),
    )


def _filter_bar(
    fields: List[Tuple[str, str, str]],
    options: Optional[Dict[str, List[Tuple[str, str]]]] = None,
    values: Optional[Dict[str, str]] = None,
) -> str:
    """fields: (label, name, kind) kind in text/select；options 提供下拉选项。"""
    opts = options or {}
    current = values or {}
    parts = []
    for label, name, kind in fields:
        selected = str(current.get(name) or "")
        if kind == "select":
            items_html = ['<option value="">全部</option>']
            for value, text in opts.get(name, []):
                sel = " selected" if str(value) == selected else ""
                items_html.append(
                    '<option value="%s"%s>%s</option>' % (_esc(value), sel, _esc(text))
                )
            parts.append(
                '<div class="filter-field"><label for="f-%s">%s</label>'
                '<select id="f-%s" name="%s">%s</select></div>'
                % (_esc(name), _esc(label), _esc(name), _esc(name), "".join(items_html))
            )
        else:
            parts.append(
                '<div class="filter-field"><label for="f-%s">%s</label>'
                '<input id="f-%s" name="%s" type="text" value="%s" placeholder="%s"></div>'
                % (
                    _esc(name),
                    _esc(label),
                    _esc(name),
                    _esc(name),
                    _esc(selected),
                    _esc(label),
                )
            )
    parts.append('<div class="filter-field"><label>&nbsp;</label><button class="btn btn-primary" type="submit">筛选</button></div>')
    return '<form class="filter-bar" id="filter-form">%s</form>' % "".join(parts)


def _status_options() -> List[Tuple[str, str]]:
    return [
        ("BIDDING", "竞价中"),
        ("PENDING", "待审核"),
        ("REJECTED", "已拒绝"),
        ("SOLD", "已成交"),
        ("CLOSED", "已关闭"),
    ]


def _category_options() -> List[Tuple[str, str]]:
    return [(key, M.CATEGORY_LABELS.get(key, key)) for key in M.CATEGORIES]


def _sort_options() -> List[Tuple[str, str]]:
    return [
        ("endingSoon", "即将结束优先"),
        ("priceAsc", "价格从低到高"),
        ("priceDesc", "价格从高到低"),
        ("newest", "最新发布"),
    ]


def _order_status_options() -> List[Tuple[str, str]]:
    return [
        ("PENDING_PAYMENT", "待付款"),
        ("PAID", "已支付"),
        ("COMPLETED", "已完成"),
        ("REFUNDED", "已退款"),
    ]


def _dispute_status_options() -> List[Tuple[str, str]]:
    return [(key, label) for key, label in M.DISPUTE_STATUS_LABELS.items()]


def _audit_action_options() -> List[Tuple[str, str]]:
    return [
        ("ITEM_CREATED", "发布商品"),
        ("ITEM_APPROVED", "审核通过"),
        ("ITEM_REJECTED", "审核拒绝"),
        ("BID_PLACED", "出价"),
        ("AUCTION_SCANNED", "到期扫描"),
        ("ORDER_PAID", "订单支付"),
        ("DISPUTE_RESOLVED", "争议裁决"),
        ("REVIEW_CREATED", "评价"),
    ]


def _range_options() -> List[Tuple[str, str]]:
    return [("today", "今日"), ("7d", "近 7 天"), ("30d", "近 30 天"), ("all", "全部")]


def _filter_items(items: List[Dict[str, Any]], params: Dict[str, str]) -> List[Dict[str, Any]]:
    keyword = (params.get("keyword") or "").strip().lower()
    category = (params.get("category") or "").strip()
    status = (params.get("status") or "").strip()
    min_price = _as_int(params.get("minPrice"), -1)
    max_price = _as_int(params.get("maxPrice"), -1)
    result = []
    for item in items:
        if keyword and keyword not in _item_title(item).lower():
            continue
        if category and _item_category(item) != category:
            continue
        if status and _status_of(item) != status:
            continue
        price = _item_current_price(item)
        if min_price >= 0 and price < min_price:
            continue
        if max_price >= 0 and price > max_price:
            continue
        result.append(item)
    sort = (params.get("sort") or "").strip()
    if sort == "priceAsc":
        result.sort(key=lambda x: _item_current_price(x))
    elif sort == "priceDesc":
        result.sort(key=lambda x: -_item_current_price(x))
    elif sort == "endingSoon":
        result.sort(key=lambda x: _item_end_time(x))
    elif sort == "newest":
        result.sort(key=lambda x: -_as_int(_first(x, ("createdAt",), 0), 0))
    return result


def _query_params(path: str) -> Dict[str, str]:
    if "?" not in path:
        return {}
    raw = path.split("?", 1)[1]
    params: Dict[str, str] = {}
    for pair in raw.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        params[key] = value
    return params


def render_student_market(store: _Store, user: Dict[str, Any], params: Optional[Dict[str, str]] = None) -> str:
    now = _now()
    params = params or {}
    items = _filter_items(_visible_items_for_student(store.items(), user), params)
    cards = "".join(_item_card_html(item, now) for item in items)
    grid = (
        '<div class="item-grid">%s</div>' % cards
        if cards
        else '<div class="item-grid">%s</div>' % _empty_state(M.page_meta(M.ROUTE_STUDENT_MARKET)["emptyState"])
    )
    body = (
        '<section class="market-hero">%s</section>'
        '%s'
        '<div id="market-list">%s</div>'
    ) % (
        _page_head(M.ROUTE_STUDENT_MARKET, '<a class="btn btn-primary" href="/student/my-items">发布商品</a>'),
        _filter_bar(
            [
                ("关键词", "keyword", "text"),
                ("分类", "category", "select"),
                ("最低价(分)", "minPrice", "text"),
                ("最高价(分)", "maxPrice", "text"),
                ("状态", "status", "select"),
                ("排序", "sort", "select"),
            ],
            {
                "category": _category_options(),
                "status": _status_options(),
                "sort": _sort_options(),
            },
            params,
        ),
        grid,
    )
    script = (
        "<script>window.__APP_NOW__=%d;"
        "(function(){var f=document.getElementById('filter-form');if(!f)return;"
        "f.addEventListener('submit',function(e){e.preventDefault();"
        "var q=[];Array.prototype.forEach.call(f.elements,function(el){"
        "if(!el.name)return;var v=(el.value||'').trim();if(v)q.push(encodeURIComponent(el.name)+'='+encodeURIComponent(v));});"
        "location.search=q.length?('?'+q.join('&')):'';});"
        "var now=window.__APP_NOW__;"
        "function fmt(s){if(s<0)s=0;var h=Math.floor(s/3600),m=Math.floor((s%%3600)/60),x=s%%60;"
        "function p(n){return n<10?'0'+n:''+n;}"
        "return h>0?p(h)+':'+p(m)+':'+p(x):p(m)+':'+p(x);}"
        "setInterval(function(){now+=1;var els=document.querySelectorAll('.countdown');"
        "for(var i=0;i<els.length;i++){var el=els[i];var end=parseInt(el.getAttribute('data-end-time')||'0',10);"
        "if(end>0)el.textContent=fmt(end-now);}},1000);})();</script>"
    ) % now
    return _student_shell(_role(user), M.ROUTE_STUDENT_MARKET, "学生集市", body, script)


def render_student_item_detail(store: _Store, user: Dict[str, Any], item_id: str) -> str:
    now = _now()
    items = store.items()
    item = next((x for x in items if _item_id(x) == str(item_id)), None)
    if item is None:
        return _student_shell(
            _role(user), M.ROUTE_STUDENT_MARKET, "商品详情",
            _page_head(M.ROUTE_STUDENT_ITEM_DETAIL) + _error_state("商品不存在或无权查看。"),
        )
    status = _status_of(item)
    if status in ("PENDING", "REJECTED") and _item_owner(item) != _uid(user):
        return _student_shell(
            _role(user), M.ROUTE_STUDENT_MARKET, "商品详情",
            _page_head(M.ROUTE_STUDENT_ITEM_DETAIL) + _error_state("商品不存在或无权查看。"),
        )
    view = M.item_card_view(item, now)
    bids = [b for b in store.bids() if str(_first(b, ("itemId",), "")) == str(item_id)]
    bid_rows = "".join(
        '<li><span>%s</span><span class="current-price">%s</span></li>'
        % (_esc(_first(b, ("bidderName", "bidderId", "userId"), "匿名")), _esc(M.format_price(_as_int(_first(b, ("amountCents", "amount"), 0), 0))))
        for b in bids
    )
    bid_list = '<ul class="bid-list">%s</ul>' % bid_rows if bid_rows else _empty_state(M.page_meta(M.ROUTE_STUDENT_ITEM_DETAIL)["emptyState"])
    min_increment = _item_min_increment(item)
    body = (
        '%s'
        '<div class="detail-layout">'
        '<div class="panel">'
        '<h2>%s</h2>'
        '<p class="page-desc">%s</p>'
        '<div class="item-card-meta"><span class="current-price" id="detail-current-price">%s</span>%s</div>'
        '<p>出价次数：<span id="detail-bid-count">%d</span></p>'
        '<p>结束倒计时：<span class="countdown" id="detail-countdown" data-end-time="%d">%s</span>'
        '<span id="extended-tag"></span></p>'
        '<div class="bid-form">'
        '<label for="bid-amount">出价金额（分，最低加价 %d 分）</label>'
        '<input id="bid-amount" name="amountCents" type="text" inputmode="numeric" placeholder="请输入整数分">'
        '<button class="btn btn-primary" id="bid-btn" type="button">我要出价</button>'
        '</div>'
        '<div id="bid-feedback"></div>'
        '</div>'
        '<div class="panel"><h2>出价记录</h2>%s</div>'
        '</div>'
    ) % (
        _page_head(M.ROUTE_STUDENT_ITEM_DETAIL, '<a class="btn" href="/student/market">返回集市</a>'),
        _esc(view.get("title")),
        _esc(_item_description(item)),
        _esc(view.get("currentPriceText")),
        _status_badge(view.get("status", ""), view.get("statusLabel"), view.get("statusColor")),
        _as_int(view.get("bidCount"), 0),
        _as_int(view.get("endTime"), 0),
        _esc(view.get("countdownText")),
        min_increment,
        bid_list,
    )
    script = (
        "<script>window.__APP_NOW__=%d;window.__ITEM_ID__=%s;window.__MY_BID__=0;"
        "(function(){"
        "var el=document.getElementById('detail-countdown');"
        "var priceEl=document.getElementById('detail-current-price');"
        "var countEl=document.getElementById('detail-bid-count');"
        "var tagEl=document.getElementById('extended-tag');"
        "var fb=document.getElementById('bid-feedback');"
        "var btn=document.getElementById('bid-btn');"
        "var amountEl=document.getElementById('bid-amount');"
        "var itemId=window.__ITEM_ID__;"
        "var end=el?parseInt(el.getAttribute('data-end-time')||'0',10):0;"
        "var now=window.__APP_NOW__;"
        "function fmt(s){if(s<0)s=0;var h=Math.floor(s/3600),m=Math.floor((s%%3600)/60),x=s%%60;"
        "function p(n){return n<10?'0'+n:''+n;}"
        "return h>0?p(h)+':'+p(m)+':'+p(x):p(m)+':'+p(x);}"
        "function money(c){var y=Math.floor(c/100),f=c%%100;return '¥'+y+'.'+(f<10?'0'+f:''+f);}"
        "function toast(text,cls){var t=document.createElement('div');t.className=cls||'toast';"
        "t.textContent=text;document.body.appendChild(t);"
        "setTimeout(function(){if(t.parentNode)t.parentNode.removeChild(t);},4000);}"
        "function markExtended(){if(!tagEl)return;tagEl.className='extended-tag';tagEl.textContent='刚刚延时';}"
        "function showOutbid(){if(document.querySelector('.outbid-toast'))return;"
        "toast('你的出价已被超越，请重新出价','outbid-toast');}"
        "if(el){setInterval(function(){now+=1;el.textContent=fmt(end-now);},1000);}"
        "function applyItem(d){if(!d)return;"
        "if(typeof d.currentPriceCents==='number'){if(priceEl)priceEl.textContent=money(d.currentPriceCents);"
        "if(window.__MY_BID__>0&&d.currentPriceCents>window.__MY_BID__)showOutbid();}"
        "if(typeof d.bidCount==='number'&&countEl)countEl.textContent=''+d.bidCount;"
        "if(typeof d.endTime==='number'&&d.endTime>0){end=d.endTime;if(el)el.setAttribute('data-end-time',''+end);}"
        "if(typeof d.now==='number')now=d.now;}"
        "function poll(){fetch('/api/items/'+encodeURIComponent(itemId),{credentials:'same-origin'})"
        ".then(function(r){return r.ok?r.json():null;}).then(applyItem).catch(function(){});}"
        "setInterval(poll,3000);"
        "if(btn){btn.addEventListener('click',function(){"
        "var raw=(amountEl&&amountEl.value||'').trim();"
        "var amount=parseInt(raw,10);"
        "if(!raw||isNaN(amount)||amount<=0){if(fb)fb.innerHTML='<div class=\"error-state\">请输入正整数金额（分）</div>';return;}"
        "fetch('/api/items/'+encodeURIComponent(itemId)+'/bids',{method:'POST',credentials:'same-origin',"
        "headers:{'Content-Type':'application/json'},body:JSON.stringify({amountCents:amount})})"
        ".then(function(r){return r.json().then(function(d){return {ok:r.ok,status:r.status,d:d};});})"
        ".then(function(res){var d=res.d||{};"
        "if(res.ok){window.__MY_BID__=amount;"
        "if(fb)fb.innerHTML='<div class=\"toast-inline\">出价成功</div>';"
        "if(d.extended)markExtended();"
        "if(typeof d.currentPriceCents==='number'&&priceEl)priceEl.textContent=money(d.currentPriceCents);"
        "if(typeof d.bidCount==='number'&&countEl)countEl.textContent=''+d.bidCount;"
        "if(typeof d.endTime==='number'&&d.endTime>0){end=d.endTime;if(el)el.setAttribute('data-end-time',''+end);}"
        "}else{if(fb)fb.innerHTML='<div class=\"error-state\">'+(d.error||'出价失败')+'</div>';}"
        "}).catch(function(){if(fb)fb.innerHTML='<div class=\"error-state\">网络异常，请重试</div>';});"
        "});}"
        "})();</script>"
    ) % (now, _json_for_script(str(item_id)))
    return _student_shell(_role(user), M.ROUTE_STUDENT_MARKET, "商品详情", body, script)


def render_student_my_items(store: _Store, user: Dict[str, Any], params: Optional[Dict[str, str]] = None) -> str:
    now = _now()
    uid = _uid(user)
    params = params or {}
    items = [x for x in store.items() if _item_owner(x) == uid]
    items = _filter_items(items, params)
    cards = "".join(_item_card_html(item, now) for item in items)
    grid = (
        '<div class="item-grid">%s</div>' % cards
        if cards
        else '<div class="item-grid">%s</div>' % _empty_state(M.page_meta(M.ROUTE_STUDENT_MY_ITEMS)["emptyState"])
    )
    body = (
        '%s%s<div id="my-items-list">%s</div>'
    ) % (
        _page_head(M.ROUTE_STUDENT_MY_ITEMS, '<a class="btn btn-primary" href="/student/my-items">发布商品</a>'),
        _filter_bar([("状态", "status", "select")], {"status": _status_options()}, params),
        grid,
    )
    script = (
        "<script>(function(){var f=document.getElementById('filter-form');if(!f)return;"
        "f.addEventListener('submit',function(e){e.preventDefault();"
        "var q=[];Array.prototype.forEach.call(f.elements,function(el){"
        "if(!el.name)return;var v=(el.value||'').trim();"
        "if(v)q.push(encodeURIComponent(el.name)+'='+encodeURIComponent(v));});"
        "location.search=q.length?('?'+q.join('&')):'';});})();</script>"
    )
    return _student_shell(_role(user), M.ROUTE_STUDENT_MY_ITEMS, "我的商品", body, script)


def _order_card_html(order: Dict[str, Any], items_by_id: Dict[str, Dict[str, Any]], disputes: Optional[List[Dict[str, Any]]] = None) -> str:
    view = M.order_card_view(order)
    steps = []
    for idx, step in enumerate(view.get("steps", [])):
        cls = "order-step"
        if step.get("done"):
            cls += " done"
        if step.get("current"):
            cls += " current"
        steps.append('<span class="%s"><span class="dot"></span>%s</span>' % (cls, _esc(step.get("label"))))
        if idx < len(view.get("steps", [])) - 1:
            steps.append('<span class="order-step-line"></span>')
    actions = []
    if view.get("canPay"):
        actions.append('<button class="btn btn-primary btn-sm" type="button" data-action="pay">模拟支付</button>')
    if view.get("canReview"):
        actions.append('<button class="btn btn-sm" type="button" data-action="review">评价</button>')
    if view.get("canDispute"):
        actions.append('<button class="btn btn-sm" type="button" data-action="dispute">发起争议</button>')
    countdown_html = ""
    if view.get("canPay"):
        created = _as_int(order.get("createdAt"), 0)
        deadline = (created + 30 * 60) if created else 0
        countdown_html = '<span class="countdown" data-end-time="%d">30:00</span>' % deadline
    timeline = ""
    for dispute in disputes or []:
        if _dispute_order_id(dispute) != _order_id(order):
            continue
        dview = M.dispute_timeline_view(dispute)
        entries = "".join(
            '<li><strong>%s</strong>：%s</li>' % (_esc(e.get("label")), _esc(e.get("text")))
            for e in dview.get("entries", [])
        )
        timeline += '<ul class="dispute-timeline">%s</ul>' % entries
    return (
        '<div class="order-card" data-order-id="%s">'
        '<div class="item-card-meta"><strong>%s</strong>%s</div>'
        '<div class="order-steps">%s</div>'
        '<div class="item-card-meta"><span class="current-price">%s</span><span>%s</span>%s</div>'
        '%s'
        '</div>'
    ) % (
        _esc(view.get("id")),
        _esc(_order_item_title(order, items_by_id)),
        _status_badge(view.get("status", ""), view.get("statusLabel"), view.get("statusColor")),
        "".join(steps),
        _esc(view.get("amountText")),
        "".join(actions),
        countdown_html,
        timeline,
    )


def render_student_orders(store: _Store, user: Dict[str, Any], params: Optional[Dict[str, str]] = None) -> str:
    uid = _uid(user)
    params = params or {}
    items_by_id = {_item_id(x): x for x in store.items()}
    orders = [o for o in store.orders() if _order_buyer(o) == uid]
    status_filter = (params.get("status") or "").strip()
    if status_filter:
        orders = [o for o in orders if _order_status(o) == status_filter]
    disputes = store.disputes()
    cards = "".join(_order_card_html(o, items_by_id, disputes) for o in orders)
    list_html = cards if cards else _empty_state(M.page_meta(M.ROUTE_STUDENT_ORDERS)["emptyState"])
    body = (
        '%s%s<div id="orders-list">%s</div>'
        '<div id="orders-feedback"></div>'
    ) % (
        _page_head(M.ROUTE_STUDENT_ORDERS, '<button class="btn btn-primary" type="button" data-action="pay">模拟支付</button>'),
        _filter_bar([("订单状态", "status", "select")], {"status": _order_status_options()}, params),
        list_html,
    )
    script = (
        "<script>(function(){"
        "var fb=document.getElementById('orders-feedback');"
        "function toast(text,cls){var t=document.createElement('div');t.className=cls||'toast';"
        "t.textContent=text;document.body.appendChild(t);"
        "setTimeout(function(){if(t.parentNode)t.parentNode.removeChild(t);},4000);}"
        "function post(url,body){return fetch(url,{method:'POST',credentials:'same-origin',"
        "headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})"
        ".then(function(r){return r.json().then(function(d){return {ok:r.ok,status:r.status,d:d};});});}"
        "document.addEventListener('click',function(e){"
        "var btn=e.target.closest?e.target.closest('[data-action]'):null;if(!btn)return;"
        "var card=btn.closest('.order-card');if(!card)return;"
        "var oid=card.getAttribute('data-order-id');var act=btn.getAttribute('data-action');"
        "if(act==='pay'){post('/api/orders/'+encodeURIComponent(oid)+'/pay',{})"
        ".then(function(res){if(res.ok){location.reload();}"
        "else{toast((res.d&&res.d.error)||'支付失败');}});}"
        "else if(act==='review'){post('/api/orders/'+encodeURIComponent(oid)+'/reviews',{rating:5,content:'交易顺利'})"
        ".then(function(res){if(res.ok){location.reload();}"
        "else{toast((res.d&&res.d.error)||'评价失败');}});}"
        "else if(act==='dispute'){post('/api/orders/'+encodeURIComponent(oid)+'/disputes',{reason:'与描述不符'})"
        ".then(function(res){if(res.ok){location.reload();}"
        "else{toast((res.d&&res.d.error)||'发起争议失败');}});}"
        "});})();</script>"
    )
    return _student_shell(_role(user), M.ROUTE_STUDENT_ORDERS, "我的订单", body, script)


# ---------------------------------------------------------------------------
# 管理员端页面
# ---------------------------------------------------------------------------

def render_admin_review(store: _Store, user: Dict[str, Any], params: Optional[Dict[str, str]] = None) -> str:
    params = params or {}
    items = [x for x in store.items() if _status_of(x) in ("PENDING", "REJECTED")]
    status_filter = (params.get("status") or "").strip()
    if status_filter:
        items = [x for x in items if _status_of(x) == status_filter]
    keyword = (params.get("keyword") or "").strip().lower()
    if keyword:
        items = [x for x in items if keyword in _item_title(x).lower()]
    rows = "".join(
        '<tr data-item-id="%s"><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>'
        '<td><button class="btn btn-primary btn-sm" type="button" data-action="approve">通过</button> '
        '<button class="btn btn-danger btn-sm" type="button" data-action="reject">拒绝</button></td></tr>'
        % (
            _esc(_item_id(x)),
            _esc(_item_id(x)),
            _esc(_item_title(x)),
            _esc(M.CATEGORY_LABELS.get(_item_category(x), "其他")),
            _esc(M.format_price(_item_start_price(x))),
            _status_badge(_status_of(x)),
        )
        for x in items
    )
    table = (
        '<table class="admin-table"><thead><tr><th>编号</th><th>标题</th><th>分类</th><th>起拍价</th><th>状态</th><th>操作</th></tr></thead>'
        '<tbody>%s</tbody></table>' % rows
    ) if rows else _empty_state(M.page_meta(M.ROUTE_ADMIN_REVIEW)["emptyState"])
    body = (
        '%s%s<div class="workbench-panel">%s</div>'
    ) % (
        _page_head(M.ROUTE_ADMIN_REVIEW, '<button class="btn btn-primary" type="button" data-action="approve">审核通过</button>'),
        _filter_bar(
            [("状态", "status", "select"), ("关键词", "keyword", "text")],
            {"status": [("PENDING", "待审核"), ("REJECTED", "已拒绝")]},
            params,
        ),
        table,
    )
    script = (
        "<script>(function(){"
        "function toast(text){var t=document.createElement('div');t.className='toast';"
        "t.textContent=text;document.body.appendChild(t);"
        "setTimeout(function(){if(t.parentNode)t.parentNode.removeChild(t);},4000);}"
        "function post(url,body){return fetch(url,{method:'POST',credentials:'same-origin',"
        "headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})})"
        ".then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});});}"
        "document.addEventListener('click',function(e){"
        "var btn=e.target.closest?e.target.closest('[data-action]'):null;if(!btn)return;"
        "var row=btn.closest('tr');if(!row)return;"
        "var id=row.getAttribute('data-item-id');var act=btn.getAttribute('data-action');"
        "if(act==='approve'){post('/api/admin/items/'+encodeURIComponent(id)+'/approve',{})"
        ".then(function(res){if(res.ok){location.reload();}else{toast((res.d&&res.d.error)||'操作失败');}});}"
        "else if(act==='reject'){post('/api/admin/items/'+encodeURIComponent(id)+'/reject',{reason:'图片与描述不符'})"
        ".then(function(res){if(res.ok){location.reload();}else{toast((res.d&&res.d.error)||'操作失败');}});}"
        "});})();</script>"
    )
    return _admin_shell(_role(user), M.ROUTE_ADMIN_REVIEW, "审核队列", body, script)


def render_admin_auctions(store: _Store, user: Dict[str, Any], params: Optional[Dict[str, str]] = None) -> str:
    params = params or {}
    items = [x for x in store.items() if _status_of(x) == "BIDDING"]
    status_filter = (params.get("status") or "").strip()
    if status_filter:
        items = [x for x in items if _status_of(x) == status_filter]
    rows = "".join(
        '<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>'
        % (
            _esc(_item_id(x)),
            _esc(_item_title(x)),
            _esc(M.format_price(_item_current_price(x))),
            _esc(M.format_time(_item_end_time(x))),
            _status_badge(_status_of(x)),
        )
        for x in items
    )
    table = (
        '<table class="admin-table"><thead><tr><th>编号</th><th>标题</th><th>当前价</th><th>结束时间</th><th>状态</th></tr></thead>'
        '<tbody>%s</tbody></table>' % rows
    ) if rows else _empty_state(M.page_meta(M.ROUTE_ADMIN_AUCTIONS)["emptyState"])
    scan = store.scan_result()
    scan_text = "最近扫描时间：%s" % _esc(M.format_time(_as_int(_first(scan, ("scannedAt", "time"), 0), 0))) if scan else "尚未扫描"
    body = (
        '%s%s<div class="workbench-panel">%s</div>'
        '<div class="workbench-panel" id="scan-result">%s</div>'
    ) % (
        _page_head(M.ROUTE_ADMIN_AUCTIONS, '<button class="btn btn-primary" type="button" id="scan-btn">立即扫描到期拍卖</button>'),
        _filter_bar([("状态", "status", "select")], {"status": [("BIDDING", "竞价中")]}, params),
        table,
        scan_text,
    )
    script = (
        "<script>(function(){"
        "var btn=document.getElementById('scan-btn');if(!btn)return;"
        "btn.addEventListener('click',function(){"
        "fetch('/api/admin/auctions/scan',{method:'POST',credentials:'same-origin',"
        "headers:{'Content-Type':'application/json'},body:JSON.stringify({})})"
        ".then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})"
        ".then(function(res){if(res.ok){location.reload();}"
        "else{var box=document.getElementById('scan-result');"
        "if(box)box.innerHTML='<div class=\"error-state\">'+((res.d&&res.d.error)||'扫描失败')+'</div>';}})"
        ".catch(function(){});});})();</script>"
    )
    return _admin_shell(_role(user), M.ROUTE_ADMIN_AUCTIONS, "拍卖管理", body, script)


def render_admin_disputes(store: _Store, user: Dict[str, Any], params: Optional[Dict[str, str]] = None) -> str:
    params = params or {}
    disputes = store.disputes()
    status_filter = (params.get("status") or "").strip()
    if status_filter:
        disputes = [d for d in disputes if _dispute_status(d) == status_filter]
    orders_by_id = {_order_id(o): o for o in store.orders()}
    items_by_id = {_item_id(x): x for x in store.items()}
    rows = "".join(
        '<tr data-dispute-id="%s"><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>'
        % (
            _esc(_dispute_id(d)),
            _esc(_dispute_id(d)),
            _esc(_dispute_order_id(d)),
            _esc(_dispute_initiator(d)),
            _esc(M.format_price(_order_amount(orders_by_id.get(_dispute_order_id(d), {})))),
            _esc(M.format_time(_dispute_created_at(d))),
            _status_badge("DISPUTED" if _dispute_status(d) == "OPEN" else _dispute_status(d), M.dispute_status_label(_dispute_status(d))),
        )
        for d in disputes
    )
    table = (
        '<table class="admin-table"><thead><tr><th>争议编号</th><th>订单</th><th>发起人</th><th>金额</th><th>发起时间</th><th>状态</th></tr></thead>'
        '<tbody>%s</tbody></table>' % rows
    ) if rows else _empty_state(M.page_meta(M.ROUTE_ADMIN_DISPUTES)["emptyState"])
    detail = ""
    if disputes:
        first = disputes[0]
        order = orders_by_id.get(_dispute_order_id(first), {})
        detail = (
            '<div class="workbench-panel" id="dispute-detail">'
            '<h2>争议详情</h2>'
            '<p>订单：%s ｜ 商品：%s ｜ 金额：%s</p>'
            '<p>发起人诉求：%s</p>'
            '</div>'
        ) % (
            _esc(_dispute_order_id(first)),
            _esc(_order_item_title(order, items_by_id)),
            _esc(M.format_price(_order_amount(order))),
            _esc(_dispute_reason(first)),
        )
    body = (
        '%s%s<div class="workbench-panel">%s</div>%s'
        '<div class="workbench-panel" id="dispute-actions">'
        '<button class="btn btn-danger" type="button" data-action="refund">退款</button> '
        '<button class="btn btn-primary" type="button" data-action="release">放款</button> '
        '<button class="btn" type="button" data-action="reject">驳回</button></div>'
    ) % (
        _page_head(M.ROUTE_ADMIN_DISPUTES, '<button class="btn btn-danger" type="button" data-action="refund">退款</button>'),
        _filter_bar([("争议状态", "status", "select")], {"status": _dispute_status_options()}, params),
        table,
        detail,
    )
    script = (
        "<script>(function(){"
        "var current=null;"
        "function toast(text){var t=document.createElement('div');t.className='toast';"
        "t.textContent=text;document.body.appendChild(t);"
        "setTimeout(function(){if(t.parentNode)t.parentNode.removeChild(t);},4000);}"
        "document.addEventListener('click',function(e){"
        "var row=e.target.closest?e.target.closest('tr[data-dispute-id]'):null;"
        "if(row){current=row.getAttribute('data-dispute-id');return;}"
        "var btn=e.target.closest?e.target.closest('[data-action]'):null;if(!btn)return;"
        "if(!current){toast('请先选择一条争议');return;}"
        "var act=btn.getAttribute('data-action');"
        "if(!confirm('确认执行该裁决操作？')){return;}"
        "var decision=act==='refund'?'REFUND':(act==='release'?'RELEASE':'REJECT');"
        "fetch('/api/admin/disputes/'+encodeURIComponent(current)+'/resolve',{method:'POST',"
        "credentials:'same-origin',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({decision:decision})})"
        ".then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})"
        ".then(function(res){if(res.ok){location.reload();}else{toast((res.d&&res.d.error)||'裁决失败');}})"
        ".catch(function(){});});})();</script>"
    )
    return _admin_shell(_role(user), M.ROUTE_ADMIN_DISPUTES, "争议处理", body, script)


def render_admin_stats(store: _Store, user: Dict[str, Any], params: Optional[Dict[str, str]] = None) -> str:
    params = params or {}
    items = store.items()
    orders = store.orders()
    disputes = store.disputes()
    users = store.users()
    item_dist: Dict[str, int] = {}
    for x in items:
        s = _status_of(x)
        item_dist[s] = item_dist.get(s, 0) + 1
    order_dist: Dict[str, int] = {}
    for o in orders:
        s = _order_status(o)
        order_dist[s] = order_dist.get(s, 0) + 1
    open_disputes = sum(1 for d in disputes if _dispute_status(d) == "OPEN")
    active_auctions = sum(1 for x in items if _status_of(x) == "BIDDING")
    kpis = [
        ("用户数", len(users)),
        ("商品总数", len(items)),
        ("进行中拍卖", active_auctions),
        ("订单总数", len(orders)),
        ("进行中争议", open_disputes),
    ]
    kpi_html = "".join(
        '<div class="kpi-card"><div class="kpi-label">%s</div><div class="kpi-value">%d</div></div>'
        % (_esc(label), value)
        for label, value in kpis
    )
    dist_rows = "".join(
        '<tr><td>%s</td><td>%d</td></tr>' % (_esc(M.status_semantic(key)[1]), count)
        for key, count in sorted(item_dist.items())
    )
    dist_table = (
        '<table class="admin-table"><thead><tr><th>商品状态</th><th>数量</th></tr></thead>'
        '<tbody>%s</tbody></table>' % dist_rows
    ) if dist_rows else _empty_state(M.page_meta(M.ROUTE_ADMIN_STATS)["emptyState"])
    body = (
        '%s%s<div class="kpi-grid">%s</div>'
        '<div class="workbench-panel">%s</div>'
    ) % (
        _page_head(M.ROUTE_ADMIN_STATS, '<button class="btn btn-primary" type="button" id="refresh-stats">刷新统计</button>'),
        _filter_bar([("时间范围", "range", "select")], {"range": _range_options()}, params),
        kpi_html,
        dist_table,
    )
    script = (
        "<script>(function(){var btn=document.getElementById('refresh-stats');if(!btn)return;"
        "btn.addEventListener('click',function(){location.reload();});})();</script>"
    )
    return _admin_shell(_role(user), M.ROUTE_ADMIN_STATS, "统计与审计", body, script)


def render_admin_audits(store: _Store, user: Dict[str, Any], params: Optional[Dict[str, str]] = None) -> str:
    params = params or {}
    audits = sorted(store.audits(), key=lambda a: _as_int(_first(a, ("createdAt", "time"), 0), 0), reverse=True)
    action_filter = (params.get("action") or "").strip()
    if action_filter:
        audits = [a for a in audits if str(_first(a, ("action", "type"), "")) == action_filter]
    actor_filter = (params.get("actor") or "").strip()
    if actor_filter:
        audits = [
            a for a in audits
            if actor_filter in str(_first(a, ("actorId", "userId", "actor"), ""))
        ]
    rows = "".join(
        '<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>'
        % (
            _esc(M.format_time(_as_int(_first(a, ("createdAt", "time"), 0), 0))),
            _esc(_first(a, ("actorId", "userId", "actor"), "")),
            _esc(_first(a, ("action", "type"), "")),
            _esc(_first(a, ("detail", "target", "message"), "")),
        )
        for a in audits
    )
    table = (
        '<table class="admin-table"><thead><tr><th>时间</th><th>操作人</th><th>操作类型</th><th>详情</th></tr></thead>'
        '<tbody>%s</tbody></table>' % rows
    ) if rows else _empty_state(M.page_meta(M.ROUTE_ADMIN_AUDITS)["emptyState"])
    body = (
        '%s%s<div class="workbench-panel">%s</div>'
    ) % (
        _page_head(M.ROUTE_ADMIN_AUDITS, '<button class="btn btn-primary" type="submit" form="filter-form">查询</button>'),
        _filter_bar(
            [("操作类型", "action", "select"), ("操作人", "actor", "text"), ("时间范围", "range", "select")],
            {"action": _audit_action_options(), "range": _range_options()},
            params,
        ),
        table,
    )
    script = (
        "<script>(function(){var f=document.getElementById('filter-form');if(!f)return;"
        "f.addEventListener('submit',function(e){e.preventDefault();"
        "var q=[];Array.prototype.forEach.call(f.elements,function(el){"
        "if(!el.name)return;var v=(el.value||'').trim();"
        "if(v)q.push(encodeURIComponent(el.name)+'='+encodeURIComponent(v));});"
        "location.search=q.length?('?'+q.join('&')):'';});})();</script>"
    )
    return _admin_shell(_role(user), M.ROUTE_ADMIN_AUDITS, "操作审计", body, script)


# ---------------------------------------------------------------------------
# 登录页
# ---------------------------------------------------------------------------

def render_login(store: _Store, user: Optional[Dict[str, Any]] = None) -> str:
    body = (
        '<h1>登录</h1>'
        '<p class="page-desc">使用校园账号登录，学生进入集市，管理员进入工作台。</p>'
        '<form id="login-form">'
        '<div class="auth-field"><label for="username">账号</label>'
        '<input id="username" name="username" type="text" autocomplete="username"></div>'
        '<div class="auth-field"><label for="password">密码</label>'
        '<input id="password" name="password" type="password" autocomplete="current-password"></div>'
        '<button class="btn btn-primary" type="submit" style="width:100%%">登录</button>'
        '</form>'
        '<div id="login-error"></div>'
    )
    script = (
        "<script>(function(){var f=document.getElementById('login-form');if(!f)return;"
        "f.addEventListener('submit',function(e){e.preventDefault();"
        "var u=document.getElementById('username').value,p=document.getElementById('password').value;"
        "fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({username:u,password:p})}).then(function(r){return r.json().then(function(d){return {ok:r.ok,d:d};});})"
        ".then(function(res){if(res.ok){location.href=(res.d&&res.d.role==='ADMIN')?'/admin/review':'/student/market';}"
        "else{document.getElementById('login-error').innerHTML='<div class=\"error-state\">登录失败</div>';}});"
        "});})();</script>"
    )
    return _auth_shell("登录", body, script)


# ---------------------------------------------------------------------------
# 页面路由分发
# ---------------------------------------------------------------------------

def render_not_found_page(user: Optional[Dict[str, Any]] = None) -> str:
    """未知路由的 404 页面（HTML，非裸 JSON）。"""
    body = (
        '<h1>页面不存在</h1>'
        '<p class="page-desc">你访问的页面不存在或已被移除，请从导航重新进入。</p>'
        '<a class="btn btn-primary" href="%s">返回首页</a>'
    ) % _esc(M.default_route_for_role(_role(user)))
    return _auth_shell("页面不存在", body)


def render_forbidden_page(user: Optional[Dict[str, Any]] = None) -> str:
    """角色越权时的 403 页面（HTML，非裸 JSON）。"""
    body = (
        '<h1>无权访问</h1>'
        '<p class="page-desc">当前角色无法访问该页面，请使用对应角色的账号登录。</p>'
        '<a class="btn btn-primary" href="%s">返回我的工作台</a>'
    ) % _esc(M.default_route_for_role(_role(user)))
    return _auth_shell("无权访问", body)


def render_page(
    route: str,
    store: _Store,
    user: Optional[Dict[str, Any]],
    item_id: str = "",
    params: Optional[Dict[str, str]] = None,
) -> str:
    """按固定页面路由分发渲染；覆盖 models.ALL_PAGE_ROUTES 全部 10 条路由。"""
    query = params or {}
    if route == M.ROUTE_LOGIN:
        return render_login(store, user)
    if route == M.ROUTE_STUDENT_MARKET:
        return render_student_market(store, user or {}, query)
    if route == M.ROUTE_STUDENT_ITEM_DETAIL:
        return render_student_item_detail(store, user or {}, item_id)
    if route == M.ROUTE_STUDENT_MY_ITEMS:
        return render_student_my_items(store, user or {}, query)
    if route == M.ROUTE_STUDENT_ORDERS:
        return render_student_orders(store, user or {}, query)
    if route == M.ROUTE_ADMIN_REVIEW:
        return render_admin_review(store, user or {}, query)
    if route == M.ROUTE_ADMIN_AUCTIONS:
        return render_admin_auctions(store, user or {}, query)
    if route == M.ROUTE_ADMIN_DISPUTES:
        return render_admin_disputes(store, user or {}, query)
    if route == M.ROUTE_ADMIN_STATS:
        return render_admin_stats(store, user or {}, query)
    if route == M.ROUTE_ADMIN_AUDITS:
        return render_admin_audits(store, user or {}, query)
    return render_not_found_page(user)


# ---------------------------------------------------------------------------
# 路由匹配
# ---------------------------------------------------------------------------

_ITEM_DETAIL_RE = re.compile(r"^/student/items/([^/]+)$")


def match_page_route(path: str) -> Tuple[Optional[str], str]:
    """返回 (route_template, item_id)。"""
    clean = path.split("?", 1)[0].rstrip("/") or "/"
    if clean == "/":
        return "/", ""
    if clean in M.ALL_PAGE_ROUTES:
        return clean, ""
    m = _ITEM_DETAIL_RE.match(clean)
    if m:
        return M.ROUTE_STUDENT_ITEM_DETAIL, m.group(1)
    return None, ""


def is_protected_route(route: Optional[str]) -> bool:
    if not route:
        return False
    return route in M.STUDENT_ROUTES or route in M.ADMIN_ROUTES


def route_allowed_for_role(route: Optional[str], role: Optional[str]) -> bool:
    if not route:
        return False
    if route == M.ROUTE_LOGIN:
        return True
    if route in M.STUDENT_ROUTES:
        return role == "STUDENT"
    if route in M.ADMIN_ROUTES:
        return role == "ADMIN"
    return False


# ---------------------------------------------------------------------------
# 接口适配（同源 JSON）
# ---------------------------------------------------------------------------

def _json_response(status: int, payload: Any) -> Tuple[int, Dict[str, str], str]:
    body = json.dumps(payload, ensure_ascii=False)
    headers = {"Content-Type": "application/json; charset=utf-8"}
    return status, headers, body


def _html_response(status: int, html: str) -> Tuple[int, Dict[str, str], str]:
    headers = {"Content-Type": "text/html; charset=utf-8"}
    return status, headers, html


def handle_page_request(
    path: str,
    store: _Store,
    user: Optional[Dict[str, Any]],
) -> Tuple[int, Dict[str, str], str]:
    """处理页面请求，返回 (status, headers, body)。"""
    route, item_id = match_page_route(path)
    if route is None:
        return _html_response(404, render_not_found_page(user))
    if route == "/":
        if not user:
            return 302, {"Location": M.ROUTE_LOGIN}, ""
        target = M.default_route_for_role(_role(user))
        return 302, {"Location": target}, ""
    if is_protected_route(route) and not user:
        return 302, {"Location": M.ROUTE_LOGIN}, ""
    if is_protected_route(route) and not route_allowed_for_role(route, _role(user)):
        return _html_response(403, render_forbidden_page(user))
    html = render_page(route, store, user, item_id, _query_params(path))
    return _html_response(200, html)


def handle_api_request(
    method: str,
    path: str,
    store: _Store,
    user: Optional[Dict[str, Any]],
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[int, Dict[str, str], str]:
    """同源 JSON 接口适配，返回 (status, headers, body)。"""
    clean = path.split("?", 1)[0].rstrip("/") or "/"
    role = _role(user)
    if clean == "/api/me":
        if not user:
            return _json_response(401, {"error": "未登录"})
        return _json_response(200, {"id": _uid(user), "role": role, "name": _user_name(user)})
    if clean == "/api/items" and method == "GET":
        if not user:
            return _json_response(401, {"error": "未登录"})
        now = _now()
        items = _visible_items_for_student(store.items(), user)
        return _json_response(200, {"items": [M.item_card_view(x, now) for x in items], "now": now})
    if clean == "/api/student/items" and method == "GET":
        if not user:
            return _json_response(401, {"error": "未登录"})
        uid = _uid(user)
        items = [x for x in store.items() if _item_owner(x) == uid]
        now = _now()
        return _json_response(200, {"items": [M.item_card_view(x, now) for x in items], "now": now})
    m = re.match(r"^/api/items/([^/]+)$", clean)
    if m and method == "GET":
        if not user:
            return _json_response(401, {"error": "未登录"})
        item = next((x for x in store.items() if _item_id(x) == m.group(1)), None)
        if item is None:
            return _json_response(404, {"error": "商品不存在"})
        status = _status_of(item)
        if status in ("PENDING", "REJECTED") and _item_owner(item) != _uid(user):
            return _json_response(404, {"error": "商品不存在"})
        now = _now()
        view = M.item_card_view(item, now)
        view["description"] = _item_description(item)
        view["now"] = now
        return _json_response(200, view)
    if clean == "/api/orders" and method == "GET":
        if not user:
            return _json_response(401, {"error": "未登录"})
        uid = _uid(user)
        items_by_id = {_item_id(x): x for x in store.items()}
        orders = [o for o in store.orders() if _order_buyer(o) == uid]
        return _json_response(200, {"orders": [M.order_card_view(o) for o in orders]})
    if clean == "/api/admin/stats" and method == "GET":
        if not user:
            return _json_response(401, {"error": "未登录"})
        if role != "ADMIN":
            return _json_response(403, {"error": "无权访问"})
        items = store.items()
        orders = store.orders()
        disputes = store.disputes()
        users = store.users()
        item_dist: Dict[str, int] = {}
        for x in items:
            s = _status_of(x)
            item_dist[s] = item_dist.get(s, 0) + 1
        order_dist: Dict[str, int] = {}
        for o in orders:
            s = _order_status(o)
            order_dist[s] = order_dist.get(s, 0) + 1
        return _json_response(200, {
            "userCount": len(users),
            "itemStatusDistribution": item_dist,
            "orderStatusDistribution": order_dist,
            "openDisputeCount": sum(1 for d in disputes if _dispute_status(d) == "OPEN"),
            "activeAuctionCount": sum(1 for x in items if _status_of(x) == "BIDDING"),
        })
    return _json_response(404, {"error": "接口不存在"})


# ---------------------------------------------------------------------------
# 兼容导出
# ---------------------------------------------------------------------------

def build_store(app: Any = None, data: Any = None) -> _Store:
    return _Store(app, data)


def page_meta(route: str) -> Dict[str, Any]:
    return M.page_meta(route)


def nav_for_role(role: Optional[str]) -> List[Dict[str, str]]:
    return M.nav_for_role(role)


def default_route_for_role(role: Optional[str]) -> str:
    return M.default_route_for_role(role)
