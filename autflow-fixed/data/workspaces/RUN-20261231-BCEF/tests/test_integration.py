"""集成联调与整体验收测试。

验证 ``src.app`` 装配后各模块（身份认证、商品发布与审核、浏览筛选、竞价、
到期扫描、订单与模拟支付、评价与争议、统计与审计）能通过 WSGI 入口协同工作。

范围约束：
- 只通过 ``src.app.create_app`` 的 WSGI 接口发起请求，不启动真实服务器；
- 全部业务数据放在 tmp_path 隔离目录，不读写共享 data/db.json；
- 每个用例独立 app 实例，互不污染。
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from src.app import create_app  # noqa: E402


# --------------------------------------------------------------------------
# WSGI 测试辅助
# --------------------------------------------------------------------------
def _wsgi(app, method: str, path: str, body=None, cookie: str | None = None) -> dict:
    if isinstance(body, (dict, list)):
        body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path.split("?")[0],
        "QUERY_STRING": path.split("?", 1)[1] if "?" in path else "",
        "CONTENT_LENGTH": str(len(body)) if body else "0",
        "wsgi.input": io.BytesIO(body or b""),
        "HTTP_COOKIE": cookie or "",
    }
    captured: dict = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    chunks = app(env, start_response)
    captured["body"] = b"".join(chunks).decode("utf-8")
    return captured


def _code(resp: dict) -> int:
    return int(str(resp["status"]).split(" ", 1)[0])


def _json(resp: dict):
    return json.loads(resp["body"])


def _login(app, username: str, password: str) -> tuple[str, str]:
    r = _wsgi(app, "POST", "/api/auth/login", {"username": username, "password": password})
    assert r["status"].startswith("200"), "登录失败: %s" % r["body"]
    data = json.loads(r["body"])
    return str(data["sessionId"]), str(data["role"])


def _cookie(app, username: str, password: str) -> str:
    sid, _role = _login(app, username, password)
    return "session_id=" + sid


def _future_iso(hours: int = 24) -> str:
    dt = datetime.now(timezone.utc) + timedelta(hours=hours)
    return dt.isoformat().replace("+00:00", "Z")


def _item_payload(**overrides) -> dict:
    payload = {
        "title": "集成测试二手教材",
        "description": "九成新，无笔记",
        "category": "BOOK",
        "startPriceCents": 2000,
        "minIncrementCents": 100,
        "endTime": _future_iso(24),
    }
    payload.update(overrides)
    return payload


def _create_item(app, cookie: str, **overrides) -> dict:
    r = _wsgi(app, "POST", "/api/items", _item_payload(**overrides), cookie=cookie)
    assert r["status"].startswith("201"), "发布商品失败: %s" % r["body"]
    return _json(r)


def _approve(app, admin_cookie: str, item_id: str) -> None:
    r = _wsgi(app, "POST", "/api/admin/items/%s/approve" % item_id, {}, cookie=admin_cookie)
    assert r["status"].startswith("200"), "审核通过失败: %s" % r["body"]


def _db_file(app) -> str:
    """定位当前 app 实例使用的本地 JSON 数据文件。"""
    for attr in ("data_file", "db_file", "data_path"):
        val = getattr(app, attr, None)
        if isinstance(val, str) and val:
            return val
    store = getattr(app, "store", None)
    for attr in ("data_file", "db_file", "path", "data_path"):
        val = getattr(store, attr, None)
        if isinstance(val, str) and val:
            return val
    raise AssertionError("无法定位 app 的本地数据文件路径")


def _read_db(app) -> dict:
    with open(_db_file(app), "r", encoding="utf-8") as fh:
        return json.load(fh)


def _table_len(db: dict, *names: str) -> int:
    for name in names:
        if name in db and isinstance(db[name], (list, dict)):
            return len(db[name])
    return 0


_COUNTDOWN_RE = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b")


def _extract_cards(html: str) -> list[str]:
    """从集市页 HTML 中切出每个 item-card 元素的文本片段。

    item-card 是 ``<article class="item-card">`` 到 ``</article>`` 的完整块，
    直接按 article 标签边界切分，避免内部 div 层级干扰。
    """
    cards: list[str] = []
    for match in re.finditer(r'<article\b[^>]*item-card[^>]*>.*?</article>', html, re.S):
        cards.append(match.group(0))
    return cards


def _has_button(html: str, label: str) -> bool:
    """判断页面中是否存在文本为 label 的按钮（button 或带按钮语义的元素）。"""
    for match in re.finditer(r"<button\b[^>]*>(.*?)</button>", html, re.S):
        if label in re.sub(r"<[^>]+>", "", match.group(1)):
            return True
    return False


# --------------------------------------------------------------------------
# 装配与基础页面
# --------------------------------------------------------------------------
def test_app_factory_creates_callable_wsgi(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    assert callable(app)
    assert hasattr(app, "store")


def test_login_page_renders_with_heading(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    r = _wsgi(app, "GET", "/login")
    assert r["status"].startswith("200")
    assert "<h1" in r["body"]


def test_unauth_redirects_to_login(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    r = _wsgi(app, "GET", "/student/market")
    assert r["status"].startswith("302")
    assert r["headers"].get("Location") == "/login"


# --------------------------------------------------------------------------
# AC-M1-01 未登录拦截
# --------------------------------------------------------------------------
def test_ac_m1_01_unauth_api_returns_401(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    r = _wsgi(app, "GET", "/api/me")
    assert _code(r) == 401, "未登录访问 /api/me 应返回 401: %s" % r["status"]


def test_ac_m1_01_unauth_page_redirects_to_login(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    r = _wsgi(app, "GET", "/student/market")
    assert _code(r) == 302
    assert r["headers"].get("Location") == "/login"
    login_page = _wsgi(app, "GET", "/login")
    assert "登录" in login_page["body"]


# --------------------------------------------------------------------------
# AC-M1-02 角色默认落地页与导航差异
# --------------------------------------------------------------------------
def test_ac_m1_02_student_root_redirects_to_market(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    cookie = _cookie(app, "student1", "student1pass")

    r = _wsgi(app, "GET", "/", cookie=cookie)
    assert _code(r) in (301, 302, 303), "学生访问 / 应跳转: %s" % r["status"]
    assert r["headers"].get("Location") == "/student/market"

    market = _wsgi(app, "GET", "/student/market", cookie=cookie)
    assert market["status"].startswith("200")
    assert "我的商品" in market["body"]
    assert "我的订单" in market["body"]


def test_ac_m1_02_admin_root_redirects_to_review(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    cookie = _cookie(app, "admin", "adminpass")

    r = _wsgi(app, "GET", "/", cookie=cookie)
    assert _code(r) in (301, 302, 303), "管理员访问 / 应跳转: %s" % r["status"]
    assert r["headers"].get("Location") == "/admin/review"

    review = _wsgi(app, "GET", "/admin/review", cookie=cookie)
    assert review["status"].startswith("200")
    for nav in ("审核队列", "拍卖管理", "争议处理", "统计与审计"):
        assert nav in review["body"], "管理员导航缺少 %s" % nav
    assert "我要出价" not in review["body"], "管理员页面不应出现“我要出价”按钮"


# --------------------------------------------------------------------------
# AC-M1-03 管理员不能参与买卖，且不产生数据
# --------------------------------------------------------------------------
def test_ac_m1_03_admin_cannot_bid_order_pay_review_dispute(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    other_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    # 前置：BIDDING 商品
    item = _create_item(app, student_cookie, title="管理员越权测试商品")
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    # 前置：PENDING_PAYMENT 订单（学生出价 → 扫描 → 下单）
    bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 2100}, cookie=other_cookie)
    assert bid["status"].startswith("201"), "出价失败: %s" % bid["body"]

    scan = _wsgi(app, "POST", "/api/admin/auctions/scan", {}, cookie=admin_cookie)
    assert scan["status"].startswith("200"), "扫描失败: %s" % scan["body"]

    order = _wsgi(app, "POST", "/api/orders", {"itemId": item_id}, cookie=other_cookie)
    assert order["status"].startswith("201"), "下单失败: %s" % order["body"]
    order_id = str(_json(order)["id"])

    # 前置：PAID 订单
    pay = _wsgi(app, "POST", "/api/orders/%s/pay" % order_id, {}, cookie=other_cookie)
    assert pay["status"].startswith("200"), "支付失败: %s" % pay["body"]

    before = _read_db(app)
    before_counts = {
        "bids": _table_len(before, "bids"),
        "orders": _table_len(before, "orders"),
        "reviews": _table_len(before, "reviews"),
        "disputes": _table_len(before, "disputes"),
    }

    # 管理员依次调用五个买卖接口，均须 403
    r_bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                  {"amountCents": 9999}, cookie=admin_cookie)
    assert _code(r_bid) == 403, "管理员出价应 403: %s" % r_bid["status"]

    r_order = _wsgi(app, "POST", "/api/orders", {"itemId": item_id}, cookie=admin_cookie)
    assert _code(r_order) == 403, "管理员下单应 403: %s" % r_order["status"]

    r_pay = _wsgi(app, "POST", "/api/orders/%s/pay" % order_id, {}, cookie=admin_cookie)
    assert _code(r_pay) == 403, "管理员支付应 403: %s" % r_pay["status"]

    r_review = _wsgi(app, "POST", "/api/orders/%s/reviews" % order_id,
                     {"rating": 5, "content": "管理员越权评价"}, cookie=admin_cookie)
    assert _code(r_review) == 403, "管理员评价应 403: %s" % r_review["status"]

    r_dispute = _wsgi(app, "POST", "/api/orders/%s/disputes" % order_id,
                      {"reason": "管理员越权争议"}, cookie=admin_cookie)
    assert _code(r_dispute) == 403, "管理员发起争议应 403: %s" % r_dispute["status"]

    after = _read_db(app)
    after_counts = {
        "bids": _table_len(after, "bids"),
        "orders": _table_len(after, "orders"),
        "reviews": _table_len(after, "reviews"),
        "disputes": _table_len(after, "disputes"),
    }
    assert after_counts == before_counts, "管理员越权调用不应产生数据: %s -> %s" % (
        before_counts, after_counts)


# --------------------------------------------------------------------------
# AC-M2-01 商品创建与校验
# --------------------------------------------------------------------------
def test_ac_m2_01_create_item_pending_with_integer_cents(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    cookie = _cookie(app, "student1", "student1pass")

    r = _wsgi(app, "POST", "/api/items", _item_payload(
        title="高数教材", description="九成新", category="BOOK",
        startPriceCents=1000, minIncrementCents=100,
    ), cookie=cookie)
    assert r["status"].startswith("201"), "创建商品失败: %s" % r["body"]
    created = _json(r)
    assert created["status"] == "PENDING"
    assert created["startPriceCents"] == 1000
    assert created["minIncrementCents"] == 100
    assert isinstance(created["startPriceCents"], int)
    assert isinstance(created["minIncrementCents"], int)

    detail = _wsgi(app, "GET", "/api/items/%s" % created["id"], cookie=cookie)
    assert detail["status"].startswith("200")
    got = _json(detail)
    assert got["status"] == "PENDING"
    assert got["startPriceCents"] == 1000
    assert got["minIncrementCents"] == 100


def test_ac_m2_01_create_item_validation_errors(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    cookie = _cookie(app, "student1", "student1pass")

    bad_payloads = [
        _item_payload(title=""),
        _item_payload(title="x" * 101),
        _item_payload(description=""),
        _item_payload(description="x" * 2001),
        _item_payload(category="NOT_A_CATEGORY"),
        _item_payload(startPriceCents=0),
        _item_payload(startPriceCents=-100),
        _item_payload(minIncrementCents=0),
        _item_payload(endTime="2000-01-01T00:00:00Z"),
    ]
    for payload in bad_payloads:
        r = _wsgi(app, "POST", "/api/items", payload, cookie=cookie)
        assert _code(r) == 400, "非法输入应 400: %s -> %s" % (payload, r["status"])


# --------------------------------------------------------------------------
# AC-M2-02 审核通过与拒绝
# --------------------------------------------------------------------------
def test_ac_m2_02_approve_and_reject(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, student_cookie, title="待审核通过商品")
    item_id = str(item["id"])
    r = _wsgi(app, "POST", "/api/admin/items/%s/approve" % item_id, {}, cookie=admin_cookie)
    assert r["status"].startswith("200"), "审核通过失败: %s" % r["body"]
    detail = _wsgi(app, "GET", "/api/items/%s" % item_id, cookie=student_cookie)
    assert _json(detail)["status"] == "BIDDING"

    item2 = _create_item(app, student_cookie, title="待审核拒绝商品")
    item2_id = str(item2["id"])
    r_no_reason = _wsgi(app, "POST", "/api/admin/items/%s/reject" % item2_id,
                        {}, cookie=admin_cookie)
    assert _code(r_no_reason) == 400, "拒绝未填原因应 400: %s" % r_no_reason["status"]

    r_reason = _wsgi(app, "POST", "/api/admin/items/%s/reject" % item2_id,
                     {"reason": "图片与描述不符"}, cookie=admin_cookie)
    assert r_reason["status"].startswith("200"), "拒绝失败: %s" % r_reason["body"]
    detail2 = _json(_wsgi(app, "GET", "/api/items/%s" % item2_id, cookie=student_cookie))
    assert detail2["status"] == "REJECTED"
    assert detail2.get("rejectReason"), "拒绝原因应非空"


# --------------------------------------------------------------------------
# AC-M2-03 可见性隔离
# --------------------------------------------------------------------------
def test_ac_m2_03_pending_item_visibility(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    cookie_a = _cookie(app, "student1", "student1pass")
    cookie_b = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, cookie_a, title="学生A的待审核商品X")
    item_id = str(item["id"])

    listing_b = _wsgi(app, "GET", "/api/items?status=ALL&page=1&pageSize=50", cookie=cookie_b)
    assert listing_b["status"].startswith("200"), "列表失败: %s" % listing_b["body"]
    assert "学生A的待审核商品X" not in listing_b["body"], "学生B不应看到他人待审核商品"

    own = _wsgi(app, "GET", "/api/items/%s" % item_id, cookie=cookie_a)
    assert own["status"].startswith("200"), "所有者应可见: %s" % own["status"]

    admin_list = _wsgi(app, "GET", "/api/admin/items?status=PENDING", cookie=admin_cookie)
    assert admin_list["status"].startswith("200"), "管理员列表失败: %s" % admin_list["body"]
    assert "学生A的待审核商品X" in admin_list["body"], "管理员应看到待审核商品"


# --------------------------------------------------------------------------
# AC-M3-01 列表筛选、排序、分页与非法参数
# --------------------------------------------------------------------------
def test_ac_m3_01_list_filters_and_invalid_params(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, student_cookie, title="书本书本测试",
                        category="BOOK", startPriceCents=1000, minIncrementCents=100)
    _approve(app, admin_cookie, str(item["id"]))

    r = _wsgi(app, "GET",
              "/api/items?keyword=%E4%B9%A6&category=BOOK&minPriceCents=0"
              "&maxPriceCents=5000&status=BIDDING&sort=endTimeAsc&page=1&pageSize=12",
              cookie=student_cookie)
    assert r["status"].startswith("200"), "筛选查询失败: %s" % r["body"]
    data = _json(r)
    items = data.get("items", data if isinstance(data, list) else [])
    assert isinstance(items, list)
    for it in items:
        assert it["category"] == "BOOK"
        assert 0 <= it["startPriceCents"] <= 5000

    bad_page = _wsgi(app, "GET", "/api/items?page=0", cookie=student_cookie)
    assert _code(bad_page) == 400, "page=0 应 400: %s" % bad_page["status"]

    bad_range = _wsgi(app, "GET", "/api/items?minPriceCents=5000&maxPriceCents=1000",
                      cookie=student_cookie)
    assert _code(bad_range) == 400, "价格区间倒置应 400: %s" % bad_range["status"]


# --------------------------------------------------------------------------
# AC-M3-02 集市卡片网格
# --------------------------------------------------------------------------
def test_ac_m3_02_market_card_grid(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, student_cookie, title="集市卡片测试商品", category="BOOK")
    _approve(app, admin_cookie, str(item["id"]))

    r = _wsgi(app, "GET", "/student/market", cookie=student_cookie)
    assert r["status"].startswith("200")
    body = r["body"]
    assert 'class="item-grid"' in body
    assert "item-card" in body, "集市页应渲染 item-card 卡片"
    assert "¥" in body, "卡片应展示以 ¥ 开头的当前价"
    assert "集市卡片测试商品" in body, "卡片应展示商品标题"

    # 卡片必须包含：分类占位图、标题、当前价、出价次数、倒计时、状态标签
    cards = _extract_cards(body)
    assert len(cards) >= 1, "集市页应至少渲染一张 item-card 卡片"
    card = cards[0]
    assert "集市卡片测试商品" in card, "首张卡片应包含商品标题"
    assert "BOOK" in card or "图书" in card, "卡片应包含分类名: %s" % card
    assert "¥" in card, "卡片应包含以 ¥ 开头的当前价: %s" % card
    assert "出价" in card, "卡片应包含出价次数: %s" % card
    assert _COUNTDOWN_RE.search(card), "卡片应包含 mm:ss 或 hh:mm:ss 倒计时: %s" % card
    assert any(tag in card for tag in ("竞价中", "BIDDING", "已结束", "已成交")), \
        "卡片应包含状态标签: %s" % card


# --------------------------------------------------------------------------
# AC-M4-01 出价与并发控制
# --------------------------------------------------------------------------
def test_ac_m4_01_bid_rules_and_expired(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    other_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, student_cookie, title="竞价测试商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    # 合法出价
    ok = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
               {"amountCents": 1100}, cookie=other_cookie)
    assert ok["status"].startswith("201"), "合法出价应成功: %s" % ok["body"]

    # 低价出价
    low = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 1150}, cookie=other_cookie)
    assert _code(low) == 409, "低于最小加价应 409: %s" % low["status"]

    # 出价记录可查询
    bids = _wsgi(app, "GET", "/api/items/%s/bids" % item_id, cookie=student_cookie)
    assert bids["status"].startswith("200"), "出价记录查询失败: %s" % bids["body"]


def test_ac_m4_01_bid_at_end_time_returns_409(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    # 商品创建时 endTime 必须在未来（M2 校验），用 APP_NOW 把业务时间推进到 endTime 再出价
    fixed = datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    end_iso = fixed.isoformat().replace("+00:00", "Z")
    item = _create_item(app, student_cookie, title="过期竞价商品", endTime=end_iso)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    old = os.environ.get("APP_NOW")
    os.environ["APP_NOW"] = end_iso
    try:
        r = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                  {"amountCents": 9999}, cookie=student_cookie)
        assert _code(r) == 409, "到达结束时间后出价应 409: %s" % r["status"]
    finally:
        if old is None:
            os.environ.pop("APP_NOW", None)
        else:
            os.environ["APP_NOW"] = old


# --------------------------------------------------------------------------
# AC-M5-01 到期扫描与延时
# --------------------------------------------------------------------------
def test_ac_m5_01_scan_closes_expired_auction(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    bidder_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, student_cookie, title="到期扫描测试商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 1100}, cookie=bidder_cookie)
    assert bid["status"].startswith("201"), "出价失败: %s" % bid["body"]

    scan = _wsgi(app, "POST", "/api/admin/auctions/scan", {}, cookie=admin_cookie)
    assert scan["status"].startswith("200"), "扫描失败: %s" % scan["body"]

    # 扫描后商品应关闭并选出最高出价者
    detail = _json(_wsgi(app, "GET", "/api/items/%s" % item_id, cookie=student_cookie))
    assert detail["status"] in ("CLOSED", "SOLD", "ENDED"), \
        "扫描后商品应关闭: %s" % detail["status"]


# --------------------------------------------------------------------------
# AC-M6-01 订单与模拟支付
# --------------------------------------------------------------------------
def test_ac_m6_01_order_and_pay_flow(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    seller_cookie = _cookie(app, "student1", "student1pass")
    buyer_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, seller_cookie, title="订单流程测试商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 1100}, cookie=buyer_cookie)
    assert bid["status"].startswith("201"), "出价失败: %s" % bid["body"]

    scan = _wsgi(app, "POST", "/api/admin/auctions/scan", {}, cookie=admin_cookie)
    assert scan["status"].startswith("200"), "扫描失败: %s" % scan["body"]

    # 非中标者不能下单
    non_winner = _wsgi(app, "POST", "/api/orders", {"itemId": item_id}, cookie=seller_cookie)
    assert _code(non_winner) == 403, "非中标者下单应 403: %s" % non_winner["status"]

    order = _wsgi(app, "POST", "/api/orders", {"itemId": item_id}, cookie=buyer_cookie)
    assert order["status"].startswith("201"), "中标者下单失败: %s" % order["body"]
    order_id = str(_json(order)["id"])

    pay = _wsgi(app, "POST", "/api/orders/%s/pay" % order_id, {}, cookie=buyer_cookie)
    assert pay["status"].startswith("200"), "模拟支付失败: %s" % pay["body"]

    # 重复付款返回冲突
    pay_again = _wsgi(app, "POST", "/api/orders/%s/pay" % order_id, {}, cookie=buyer_cookie)
    assert _code(pay_again) == 409, "重复付款应 409: %s" % pay_again["status"]


# --------------------------------------------------------------------------
# AC-M7-01 评价与争议
# --------------------------------------------------------------------------
def test_ac_m7_01_review_and_dispute(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    seller_cookie = _cookie(app, "student1", "student1pass")
    buyer_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, seller_cookie, title="评价争议测试商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 1100}, cookie=buyer_cookie)
    assert bid["status"].startswith("201"), "出价失败: %s" % bid["body"]
    scan = _wsgi(app, "POST", "/api/admin/auctions/scan", {}, cookie=admin_cookie)
    assert scan["status"].startswith("200"), "扫描失败: %s" % scan["body"]
    order = _wsgi(app, "POST", "/api/orders", {"itemId": item_id}, cookie=buyer_cookie)
    assert order["status"].startswith("201"), "下单失败: %s" % order["body"]
    order_id = str(_json(order)["id"])
    pay = _wsgi(app, "POST", "/api/orders/%s/pay" % order_id, {}, cookie=buyer_cookie)
    assert pay["status"].startswith("200"), "支付失败: %s" % pay["body"]

    # 已支付订单可评价一次
    review = _wsgi(app, "POST", "/api/orders/%s/reviews" % order_id,
                   {"rating": 5, "content": "交易顺利"}, cookie=buyer_cookie)
    assert review["status"].startswith("201"), "评价失败: %s" % review["body"]

    review_again = _wsgi(app, "POST", "/api/orders/%s/reviews" % order_id,
                         {"rating": 4, "content": "重复评价"}, cookie=buyer_cookie)
    assert _code(review_again) == 409, "重复评价应 409: %s" % review_again["status"]

    # 买卖双方可发起争议
    dispute = _wsgi(app, "POST", "/api/orders/%s/disputes" % order_id,
                    {"reason": "商品与描述不符"}, cookie=buyer_cookie)
    assert dispute["status"].startswith("201"), "发起争议失败: %s" % dispute["body"]
    dispute_id = str(_json(dispute)["id"])

    # 管理员裁决
    resolve = _wsgi(app, "POST", "/api/admin/disputes/%s/resolve" % dispute_id,
                    {"decision": "REFUND", "note": "同意退款"}, cookie=admin_cookie)
    assert resolve["status"].startswith("200"), "裁决失败: %s" % resolve["body"]

    resolve_again = _wsgi(app, "POST", "/api/admin/disputes/%s/resolve" % dispute_id,
                          {"decision": "REFUND", "note": "重复裁决"}, cookie=admin_cookie)
    assert _code(resolve_again) == 409, "重复裁决应 409: %s" % resolve_again["status"]


# --------------------------------------------------------------------------
# AC-M8-01 统计与审计
# --------------------------------------------------------------------------
def test_ac_m8_01_stats_and_audits(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    _create_item(app, student_cookie, title="统计测试商品")

    stats = _wsgi(app, "GET", "/api/admin/stats", cookie=admin_cookie)
    assert stats["status"].startswith("200"), "统计接口失败: %s" % stats["body"]
    data = _json(stats)
    for field in ("activeAuctionCount", "itemStatusDistribution",
                  "openDisputeCount", "orderStatusDistribution", "userCount"):
        assert field in data, "统计响应缺少字段 %s" % field

    audits = _wsgi(app, "GET", "/api/admin/audits", cookie=admin_cookie)
    assert audits["status"].startswith("200"), "审计接口失败: %s" % audits["body"]

    # 学生访问管理接口应被拒绝
    denied = _wsgi(app, "GET", "/api/admin/stats", cookie=student_cookie)
    assert _code(denied) == 403, "学生访问管理统计应 403: %s" % denied["status"]


# --------------------------------------------------------------------------
# AC-APP-C05 越权访问不泄露数据
# --------------------------------------------------------------------------
def test_ac_app_c05_unauthorized_no_data_leak(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    cookie_a = _cookie(app, "student1", "student1pass")
    cookie_b = _cookie(app, "student2", "student2pass")

    item = _create_item(app, cookie_a, title="敏感标题不应泄露")
    item_id = str(item["id"])

    r = _wsgi(app, "GET", "/api/items/%s" % item_id, cookie=cookie_b)
    assert _code(r) in (403, 404), "他人待审核商品详情应 403/404: %s" % r["status"]
    assert "敏感标题不应泄露" not in r["body"], "响应体不应泄露商品标题"


# --------------------------------------------------------------------------
# 角色隔离（原有回归）
# --------------------------------------------------------------------------
def test_role_isolation_on_write(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    sid, role = _login(app, "admin", "adminpass")
    assert role == "ADMIN"
    cookie = "session_id=" + sid

    r = _wsgi(app, "POST", "/api/items", _item_payload(title="管理员违规商品"), cookie=cookie)
    assert r["status"].startswith(("403", "409")), "管理员发布商品应被拒绝: %s" % r["status"]


def test_admin_review_page_with_sidebar(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    sid, role = _login(app, "admin", "adminpass")
    assert role == "ADMIN"
    cookie = "session_id=" + sid

    r = _wsgi(app, "GET", "/admin/review", cookie=cookie)
    assert r["status"].startswith("200")
    assert 'class="admin-sidebar"' in r["body"]

    r2 = _wsgi(app, "GET", "/student/market", cookie=cookie)
    assert r2["status"].startswith("403"), "管理员不应访问学生集市: %s" % r2["status"]


def test_ac_m5_03_admin_auction_page_scan_button(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    admin_cookie = _cookie(app, "admin", "adminpass")

    r = _wsgi(app, "GET", "/admin/auctions", cookie=admin_cookie)
    assert r["status"].startswith("200"), "拍卖管理页应可访问: %s" % r["status"]
    body = r["body"]
    assert _has_button(body, "立即扫描到期拍卖"), "拍卖管理页应存在“立即扫描到期拍卖”按钮"
    assert "我要出价" not in body, "管理员拍卖页不应出现“我要出价”按钮"
    assert "模拟支付" not in body, "管理员拍卖页不应出现“模拟支付”按钮"

    scan = _wsgi(app, "POST", "/api/admin/auctions/scan", {}, cookie=admin_cookie)
    assert scan["status"].startswith("200"), "扫描接口失败: %s" % scan["body"]

    after = _wsgi(app, "GET", "/admin/auctions", cookie=admin_cookie)
    assert after["status"].startswith("200")
    assert "最近扫描" in after["body"] or "扫描结果" in after["body"], \
        "扫描后页面应展示最近扫描结果区域"
    assert _COUNTDOWN_RE.search(after["body"]) or "扫描时间" in after["body"], \
        "最近扫描结果应包含扫描时间"


def test_ac_m6_03_student_orders_page(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    seller_cookie = _cookie(app, "student1", "student1pass")
    buyer_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, seller_cookie, title="订单页测试商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 1100}, cookie=buyer_cookie)
    assert bid["status"].startswith("201"), "出价失败: %s" % bid["body"]
    scan = _wsgi(app, "POST", "/api/admin/auctions/scan", {}, cookie=admin_cookie)
    assert scan["status"].startswith("200"), "扫描失败: %s" % scan["body"]
    order = _wsgi(app, "POST", "/api/orders", {"itemId": item_id}, cookie=buyer_cookie)
    assert order["status"].startswith("201"), "下单失败: %s" % order["body"]
    order_id = str(_json(order)["id"])

    page = _wsgi(app, "GET", "/student/orders", cookie=buyer_cookie)
    assert page["status"].startswith("200"), "我的订单页应可访问: %s" % page["status"]
    body = page["body"]
    assert "order-card" in body or "订单" in body, "我的订单页应展示订单卡片"
    assert "待付款" in body, "待付款订单卡片应显示“待付款”"
    assert _COUNTDOWN_RE.search(body), "待付款订单应显示付款倒计时"
    assert _has_button(body, "模拟支付"), "待付款订单应提供“模拟支付”按钮"

    pay = _wsgi(app, "POST", "/api/orders/%s/pay" % order_id, {}, cookie=buyer_cookie)
    assert pay["status"].startswith("200"), "模拟支付失败: %s" % pay["body"]

    after = _wsgi(app, "GET", "/student/orders", cookie=buyer_cookie)
    assert after["status"].startswith("200")
    assert "已支付" in after["body"], "支付后订单卡片状态应变为“已支付”"


def test_ac_m7_04_admin_disputes_page(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    seller_cookie = _cookie(app, "student1", "student1pass")
    buyer_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, seller_cookie, title="争议页测试商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 1100}, cookie=buyer_cookie)
    assert bid["status"].startswith("201"), "出价失败: %s" % bid["body"]
    scan = _wsgi(app, "POST", "/api/admin/auctions/scan", {}, cookie=admin_cookie)
    assert scan["status"].startswith("200"), "扫描失败: %s" % scan["body"]
    order = _wsgi(app, "POST", "/api/orders", {"itemId": item_id}, cookie=buyer_cookie)
    assert order["status"].startswith("201"), "下单失败: %s" % order["body"]
    order_id = str(_json(order)["id"])
    pay = _wsgi(app, "POST", "/api/orders/%s/pay" % order_id, {}, cookie=buyer_cookie)
    assert pay["status"].startswith("200"), "支付失败: %s" % pay["body"]
    dispute = _wsgi(app, "POST", "/api/orders/%s/disputes" % order_id,
                    {"reason": "商品与描述不符"}, cookie=buyer_cookie)
    assert dispute["status"].startswith("201"), "发起争议失败: %s" % dispute["body"]

    page = _wsgi(app, "GET", "/admin/disputes", cookie=admin_cookie)
    assert page["status"].startswith("200"), "争议处理页应可访问: %s" % page["status"]
    body = page["body"]
    assert "争议" in body, "争议处理页应展示争议列表"
    assert "商品与描述不符" in body or order_id in body, "列表应包含争议订单信息"
    for label in ("退款", "放款", "驳回"):
        assert label in body, "争议处理页应提供“%s”操作" % label
    assert "确认" in body, "争议裁决操作应在提交前确认"


def test_ac_m8_03_admin_stats_and_audits_pages(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    student_cookie = _cookie(app, "student1", "student1pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    _create_item(app, student_cookie, title="统计页测试商品")

    stats_page = _wsgi(app, "GET", "/admin/stats", cookie=admin_cookie)
    assert stats_page["status"].startswith("200"), "统计页应可访问: %s" % stats_page["status"]
    kpi_count = len(re.findall(r'class="[^"]*kpi[^"]*"', stats_page["body"]))
    assert kpi_count >= 5, "统计页应至少展示 5 个 KPI 卡片，实际 %d" % kpi_count

    audits_page = _wsgi(app, "GET", "/admin/audits", cookie=admin_cookie)
    assert audits_page["status"].startswith("200"), "审计页应可访问: %s" % audits_page["status"]
    body = audits_page["body"]
    assert "<table" in body, "审计页应包含表格"
    assert "<select" in body or "<input" in body, "审计页应包含筛选控件"

    audits_api = _wsgi(app, "GET", "/api/admin/audits", cookie=admin_cookie)
    assert audits_api["status"].startswith("200"), "审计接口失败: %s" % audits_api["body"]
    data = _json(audits_api)
    entries = data.get("audits", data.get("items", data if isinstance(data, list) else []))
    assert isinstance(entries, list)
    times = [e.get("createdAt") or e.get("time") or e.get("timestamp") for e in entries]
    times = [t for t in times if isinstance(t, str)]
    assert times == sorted(times, reverse=True), "审计记录应按时间倒序: %s" % times


# --------------------------------------------------------------------------
# 全局约束：APP_NOW 等于 endTime 时出价视为已结束（409）
# --------------------------------------------------------------------------
def test_global_app_now_equal_end_time_bid_returns_409(tmp_path):
    """设置 APP_NOW 等于商品 endTime 后出价必须返回 409。"""
    app = create_app(data_dir=str(tmp_path))
    seller_cookie = _cookie(app, "student1", "student1pass")
    bidder_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    # 用固定业务时间 T 作为 endTime，并把 APP_NOW 固定为 T
    fixed = datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    end_iso = fixed.isoformat().replace("+00:00", "Z")

    item = _create_item(app, seller_cookie, title="APP_NOW 边界竞价商品",
                        startPriceCents=1000, minIncrementCents=100,
                        endTime=end_iso)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    # 通过环境变量把业务时间固定到 endTime 时刻
    old = os.environ.get("APP_NOW")
    os.environ["APP_NOW"] = end_iso
    try:
        r = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                  {"amountCents": 1100}, cookie=bidder_cookie)
        assert _code(r) == 409, "APP_NOW 等于 endTime 时出价应 409: %s %s" % (
            r["status"], r["body"])
    finally:
        if old is None:
            os.environ.pop("APP_NOW", None)
        else:
            os.environ["APP_NOW"] = old


# --------------------------------------------------------------------------
# 全局约束：并发出价无 500 且数据文件不丢记录
# --------------------------------------------------------------------------
def test_global_concurrent_bids_no_500_and_no_lost_records(tmp_path):
    """并发出价：不得出现 500，且数据文件中出价记录数与成功响应数一致。"""
    import threading

    app = create_app(data_dir=str(tmp_path))
    seller_cookie = _cookie(app, "student1", "student1pass")
    admin_cookie = _cookie(app, "admin", "adminpass")
    bidders = [
        _cookie(app, "student2", "student2pass"),
        _cookie(app, "student3", "student3pass"),
    ]

    item = _create_item(app, seller_cookie, title="并发出价测试商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    before_bids = _table_len(_read_db(app), "bids")

    results: list[int] = []
    lock = threading.Lock()

    def worker(cookie: str, amount: int) -> None:
        resp = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                     {"amountCents": amount}, cookie=cookie)
        with lock:
            results.append(_code(resp))

    threads = [
        threading.Thread(target=worker, args=(bidders[i % len(bidders)], 1100 + i * 100))
        for i in range(6)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 6, "并发请求应全部返回: %s" % results
    assert all(code != 500 for code in results), "并发出价不得出现 500: %s" % results
    assert any(code == 201 for code in results), "并发出价应至少有一笔成功: %s" % results

    success = sum(1 for code in results if code == 201)
    after_bids = _table_len(_read_db(app), "bids")
    assert after_bids - before_bids == success, \
        "数据文件出价记录数应与成功响应数一致: %d -> %d, 成功 %d" % (
            before_bids, after_bids, success)


# --------------------------------------------------------------------------
# 全局约束：金额字段均为整数分
# --------------------------------------------------------------------------
def test_global_amounts_are_integer_cents(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    seller_cookie = _cookie(app, "student1", "student1pass")
    buyer_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, seller_cookie, title="金额整数校验商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 1100}, cookie=buyer_cookie)
    assert bid["status"].startswith("201"), "出价失败: %s" % bid["body"]
    bid_data = _json(bid)
    assert isinstance(bid_data["amountCents"], int), "出价金额应为整数分"

    scan = _wsgi(app, "POST", "/api/admin/auctions/scan", {}, cookie=admin_cookie)
    assert scan["status"].startswith("200"), "扫描失败: %s" % scan["body"]
    order = _wsgi(app, "POST", "/api/orders", {"itemId": item_id}, cookie=buyer_cookie)
    assert order["status"].startswith("201"), "下单失败: %s" % order["body"]
    order_data = _json(order)
    assert isinstance(order_data["amountCents"], int), "订单金额应为整数分"

    db = _read_db(app)
    for table in ("items", "bids", "orders"):
        rows = db.get(table)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            for key, value in row.items():
                if key.endswith("Cents"):
                    assert isinstance(value, int) and not isinstance(value, bool), \
                        "%s.%s 应为整数分，实际 %r" % (table, key, value)


# --------------------------------------------------------------------------
# 全局约束：页面刷新后当前价与 GET /api/items/{id} 一致
# --------------------------------------------------------------------------
def test_global_market_page_price_matches_api_after_bid(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    seller_cookie = _cookie(app, "student1", "student1pass")
    buyer_cookie = _cookie(app, "student2", "student2pass")
    admin_cookie = _cookie(app, "admin", "adminpass")

    item = _create_item(app, seller_cookie, title="刷新一致性测试商品",
                        startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _approve(app, admin_cookie, item_id)

    bid = _wsgi(app, "POST", "/api/items/%s/bids" % item_id,
                {"amountCents": 1300}, cookie=buyer_cookie)
    assert bid["status"].startswith("201"), "出价失败: %s" % bid["body"]

    detail = _json(_wsgi(app, "GET", "/api/items/%s" % item_id, cookie=buyer_cookie))
    current = detail.get("currentPriceCents")
    assert isinstance(current, int), "详情应返回整数 currentPriceCents: %s" % detail

    page = _wsgi(app, "GET", "/student/market", cookie=buyer_cookie)
    assert page["status"].startswith("200"), "集市页应可访问: %s" % page["status"]
    body = page["body"]
    assert "刷新一致性测试商品" in body, "集市页应展示该商品"
    expected = "¥%d" % (current // 100) if current % 100 == 0 else "¥%.2f" % (current / 100)
    assert expected in body or str(current) in body, \
        "集市页当前价应与接口一致（期望 %s）" % expected
    assert "localStorage" not in body, "前端不得使用 localStorage 伪造业务状态"


def test_student_end_to_end_flow(tmp_path):
    app = create_app(data_dir=str(tmp_path))
    sid, role = _login(app, "student1", "student1pass")
    assert role == "STUDENT"
    cookie = "session_id=" + sid

    r = _wsgi(app, "GET", "/student/market", cookie=cookie)
    assert r["status"].startswith("200")
    assert 'class="item-grid"' in r["body"]

    _create_item(app, cookie, title="集成测试二手教材")

    r = _wsgi(app, "GET", "/api/student/items", cookie=cookie)
    assert r["status"].startswith("200")
    assert "集成测试二手教材" in r["body"]


# ==========================================================================
# 真实服务端到端验收（按契约 runtime 启动 python -m src.app，端口 3000）
# 每个用例复制完整项目到独立临时工作区并启动独立服务进程，teardown 递归杀进程树。
# ==========================================================================
import shutil  # noqa: E402
import socket  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402

import pytest  # noqa: E402

SERVICE_HOST = "127.0.0.1"
SERVICE_PORT = 3000
SERVICE_BASE = "http://%s:%d" % (SERVICE_HOST, SERVICE_PORT)


def _copy_workspace(tmp_path) -> str:
    workdir = os.path.join(str(tmp_path), "workspace")
    os.makedirs(workdir, exist_ok=True)
    for name in ("src", "data", "static"):
        src_path = os.path.join(ROOT, name)
        if os.path.isdir(src_path):
            shutil.copytree(src_path, os.path.join(workdir, name))
    for name in ("start.sh", "requirements.txt"):
        src_path = os.path.join(ROOT, name)
        if os.path.isfile(src_path):
            shutil.copy2(src_path, os.path.join(workdir, name))
    return workdir


def _port_in_use(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def _wait_port_free(host: str, port: int, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _port_in_use(host, port):
            return
        time.sleep(0.2)
    raise AssertionError("端口 %d 在 %.0fs 内未释放" % (port, timeout))


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=False)
    else:
        try:
            os.killpg(os.getpgid(proc.pid), 15)
        except (ProcessLookupError, PermissionError):
            proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           check=False)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except (ProcessLookupError, PermissionError):
                proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁用自动跟随跳转，让测试能断言 301/302/303 与 Location 头。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


class _Service:
    def __init__(self, workdir: str, proc: subprocess.Popen):
        self.workdir = workdir
        self.proc = proc

    def request(self, method: str, path: str, body=None, cookie=None):
        data = None
        headers = {}
        if isinstance(body, (dict, list)):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(SERVICE_BASE + path, data=data,
                                     headers=headers, method=method)
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=15) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8"), dict(exc.headers)

    def json(self, method: str, path: str, body=None, cookie=None):
        status, text, _headers = self.request(method, path, body, cookie)
        try:
            return status, json.loads(text)
        except ValueError:
            return status, text

    def login(self, username: str, password: str) -> str:
        status, data = self.json("POST", "/api/auth/login",
                                 {"username": username, "password": password})
        assert status == 200, "登录失败 %s: %s" % (username, data)
        return "session_id=" + str(data["sessionId"])

    def db(self) -> dict:
        with open(os.path.join(self.workdir, "data", "db.json"),
                  "r", encoding="utf-8") as fh:
            return json.load(fh)


@pytest.fixture()
def service(tmp_path):
    _wait_port_free(SERVICE_HOST, SERVICE_PORT)
    workdir = _copy_workspace(tmp_path)
    env = dict(os.environ)
    env["PYTHONPATH"] = workdir
    env.pop("APP_NOW", None)
    kwargs = dict(cwd=workdir, env=env, stdout=subprocess.PIPE,
                  stderr=subprocess.STDOUT)
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen([sys.executable, "-m", "src.app"], **kwargs)
    svc = _Service(workdir, proc)
    try:
        deadline = time.time() + 30
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                out = proc.stdout.read().decode("utf-8", "replace") if proc.stdout else ""
                raise AssertionError("服务进程提前退出: %s" % out[-2000:])
            try:
                status, _text, _h = svc.request("GET", "/health")
                if status == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.25)
        assert ready, "服务未在 30s 内通过 /health 就绪探针"
        yield svc
    finally:
        _kill_process_tree(proc)
        _wait_port_free(SERVICE_HOST, SERVICE_PORT)


def _svc_item(svc: _Service, cookie: str, **overrides) -> dict:
    status, data = svc.json("POST", "/api/items", _item_payload(**overrides),
                            cookie=cookie)
    assert status == 201, "发布商品失败: %s %s" % (status, data)
    return data


def _svc_approve(svc: _Service, admin_cookie: str, item_id: str) -> None:
    status, data = svc.json("POST", "/api/admin/items/%s/approve" % item_id, {},
                            cookie=admin_cookie)
    assert status == 200, "审核通过失败: %s %s" % (status, data)


def test_service_health_and_unauth_contract(service):
    """AC-M1-01：真实服务下未登录接口 401、受保护页面跳转登录页。"""
    status, _text, _h = service.request("GET", "/health")
    assert status == 200, "就绪探针 /health 应 200"

    status, _body, _h = service.request("GET", "/api/me")
    assert status == 401, "未登录 GET /api/me 应 401，实际 %s" % status

    status, _body, headers = service.request("GET", "/student/market")
    assert status in (301, 302, 303), "未登录访问受保护页面应跳转: %s" % status
    assert headers.get("Location") == "/login", "应跳转到 /login: %s" % headers

    status, login_body, _h = service.request("GET", "/login")
    assert status == 200
    assert "登录" in login_body, "登录页应包含“登录”"


def test_service_role_landing_after_login(service):
    """AC-M1-02：真实服务下按会话角色跳转 / 并呈现不同导航。"""
    student_cookie = service.login("student1", "student1pass")
    admin_cookie = service.login("admin", "adminpass")

    status, _body, headers = service.request("GET", "/", cookie=student_cookie)
    assert status in (301, 302, 303), "学生访问 / 应跳转: %s" % status
    assert headers.get("Location") == "/student/market"

    status, market, _h = service.request("GET", "/student/market",
                                         cookie=student_cookie)
    assert status == 200
    assert "我的商品" in market and "我的订单" in market, "学生导航缺失"

    status, _body, headers = service.request("GET", "/", cookie=admin_cookie)
    assert status in (301, 302, 303), "管理员访问 / 应跳转: %s" % status
    assert headers.get("Location") == "/admin/review"

    status, review, _h = service.request("GET", "/admin/review", cookie=admin_cookie)
    assert status == 200
    for nav in ("审核队列", "拍卖管理", "争议处理", "统计与审计"):
        assert nav in review, "管理员导航缺少 %s" % nav
    assert "我要出价" not in review, "管理员页面不应出现“我要出价”"


def test_service_admin_cannot_trade_and_no_data_written(service):
    """AC-M1-03：真实服务下管理员越权调用均 403 且数据文件记录数不变。"""
    student_cookie = service.login("student1", "student1pass")
    other_cookie = service.login("student2", "student2pass")
    admin_cookie = service.login("admin", "adminpass")

    item = _svc_item(service, student_cookie, title="服务端管理员越权商品")
    item_id = str(item["id"])
    _svc_approve(service, admin_cookie, item_id)

    status, bid = service.json("POST", "/api/items/%s/bids" % item_id,
                               {"amountCents": 2100}, cookie=other_cookie)
    assert status == 201, "出价失败: %s %s" % (status, bid)

    status, scan = service.json("POST", "/api/admin/auctions/scan", {},
                                cookie=admin_cookie)
    assert status == 200, "扫描失败: %s %s" % (status, scan)

    status, order = service.json("POST", "/api/orders", {"itemId": item_id},
                                 cookie=other_cookie)
    assert status == 201, "下单失败: %s %s" % (status, order)
    order_id = str(order["id"])

    status, pay = service.json("POST", "/api/orders/%s/pay" % order_id, {},
                               cookie=other_cookie)
    assert status == 200, "支付失败: %s %s" % (status, pay)

    before = service.db()
    before_counts = {k: _table_len(before, k)
                     for k in ("bids", "orders", "reviews", "disputes")}

    checks = [
        ("POST", "/api/items/%s/bids" % item_id, {"amountCents": 9999}),
        ("POST", "/api/orders", {"itemId": item_id}),
        ("POST", "/api/orders/%s/pay" % order_id, {}),
        ("POST", "/api/orders/%s/reviews" % order_id,
         {"rating": 5, "content": "管理员越权评价"}),
        ("POST", "/api/orders/%s/disputes" % order_id, {"reason": "管理员越权争议"}),
    ]
    for method, path, payload in checks:
        status, data = service.json(method, path, payload, cookie=admin_cookie)
        assert status == 403, "管理员调用 %s 应 403，实际 %s: %s" % (path, status, data)

    after = service.db()
    after_counts = {k: _table_len(after, k)
                    for k in ("bids", "orders", "reviews", "disputes")}
    assert after_counts == before_counts, \
        "管理员越权调用不应产生数据: %s -> %s" % (before_counts, after_counts)


def test_service_full_auction_lifecycle(service):
    """端到端主流程：发布→审核→出价→扫描→下单→支付→评价→争议→裁决。"""
    seller_cookie = service.login("student1", "student1pass")
    buyer_cookie = service.login("student2", "student2pass")
    admin_cookie = service.login("admin", "adminpass")

    item = _svc_item(service, seller_cookie, title="服务端端到端商品",
                     startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    assert item["status"] == "PENDING"
    _svc_approve(service, admin_cookie, item_id)

    status, detail = service.json("GET", "/api/items/%s" % item_id,
                                  cookie=seller_cookie)
    assert status == 200 and detail["status"] == "BIDDING"

    status, bid = service.json("POST", "/api/items/%s/bids" % item_id,
                               {"amountCents": 1100}, cookie=buyer_cookie)
    assert status == 201, "出价失败: %s %s" % (status, bid)
    assert isinstance(bid["amountCents"], int)

    status, scan = service.json("POST", "/api/admin/auctions/scan", {},
                                cookie=admin_cookie)
    assert status == 200, "扫描失败: %s %s" % (status, scan)

    status, _nw = service.json("POST", "/api/orders", {"itemId": item_id},
                               cookie=seller_cookie)
    assert status == 403, "非中标者下单应 403，实际 %s" % status

    status, order = service.json("POST", "/api/orders", {"itemId": item_id},
                                 cookie=buyer_cookie)
    assert status == 201, "中标者下单失败: %s %s" % (status, order)
    order_id = str(order["id"])
    assert isinstance(order["amountCents"], int)

    status, pay = service.json("POST", "/api/orders/%s/pay" % order_id, {},
                               cookie=buyer_cookie)
    assert status == 200, "支付失败: %s %s" % (status, pay)

    status, _again = service.json("POST", "/api/orders/%s/pay" % order_id, {},
                                  cookie=buyer_cookie)
    assert status == 409, "重复付款应 409，实际 %s" % status

    status, review = service.json("POST", "/api/orders/%s/reviews" % order_id,
                                  {"rating": 5, "content": "交易顺利"},
                                  cookie=buyer_cookie)
    assert status == 201, "评价失败: %s %s" % (status, review)

    status, _dup = service.json("POST", "/api/orders/%s/reviews" % order_id,
                                {"rating": 4, "content": "重复评价"},
                                cookie=buyer_cookie)
    assert status == 409, "重复评价应 409，实际 %s" % status

    status, dispute = service.json("POST", "/api/orders/%s/disputes" % order_id,
                                   {"reason": "商品与描述不符"},
                                   cookie=buyer_cookie)
    assert status == 201, "发起争议失败: %s %s" % (status, dispute)
    dispute_id = str(dispute["id"])

    status, resolve = service.json("POST",
                                   "/api/admin/disputes/%s/resolve" % dispute_id,
                                   {"decision": "REFUND", "note": "同意退款"},
                                   cookie=admin_cookie)
    assert status == 200, "裁决失败: %s %s" % (status, resolve)

    status, _dup_resolve = service.json(
        "POST", "/api/admin/disputes/%s/resolve" % dispute_id,
        {"decision": "REFUND", "note": "重复裁决"}, cookie=admin_cookie)
    assert status == 409, "重复裁决应 409，实际 %s" % status

    status, stats = service.json("GET", "/api/admin/stats", cookie=admin_cookie)
    assert status == 200, "统计接口失败: %s %s" % (status, stats)
    for field in ("activeAuctionCount", "itemStatusDistribution",
                  "openDisputeCount", "orderStatusDistribution", "userCount"):
        assert field in stats, "统计响应缺少字段 %s" % field

    status, audits = service.json("GET", "/api/admin/audits", cookie=admin_cookie)
    assert status == 200, "审计接口失败: %s %s" % (status, audits)


def test_service_concurrent_bids_no_500_no_lost_records(service):
    """全局约束：真实服务并发出价无 500，数据文件记录数与成功响应数一致。"""
    import threading

    seller_cookie = service.login("student1", "student1pass")
    admin_cookie = service.login("admin", "adminpass")
    bidders = [service.login("student2", "student2pass"),
               service.login("student3", "student3pass")]

    item = _svc_item(service, seller_cookie, title="服务端并发出价商品",
                     startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _svc_approve(service, admin_cookie, item_id)

    before_bids = _table_len(service.db(), "bids")
    results: list[int] = []
    lock = threading.Lock()

    def worker(cookie: str, amount: int) -> None:
        status, _data = service.json("POST", "/api/items/%s/bids" % item_id,
                                     {"amountCents": amount}, cookie=cookie)
        with lock:
            results.append(status)

    threads = [threading.Thread(target=worker,
                                args=(bidders[i % len(bidders)], 1100 + i * 100))
               for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 6, "并发请求应全部返回: %s" % results
    assert all(code != 500 for code in results), "并发出价不得出现 500: %s" % results
    assert any(code == 201 for code in results), "并发出价应至少一笔成功: %s" % results

    success = sum(1 for code in results if code == 201)
    after_bids = _table_len(service.db(), "bids")
    assert after_bids - before_bids == success, \
        "数据文件出价记录数应与成功响应数一致: %d -> %d, 成功 %d" % (
            before_bids, after_bids, success)


def test_service_market_page_price_matches_api(service):
    """全局约束：页面刷新后当前价与 GET /api/items/{id} 一致，且不用 localStorage。"""
    seller_cookie = service.login("student1", "student1pass")
    buyer_cookie = service.login("student2", "student2pass")
    admin_cookie = service.login("admin", "adminpass")

    item = _svc_item(service, seller_cookie, title="服务端刷新一致性商品",
                     startPriceCents=1000, minIncrementCents=100)
    item_id = str(item["id"])
    _svc_approve(service, admin_cookie, item_id)

    status, bid = service.json("POST", "/api/items/%s/bids" % item_id,
                               {"amountCents": 1300}, cookie=buyer_cookie)
    assert status == 201, "出价失败: %s %s" % (status, bid)

    status, detail = service.json("GET", "/api/items/%s" % item_id,
                                  cookie=buyer_cookie)
    assert status == 200
    current = detail.get("currentPriceCents")
    assert isinstance(current, int), "详情应返回整数 currentPriceCents: %s" % detail

    status, body, _h = service.request("GET", "/student/market", cookie=buyer_cookie)
    assert status == 200, "集市页应可访问: %s" % status
    assert "服务端刷新一致性商品" in body, "集市页应展示该商品"
    expected = "¥%d" % (current // 100) if current % 100 == 0 else "¥%.2f" % (current / 100)
    assert expected in body or str(current) in body, \
        "集市页当前价应与接口一致（期望 %s）" % expected
    assert "localStorage" not in body, "前端不得使用 localStorage 伪造业务状态"
