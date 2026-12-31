"""M9「前端界面与交互规范」界面检查脚本（ac9_1 / ac9_3 / ac9_4 / ac9_5）。

本脚本不启动 HTTP 服务器，直接调用 src.m9.service 的渲染函数，对生成的
HTML 做结构级断言，验证冻结契约中的界面规范验收条款。

由 tests/test_m9_ac1.py ~ ac4.py 以 ``pytest tests/ui_check.py -k ac9_x`` 方式调用。
"""
from __future__ import annotations

import os
import re
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.m9 import service as m9  # noqa: E402
from src.m9 import models as M  # noqa: E402


def _hex_to_rgb(color: str) -> tuple:
    color = (color or "").strip().lstrip("#")
    if len(color) == 3:
        color = "".join(c * 2 for c in color)
    if len(color) != 6:
        raise AssertionError("非法颜色值: %r" % color)
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


def _empty_db() -> dict:
    return {
        "users": [], "items": [], "bids": [], "orders": [],
        "reviews": [], "disputes": [], "audits": [],
        "extensions": [], "scans": [],
    }


def _student():
    return {"id": "u_student", "username": "student1", "role": "STUDENT"}


def _admin():
    return {"id": "u_admin", "username": "admin", "role": "ADMIN"}


def _make_items(count: int, status: str = "BIDDING") -> list:
    now = int(time.time())
    items = []
    for i in range(count):
        items.append({
            "id": "item_%d" % i,
            "sellerId": "u_seller",
            "title": "校园二手好物 %d" % i,
            "description": "九成新，可小刀",
            "category": "BOOK",
            "startPriceCents": 1000 + i * 100,
            "minIncrementCents": 100,
            "currentPriceCents": 1000 + i * 100,
            "bidCount": 0,
            "highestBidderId": None,
            "endTime": now + 3600,
            "status": status,
            "rejectReason": None,
            "winnerId": None,
            "createdAt": now,
            "updatedAt": now,
        })
    return items


# --------------------------------------------------------------------------- #
# ac9_1：学生端卡片网格 + 管理员端侧栏表格 + 导航集合不同
# --------------------------------------------------------------------------- #
def test_ac9_1_student_market_grid():
    db = _empty_db()
    db["items"] = _make_items(6)
    store = m9.build_store(data=db)
    html = m9.render_student_market(store, _student())

    assert 'class="item-grid"' in html, "学生集市应存在 .item-grid 容器"
    cards = re.findall(r'<article class="item-card"', html)
    assert len(cards) >= 6, "学生集市 .item-card 数量应 >= 6，实际 %d" % len(cards)
    assert re.search(r'\.item-grid\s*\{[^}]*display:\s*grid', html, re.S), \
        "学生集市 .item-grid 应为 grid 布局"


def test_ac9_1_admin_workbench_sidebar_table():
    db = _empty_db()
    db["items"] = _make_items(2, status="PENDING")
    store = m9.build_store(data=db)
    html = m9.render_admin_review(store, _admin())

    assert 'class="admin-sidebar"' in html, "管理员端应存在 .admin-sidebar 左侧导航"
    assert '<table class="admin-table">' in html, "管理员端应存在 table 工单表格"


def test_ac9_1_nav_sets_differ():
    db = _empty_db()
    db["items"] = _make_items(6)
    store = m9.build_store(data=db)
    student_html = m9.render_student_market(store, _student())
    admin_html = m9.render_admin_review(store, _admin())

    # 学生端导航在 .market-nav 里，管理员端导航在 .admin-sidebar 里，均为 <a> 文本
    student_nav = set(re.findall(r'<a[^>]*>([^<]+)</a>', student_html))
    admin_nav = set(re.findall(r'<a[^>]*>([^<]+)</a>', admin_html))
    assert student_nav, "学生端应有导航项"
    assert admin_nav, "管理员端应有导航项"
    assert student_nav != admin_nav, "两套界面的导航文本集合不应相同"


# --------------------------------------------------------------------------- #
# ac9_3：状态语义色 + 价格醒目深色
# --------------------------------------------------------------------------- #
def _badge_color_in(html: str, status: str) -> str:
    """从渲染出的 HTML 里提取指定状态徽章的内联颜色值。"""
    pattern = r'class="status-badge" style="color:(#[0-9a-fA-F]{6})"[^>]*>([^<]*)</span>'
    matches = re.findall(pattern, html)
    # 状态文本匹配（label 即状态中文名，如「竞价中」「待审核」「已拒绝」）
    label = M.status_semantic(status)[1]
    for color, text in matches:
        if text == label:
            return color
    raise AssertionError("未找到状态 %s 的徽章颜色（label=%s），已见: %s"
                         % (status, label, matches[:10]))


def test_ac9_3_status_semantic_colors():
    now = int(time.time())

    # BIDDING 在学生集市可见（绿色）
    db = _empty_db()
    db["items"].append({
        "id": "item_bidding", "sellerId": "u_seller",
        "title": "竞价中商品", "description": "d", "category": "BOOK",
        "startPriceCents": 1000, "minIncrementCents": 100,
        "currentPriceCents": 1000, "bidCount": 0, "highestBidderId": None,
        "endTime": now + 3600, "status": "BIDDING",
        "rejectReason": None, "winnerId": None,
        "createdAt": now, "updatedAt": now,
    })
    market_html = m9.render_student_market(m9.build_store(data=db), _student())
    r, g, b = _hex_to_rgb(_badge_color_in(market_html, "BIDDING"))
    assert r < g, "BIDDING 应为绿色（R<G），实际 rgb=(%d,%d,%d)" % (r, g, b)

    # PENDING / REJECTED 在管理员审核队列可见（橙 / 红）
    db2 = _empty_db()
    for idx, status in enumerate(("PENDING", "REJECTED")):
        db2["items"].append({
            "id": "item_color_%d" % idx, "sellerId": "u_seller",
            "title": "状态色测试 %d" % idx, "description": "d",
            "category": "BOOK", "startPriceCents": 1000,
            "minIncrementCents": 100, "currentPriceCents": 1000,
            "bidCount": 0, "highestBidderId": None,
            "endTime": now + 3600, "status": status,
            "rejectReason": None, "winnerId": None,
            "createdAt": now, "updatedAt": now,
        })
    review_html = m9.render_admin_review(m9.build_store(data=db2), _admin())

    # PENDING 橙色：R > G 且 G > B
    r, g, b = _hex_to_rgb(_badge_color_in(review_html, "PENDING"))
    assert r > g and g > b, "PENDING 应为橙色（R>G 且 G>B），实际 rgb=(%d,%d,%d)" % (r, g, b)

    # REJECTED 红色：R > G 且 R > B
    r, g, b = _hex_to_rgb(_badge_color_in(review_html, "REJECTED"))
    assert r > g and r > b, "REJECTED 应为红色（R>G 且 R>B），实际 rgb=(%d,%d,%d)" % (r, g, b)


def test_ac9_3_current_price_dark_and_bold():
    db = _empty_db()
    db["items"] = _make_items(2)
    store = m9.build_store(data=db)
    html = m9.render_student_market(store, _student())

    # .current-price 样式：深色（三分量 < 100）且 font-weight >= 600
    m = re.search(r'\.current-price\s*\{([^}]*)\}', html, re.S)
    assert m, "应存在 .current-price 样式规则"
    rule = m.group(1)
    fw = re.search(r'font-weight:\s*(\d+)', rule)
    assert fw and int(fw.group(1)) >= 600, ".current-price font-weight 应 >= 600，规则: %s" % rule
    color = re.search(r'color:\s*(#[0-9a-fA-F]{6})', rule)
    assert color, ".current-price 应指定颜色，规则: %s" % rule
    r, g, b = _hex_to_rgb(color.group(1))
    assert r < 100 and g < 100 and b < 100, \
        ".current-price 应为深色（RGB 三分量均 < 100），实际 rgb=(%d,%d,%d)" % (r, g, b)


# --------------------------------------------------------------------------- #
# ac9_4：倒计时基准 + 延时标记 + 被超越非模态提示
# --------------------------------------------------------------------------- #
def test_ac9_4_countdown_and_toast_structures():
    db = _empty_db()
    now = int(time.time())
    db["items"].append({
        "id": "item_detail_1", "sellerId": "u_seller",
        "title": "倒计时测试", "description": "d", "category": "BOOK",
        "startPriceCents": 1000, "minIncrementCents": 100,
        "currentPriceCents": 1000, "bidCount": 0, "highestBidderId": None,
        "endTime": now + 3600, "status": "BIDDING",
        "rejectReason": None, "winnerId": None,
        "createdAt": now, "updatedAt": now,
    })
    store = m9.build_store(data=db)
    html = m9.render_student_item_detail(store, _student(), "item_detail_1")

    # 倒计时基准：countdown 元素带 data-end-time 与初始文本
    assert 'class="countdown"' in html, "商品详情应存在倒计时元素"
    assert 'data-end-time=' in html, "倒计时应带 data-end-time 基准"
    assert 'window.__APP_NOW__=' in html, "倒计时应以服务端 APP_NOW 为基准"

    # 延时标记容器（extended 触发「刚刚延时」）
    assert 'id="extended-tag"' in html, "详情页应存在延时标记容器"
    assert "刚刚延时" in html, "延时标记应能显示「刚刚延时」"

    # 被超越非模态提示（outbid-toast）
    assert ".outbid-toast" in html, "应定义 .outbid-toast 样式"
    assert "'outbid-toast'" in html, "被超越提示应使用 outbid-toast 类"


# --------------------------------------------------------------------------- #
# ac9_5：订单步骤条 + 支付/评价入口按状态出现 + 争议时间线
# --------------------------------------------------------------------------- #
def test_ac9_5_order_steps_and_actions():
    now = int(time.time())
    db = _empty_db()
    db["items"].append({
        "id": "item_ord_1", "sellerId": "u_seller", "title": "订单商品",
        "description": "d", "category": "BOOK", "startPriceCents": 1000,
        "minIncrementCents": 100, "currentPriceCents": 1000, "bidCount": 0,
        "highestBidderId": None, "endTime": now + 3600, "status": "SOLD",
        "rejectReason": None, "winnerId": "u_student",
        "createdAt": now, "updatedAt": now,
    })
    db["orders"] = [
        {"id": "ord_pay", "itemId": "item_ord_1", "buyerId": "u_student",
         "sellerId": "u_seller", "amountCents": 1200,
         "status": "PENDING_PAYMENT", "createdAt": now, "paidAt": None},
        {"id": "ord_paid", "itemId": "item_ord_1", "buyerId": "u_student",
         "sellerId": "u_seller", "amountCents": 1300,
         "status": "PAID", "createdAt": now, "paidAt": now},
    ]
    db["disputes"] = [
        {"id": "disp_1", "orderId": "ord_paid", "initiatorId": "u_student",
         "reason": "商品与描述不符", "status": "OPEN",
         "resolution": None, "resolutionNote": None,
         "createdAt": now, "resolvedAt": None},
    ]
    store = m9.build_store(data=db)
    html = m9.render_student_orders(store, _student())

    # 待付款订单：order-steps 含三个节点 + 模拟支付按钮
    pay_card = re.search(r'data-order-id="ord_pay".*?</div>\s*</div>', html, re.S)
    assert pay_card, "应渲染待付款订单卡片 ord_pay"
    card = pay_card.group(0)
    assert 'class="order-steps"' in card, "待付款卡片应含 .order-steps"
    assert 'data-action="pay"' in card, "待付款卡片应含「模拟支付」按钮"
    for node in ("待付款", "已支付", "已完成"):
        assert node in card, "订单步骤条应含节点「%s」" % node

    # 已支付订单：评价入口 + 无模拟支付按钮
    paid_card = re.search(r'data-order-id="ord_paid".*?</div>\s*</div>', html, re.S)
    assert paid_card, "应渲染已支付订单卡片 ord_paid"
    card2 = paid_card.group(0)
    assert 'data-action="review"' in card2, "已支付卡片应含「评价」入口"
    assert 'data-action="pay"' not in card2, "已支付卡片不应含「模拟支付」按钮"

    # 争议卡片：dispute-timeline 含发起时间与状态 2 段
    assert 'class="dispute-timeline"' in html, "争议卡片应含 .dispute-timeline"
    tl = re.search(r'class="dispute-timeline">(.*?)</ul>', html, re.S)
    assert tl, "应渲染争议时间线内容"
    entries = re.findall(r'<li><strong>([^<]+)</strong>：([^<]*)</li>', tl.group(1))
    assert len(entries) >= 2, "争议时间线应含发起时间与状态 2 段，实际 %d 段" % len(entries)
