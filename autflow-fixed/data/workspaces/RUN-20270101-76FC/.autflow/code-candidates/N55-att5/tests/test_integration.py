"""端到端集成 / 整体验收测试。

隔离策略（强制）：
  * 每个用例把完整项目（src + data + static + start.sh）复制到 ``tmp_path`` 下的
    独立工作区，并以该工作区为 cwd 启动真实服务进程 ``python -m src.app``；
  * 通过 HOST / PORT / APP_DATA_DIR / APP_NOW 控制运行期行为，绝不写原项目 data/；
  * 每个用例独立的临时端口与进程，teardown 跨平台杀掉整个进程树并等待端口释放。

只覆盖验收条款声明的状态码、响应字段与行为。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

ADMIN_USERNAME = "platform_admin"
ADMIN_PASSWORD = "Passw0rd!"
USER_PASSWORD = "Passw0rd!"
SESSION_COOKIE = "session_id"

#: 固定业务时间：2025-01-06 是周一 09:00 UTC（工作日 09:00-18:00 内）
APP_NOW = "2025-01-06T09:00:00Z"
EXPECTED_P1_FIRST_RESPONSE = "2025-01-06T09:30:00Z"
EXPECTED_P1_RESOLUTION = "2025-01-06T13:00:00Z"

FORBIDDEN_CONNECTION_STRINGS = ("mongodb://", "mysql://", "postgres://", "redis://")


# ---------------------------------------------------------------------------
# HTTP client (标准库, 不自动跟随重定向, 手工维护 session_id Cookie)
# ---------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


class Response:
    def __init__(self, status: int, headers: dict, text: str, set_cookies: list[str]):
        self.status = status
        self.headers = headers
        self.text = text
        self.set_cookies = set_cookies

    @property
    def json(self):
        return json.loads(self.text)

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")

    def error_code(self):
        try:
            payload = self.json
        except Exception:
            return None
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                return err.get("code")
        return None


class Api:
    """带独立 Cookie 的会话客户端。"""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.cookie: str | None = None

    def request(self, method: str, path: str, body=None) -> Response:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.cookie:
            headers["Cookie"] = f"{SESSION_COOKIE}={self.cookie}"
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method.upper()
        )
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(req, timeout=20) as resp:
                status = resp.status
                raw_headers = resp.headers
                text = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:  # 3xx / 4xx / 5xx 都不会被跟随
            status = exc.code
            raw_headers = exc.headers
            text = exc.read().decode("utf-8", "replace")
        set_cookies = raw_headers.get_all("Set-Cookie") or []
        for raw in set_cookies:
            pair = raw.split(";", 1)[0].strip()
            if pair.startswith(SESSION_COOKIE + "="):
                value = pair.split("=", 1)[1].strip()
                if value:
                    self.cookie = value
        flat = {str(k).lower(): str(v) for k, v in raw_headers.items()}
        return Response(status, flat, text, list(set_cookies))

    def get(self, path: str) -> Response:
        return self.request("GET", path)

    def post(self, path: str, body=None) -> Response:
        return self.request("POST", path, {} if body is None else body)


# ---------------------------------------------------------------------------
# 服务进程管理
# ---------------------------------------------------------------------------

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


class Service:
    def __init__(self, workspace: Path, port: int, proc: subprocess.Popen, log_path: Path):
        self.workspace = workspace
        self.port = port
        self.proc = proc
        self.log_path = log_path

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def client(self) -> Api:
        return Api(self.base_url)

    def log_tail(self, limit: int = 4000) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")[-limit:]
        except OSError:
            return "<no log>"

    def stop(self) -> None:
        proc = self.proc
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True, check=False,
                )
            else:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except (OSError, ProcessLookupError):
                    proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True, check=False,
                    )
                else:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except (OSError, ProcessLookupError):
                        proc.kill()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
        deadline = time.time() + 15
        while time.time() < deadline and _port_in_use(self.port):
            time.sleep(0.2)


def _start_service(tmp_path: Path) -> Service:
    workspace = tmp_path / "workspace"
    shutil.copytree(
        ROOT,
        workspace,
        ignore=shutil.ignore_patterns(
            ".venv", "venv", ".git", "__pycache__", "*.pyc", ".pytest_cache",
            "tests", "docs",
        ),
    )
    port = _free_port()
    env = dict(os.environ)
    env["HOST"] = "127.0.0.1"
    env["PORT"] = str(port)
    env["APP_HOST"] = "127.0.0.1"
    env["APP_PORT"] = str(port)
    env["APP_DATA_DIR"] = str(workspace / "data")
    env["APP_NOW"] = APP_NOW
    env["APP_QUIET_LOGS"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    # 只从临时工作区导入源码，绝不让实现回落到原项目目录
    env["PYTHONPATH"] = str(workspace) if os.name == "nt" else ""
    env.pop("DATA_DIR", None)

    log_path = tmp_path / "server.log"
    log_file = open(log_path, "wb")
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        [sys.executable, "-m", "src.app"],
        cwd=str(workspace),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=(os.name != "nt"),
        creationflags=creationflags,
    )
    service = Service(workspace, port, proc, log_path)

    deadline = time.time() + 45
    healthy = False
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        if _port_in_use(port):
            try:
                with urllib.request.urlopen(f"{service.base_url}/health", timeout=2) as resp:
                    if 200 <= resp.status < 300:
                        healthy = True
                        break
            except Exception:
                pass
        time.sleep(0.25)
    if not healthy:
        tail = service.log_tail()
        service.stop()
        log_file.close()
        pytest.fail(f"服务未能在 {service.base_url} 就绪（/health）。日志尾部:\n{tail}")
    log_file.close()
    return service


@pytest.fixture()
def service(tmp_path):
    svc = _start_service(tmp_path)
    try:
        yield svc
    finally:
        svc.stop()


# ---------------------------------------------------------------------------
# 业务辅助
# ---------------------------------------------------------------------------

def _first_str(payload, keys) -> str | None:
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
        for nested in ("tenant", "user", "actor", "item", "data", "ticket"):
            sub = payload.get(nested)
            found = _first_str(sub, keys)
            if found:
                return found
    return None


def login(base_url: str, tenant_id, username: str, password: str = USER_PASSWORD):
    api = Api(base_url)
    body = {"username": username, "password": password}
    if tenant_id is not None:
        body["tenant_id"] = tenant_id
    resp = api.post("/api/auth/login", body)
    return api, resp


def platform_session(service: Service) -> Api:
    """平台管理员会话（租户作用域为空）。"""
    last = None
    for body in (
        {"tenant_id": "", "username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        {"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        {"tenant_id": None, "username": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
    ):
        api = Api(service.base_url)
        resp = api.post("/api/auth/login", body)
        if resp.status == 200:
            return api
        last = resp
    pytest.fail(f"平台管理员登录失败: {last.status} {last.text[:500]}")


def create_tenant(platform: Api, tenant_id: str, name: str) -> str:
    last = None
    for body in (
        {"id": tenant_id, "name": name},
        {"tenant_id": tenant_id, "name": name},
        {"name": name},
    ):
        resp = platform.post("/api/tenants", body)
        if resp.status == 201:
            resolved = _first_str(resp.json, ("id", "tenant_id"))
            assert resolved, f"创建租户响应缺少 id: {resp.text[:500]}"
            return resolved
        last = resp
    pytest.fail(f"创建租户 {tenant_id} 失败: {last.status} {last.text[:500]}")


def create_user(platform: Api, tenant_id: str, username: str, role: str):
    resp = platform.post(
        f"/api/tenants/{tenant_id}/users",
        {"username": username, "password": USER_PASSWORD, "role": role},
    )
    assert resp.status == 201, f"创建用户 {username} 失败: {resp.status} {resp.text[:500]}"
    return resp.json


def actor_id(api: Api) -> str:
    resp = api.get("/api/auth/me")
    assert resp.status == 200, f"GET /api/auth/me 失败: {resp.status} {resp.text[:500]}"
    value = _first_str(resp.json, ("id", "user_id"))
    assert value, f"/api/auth/me 响应缺少用户 id: {resp.text[:500]}"
    return value


def ticket_of(payload):
    if isinstance(payload, dict) and isinstance(payload.get("ticket"), dict):
        return payload["ticket"]
    return payload


def create_ticket(api: Api, title: str, description: str = "无法打印", priority: str = "P1"):
    resp = api.post(
        "/api/tickets",
        {"title": title, "description": description, "priority": priority},
    )
    assert resp.status == 201, f"创建工单失败: {resp.status} {resp.text[:500]}"
    ticket = ticket_of(resp.json)
    assert isinstance(ticket, dict), f"创建工单响应不是工单对象: {resp.text[:500]}"
    assert ticket.get("id"), f"创建工单响应缺少 id: {resp.text[:500]}"
    return ticket


def get_ticket(api: Api, ticket_id: str):
    resp = api.get(f"/api/tickets/{ticket_id}")
    assert resp.status == 200, f"GET 工单 {ticket_id} 失败: {resp.status} {resp.text[:500]}"
    ticket = ticket_of(resp.json)
    assert isinstance(ticket, dict), f"工单详情不是对象: {resp.text[:500]}"
    return ticket


def assign_ticket(admin: Api, ticket_id: str, assignee_id: str):
    last = None
    for body in (
        {"assignee_id": assignee_id},
        {"agent_id": assignee_id},
        {"assignee_id": assignee_id, "agent_id": assignee_id},
    ):
        resp = admin.post(f"/api/tickets/{ticket_id}/assign", body)
        if resp.status == 200:
            return resp
        last = resp
    pytest.fail(f"指派工单 {ticket_id} 失败: {last.status} {last.text[:500]}")


def add_comment(api: Api, ticket_id: str, body: str, visibility: str = "public"):
    resp = api.post(
        f"/api/tickets/{ticket_id}/comments",
        {"body": body, "visibility": visibility},
    )
    return resp


def list_tickets(api: Api, query: str = ""):
    suffix = f"?{query}" if query else ""
    resp = api.get(f"/api/tickets{suffix}")
    assert resp.status == 200, f"GET /api/tickets{query} 失败: {resp.status} {resp.text[:500]}"
    payload = resp.json
    items = payload.get("items") if isinstance(payload, dict) else None
    assert isinstance(items, list), f"工单列表缺少 items: {resp.text[:500]}"
    return payload


def bootstrap_tenant(service: Service, tenant_id: str, name: str, users):
    """创建租户与账号，返回 (platform_api, {username: 登录后的 Api})。"""
    platform = platform_session(service)
    resolved = create_tenant(platform, tenant_id, name)
    sessions = {}
    for username, role in users:
        create_user(platform, resolved, username, role)
        api, resp = login(service.base_url, resolved, username)
        assert resp.status == 200, f"{username} 登录失败: {resp.status} {resp.text[:500]}"
        sessions[username] = api
    return platform, resolved, sessions


# ---------------------------------------------------------------------------
# 1. 健康检查 / 未登录 401 / JSON 协议 / 页面 302（AC-M1-02, AC-APP-C01, AC-APP-C11）
# ---------------------------------------------------------------------------

def test_health_unauth_json_and_page_redirect(service):
    anon = service.client()

    health = anon.get("/health")
    assert 200 <= health.status < 300, f"/health 未就绪: {health.status} {health.text[:300]}"

    for path in ("/api/tickets", "/api/auth/me"):
        resp = anon.get(path)
        assert resp.status == 401, f"{path} 未登录应返回 401，实际 {resp.status} {resp.text[:300]}"
        assert "application/json" in resp.content_type, f"{path} Content-Type={resp.content_type!r}"
        assert resp.error_code() == "UNAUTHENTICATED", f"{path} error.code={resp.error_code()!r}"

    page = anon.get("/app/employee")
    assert page.status == 302, f"未登录访问 /app/employee 应 302，实际 {page.status}"
    location = page.headers.get("location", "")
    assert location, "302 响应缺少 Location 跳转目标"


# ---------------------------------------------------------------------------
# 2. 同一用户名可在不同租户下独立登录（AC-M1-01）
# ---------------------------------------------------------------------------

def test_same_username_in_two_tenants(service):
    platform = platform_session(service)
    tenant_a = create_tenant(platform, "tenant-a", "Tenant A")
    tenant_b = create_tenant(platform, "tenant-b", "Tenant B")
    assert tenant_a != tenant_b, "两个租户 id 必须不同"

    for tid in (tenant_a, tenant_b):
        create_user(platform, tid, "alice", "employee")

    alice_a, resp_a = login(service.base_url, tenant_a, "alice")
    assert resp_a.status == 200, f"tenant-a alice 登录失败: {resp_a.status} {resp_a.text[:300]}"
    assert "tenant_id" in resp_a.json, f"登录响应缺少 tenant_id: {resp_a.text[:300]}"
    alice_b, resp_b = login(service.base_url, tenant_b, "alice")
    assert resp_b.status == 200, f"tenant-b alice 登录失败: {resp_b.status} {resp_b.text[:300]}"
    assert "tenant_id" in resp_b.json, f"登录响应缺少 tenant_id: {resp_b.text[:300]}"

    me_a = alice_a.get("/api/auth/me")
    me_b = alice_b.get("/api/auth/me")
    assert me_a.status == 200 and me_b.status == 200, f"/api/auth/me 失败: {me_a.status}/{me_b.status}"
    tid_a = _first_str(me_a.json, ("tenant_id",))
    tid_b = _first_str(me_b.json, ("tenant_id",))
    assert tid_a == tenant_a, f"alice(a) tenant_id={tid_a!r} 应为 {tenant_a!r}"
    assert tid_b == tenant_b, f"alice(b) tenant_id={tid_b!r} 应为 {tenant_b!r}"
    assert tid_a != tid_b


# ---------------------------------------------------------------------------
# 3. 跨租户 404 不泄露存在性 + 平台管理员 403 + 同租户员工互不可见
#    （AC-M1-03, AC-M6-03, AC-M6-04, AC-APP-C01 的 404 NOT_FOUND）
# ---------------------------------------------------------------------------

def test_cross_tenant_and_role_isolation(service):
    platform = platform_session(service)
    tenants = {}
    for tid, name in (("tenant-a", "Tenant A"), ("tenant-b", "Tenant B")):
        resolved = create_tenant(platform, tid, name)
        create_user(platform, resolved, "emp1", "employee")
        create_user(platform, resolved, "emp2", "employee")
        create_user(platform, resolved, "agent1", "agent")
        create_user(platform, resolved, "admin1", "tenant_admin")
        tenants[tid] = resolved

    emp_b, resp = login(service.base_url, tenants["tenant-b"], "emp1")
    assert resp.status == 200, resp.text[:300]
    ticket = create_ticket(emp_b, "tenant-b-secret", "tenant-b-description", "P2")
    ticket_id = ticket["id"]

    agent_a, resp = login(service.base_url, tenants["tenant-a"], "agent1")
    assert resp.status == 200, resp.text[:300]

    leak = agent_a.get(f"/api/tickets/{ticket_id}")
    assert leak.status == 404, f"跨租户读取应 404，实际 {leak.status} {leak.text[:400]}"
    assert leak.error_code() == "NOT_FOUND", f"跨租户 404 error.code={leak.error_code()!r}"
    assert "tenant-b-secret" not in leak.text
    assert "tenant-b-description" not in leak.text

    listing = list_tickets(agent_a, "page=1&page_size=100")
    assert all(item.get("id") != ticket_id for item in listing["items"]), "跨租户列表泄露了工单"

    # 平台管理员不能读取租户工单正文
    peek = platform.get(f"/api/tickets/{ticket_id}")
    assert peek.status == 403, f"平台管理员读取租户工单应 403，实际 {peek.status} {peek.text[:400]}"
    assert peek.error_code() == "FORBIDDEN", f"error.code={peek.error_code()!r}"
    assert "tenant-b-secret" not in peek.text

    # 同租户其他员工看不到别人的工单
    emp2_b, resp = login(service.base_url, tenants["tenant-b"], "emp2")
    assert resp.status == 200, resp.text[:300]
    other = emp2_b.get(f"/api/tickets/{ticket_id}")
    assert other.status == 404, f"员工越权读取应 404，实际 {other.status} {other.text[:400]}"
    assert "tenant-b-secret" not in other.text

    # 不存在的工单返回 404 NOT_FOUND（JSON 错误外壳）
    missing_id = str(uuid.uuid4())
    missing = platform.get(f"/api/tickets/{missing_id}")
    assert missing.status in (403, 404), f"不存在的工单应 404/403，实际 {missing.status}"
    assert isinstance(missing.json, dict) and missing.json.get("error", {}).get("code")


# ---------------------------------------------------------------------------
# 4. 员工创建工单：201 + 状态 new + APP_NOW 驱动的 SLA 期限（AC-M2-01, 全局约束 2）
# ---------------------------------------------------------------------------

def test_ticket_creation_deadlines_follow_app_now(service):
    _, tenant, sessions = bootstrap_tenant(
        service, "tenant-sla", "Tenant SLA",
        [("emp1", "employee"), ("admin1", "tenant_admin")],
    )
    emp = sessions["emp1"]

    ticket = create_ticket(emp, "printer-down", "无法打印", "P1")

    assert ticket.get("status") == "new", f"新建工单 status={ticket.get('status')!r}"
    first = ticket.get("first_response_due_at")
    resolution = ticket.get("resolution_due_at")
    assert isinstance(first, str) and first.endswith("Z"), f"first_response_due_at={first!r}"
    assert isinstance(resolution, str) and resolution.endswith("Z"), f"resolution_due_at={resolution!r}"
    assert first == EXPECTED_P1_FIRST_RESPONSE, f"P1 首次响应期限应为 {EXPECTED_P1_FIRST_RESPONSE}，实际 {first!r}"
    assert resolution == EXPECTED_P1_RESOLUTION, f"P1 解决期限应为 {EXPECTED_P1_RESOLUTION}，实际 {resolution!r}"
    version = ticket.get("version")
    assert isinstance(version, int) and version >= 1, f"version={version!r}"

    # 详情接口返回同一份期限数据
    detail = get_ticket(emp, ticket["id"])
    assert detail.get("status") == "new"
    assert detail.get("first_response_due_at") == EXPECTED_P1_FIRST_RESPONSE
    assert detail.get("resolution_due_at") == EXPECTED_P1_RESOLUTION
    assert detail.get("created_by"), "工单缺少 created_by 字段"
    assert tenant


# ---------------------------------------------------------------------------
# 5. 优先级默认时长可查询（AC-M2-02）
# ---------------------------------------------------------------------------

def test_sla_policies_defaults(service):
    _, _, sessions = bootstrap_tenant(
        service, "tenant-policy", "Tenant Policy", [("admin1", "tenant_admin")],
    )
    admin = sessions["admin1"]

    resp = admin.get("/api/sla-policies")
    assert resp.status == 200, f"GET /api/sla-policies 失败: {resp.status} {resp.text[:400]}"
    payload = resp.json
    items = payload.get("items") if isinstance(payload, dict) else None
    assert items is not None, f"SLA 策略响应缺少 items: {resp.text[:400]}"

    if isinstance(items, dict):
        by_priority = dict(items)
    else:
        by_priority = {
            item.get("priority"): item
            for item in items
            if isinstance(item, dict) and item.get("priority")
        }

    assert "P1" in by_priority, f"缺少 P1 策略: {sorted(by_priority)}"
    p1 = by_priority["P1"]
    assert p1.get("first_response_minutes") == 30, f"P1 first_response_minutes={p1.get('first_response_minutes')!r}"
    assert p1.get("resolution_minutes") == 240, f"P1 resolution_minutes={p1.get('resolution_minutes')!r}"
    for priority in ("P2", "P3", "P4"):
        assert priority in by_priority, f"缺少 {priority} 策略: {sorted(by_priority)}"
        policy = by_priority[priority]
        assert isinstance(policy.get("first_response_minutes"), int), f"{priority} first_response_minutes 非整数"
        assert isinstance(policy.get("resolution_minutes"), int), f"{priority} resolution_minutes 非整数"


# ---------------------------------------------------------------------------
# 6. 完整合法流转 new→open→pending→open→resolved→closed→open
#    （AC-M3 流转 + 全局约束 状态枚举）
# ---------------------------------------------------------------------------

def test_full_legal_transition_flow(service):
    _, _, sessions = bootstrap_tenant(
        service, "tenant-flow", "Tenant Flow",
        [("emp1", "employee"), ("agent1", "agent"), ("admin1", "tenant_admin")],
    )
    emp, agent, admin = sessions["emp1"], sessions["agent1"], sessions["admin1"]
    agent_user_id = actor_id(agent)

    ticket = create_ticket(emp, "打印机故障", "无法打印", "P1")
    ticket_id = ticket["id"]
    assert ticket.get("status") == "new"

    step = assign_ticket(admin, ticket_id, agent_user_id)
    assert step.status == 200
    assert get_ticket(admin, ticket_id).get("status") == "open", "指派后应变为 open"

    suspend = agent.post(f"/api/tickets/{ticket_id}/suspend", {})
    assert suspend.status == 200, f"suspend 失败: {suspend.status} {suspend.text[:400]}"
    assert get_ticket(admin, ticket_id).get("status") == "pending", "挂起后应变为 pending"

    resume = agent.post(f"/api/tickets/{ticket_id}/resume", {})
    assert resume.status == 200, f"resume 失败: {resume.status} {resume.text[:400]}"
    assert get_ticket(admin, ticket_id).get("status") == "open", "恢复后应变为 open"

    resolve = agent.post(
        f"/api/tickets/{ticket_id}/resolve", {"resolution_note": "已更换硒鼓"}
    )
    assert resolve.status == 200, f"resolve 失败: {resolve.status} {resolve.text[:400]}"
    assert get_ticket(admin, ticket_id).get("status") == "resolved", "解决后应变为 resolved"

    close = admin.post(f"/api/tickets/{ticket_id}/close", {})
    assert close.status == 200, f"close 失败: {close.status} {close.text[:400]}"
    assert get_ticket(admin, ticket_id).get("status") == "closed", "关闭后应变为 closed"

    reopen = admin.post(f"/api/tickets/{ticket_id}/reopen", {})
    assert reopen.status == 200, f"reopen 失败: {reopen.status} {reopen.text[:400]}"
    assert get_ticket(admin, ticket_id).get("status") == "open", "重开后应变为 open"


# ---------------------------------------------------------------------------
# 7. 不合法流转 409 INVALID_TRANSITION（AC-M3-03）
# ---------------------------------------------------------------------------

def test_invalid_transitions_return_409(service):
    _, _, sessions = bootstrap_tenant(
        service, "tenant-guard", "Tenant Guard",
        [("emp1", "employee"), ("admin1", "tenant_admin")],
    )
    emp, admin = sessions["emp1"], sessions["admin1"]

    ticket = create_ticket(emp, "new-ticket-guard", "说明", "P3")
    ticket_id = ticket["id"]
    assert ticket.get("status") == "new"

    resolve = admin.post(f"/api/tickets/{ticket_id}/resolve", {"resolution_note": "test"})
    assert resolve.status == 409, f"new 工单直接 resolve 应 409，实际 {resolve.status} {resolve.text[:400]}"
    assert resolve.error_code() == "INVALID_TRANSITION", f"error.code={resolve.error_code()!r}"

    close = admin.post(f"/api/tickets/{ticket_id}/close", {})
    assert close.status == 409, f"new 工单直接 close 应 409，实际 {close.status} {close.text[:400]}"
    assert close.error_code() == "INVALID_TRANSITION", f"error.code={close.error_code()!r}"

    assert get_ticket(admin, ticket_id).get("status") == "new", "非法流转不得改变状态"


# ---------------------------------------------------------------------------
# 8. 解决缺少说明 400 VALIDATION_ERROR（AC-M3-04）
# ---------------------------------------------------------------------------

def test_resolve_without_resolution_note_is_400(service):
    _, _, sessions = bootstrap_tenant(
        service, "tenant-note", "Tenant Note",
        [("emp1", "employee"), ("agent1", "agent"), ("admin1", "tenant_admin")],
    )
    emp, agent, admin = sessions["emp1"], sessions["agent1"], sessions["admin1"]

    ticket = create_ticket(emp, "missing-note", "说明", "P2")
    ticket_id = ticket["id"]

    assign_ticket(admin, ticket_id, actor_id(agent))
    assert get_ticket(admin, ticket_id).get("status") == "open", "指派后应变为 open"

    comment = add_comment(agent, ticket_id, "已开始处理", "public")
    assert comment.status == 201, f"坐席评论失败: {comment.status} {comment.text[:400]}"
    assert get_ticket(admin, ticket_id).get("status") == "open"

    resolve = agent.post(f"/api/tickets/{ticket_id}/resolve", {})
    assert resolve.status == 400, f"缺少解决说明应 400，实际 {resolve.status} {resolve.text[:400]}"
    assert resolve.error_code() == "VALIDATION_ERROR", f"error.code={resolve.error_code()!r}"


# ---------------------------------------------------------------------------
# 9. 浏览器角色工作台隔离（AC-M8-01~04, AC-APP-C11）
# ---------------------------------------------------------------------------

def test_role_workbench_pages(service):
    platform = platform_session(service)
    tenant = create_tenant(platform, "tenant-ui", "Tenant UI")
    for username, role in (
        ("emp1", "employee"), ("agent1", "agent"), ("admin1", "tenant_admin"),
    ):
        create_user(platform, tenant, username, role)

    expectations = [
        ("emp1", "/app/employee", ["我的工单", "新建工单"], ["统计", "审计", "待处理队列", "租户管理"]),
        ("agent1", "/app/agent", ["待处理队列", "我负责的工单"], ["租户管理", "全局配置", "审计"]),
        ("admin1", "/app/tenant-admin", ["本租户工单", "成员", "SLA 策略", "统计", "审计"], ["平台账号"]),
    ]
    for username, path, must_have, must_not_have in expectations:
        api, resp = login(service.base_url, tenant, username)
        assert resp.status == 200, resp.text[:300]
        page = api.get(path)
        assert page.status == 200, f"{username} 访问 {path} 应 200，实际 {page.status}"
        for text in must_have:
            assert text in page.text, f"{path} 缺少必需内容 {text!r}"
        for text in must_not_have:
            assert text not in page.text, f"{path} 不应出现 {text!r}"

    platform_page = platform.get("/app/platform-admin")
    assert platform_page.status == 200, f"平台管理员工作台应 200，实际 {platform_page.status}"
    for text in ("租户管理", "平台账号", "全局配置"):
        assert text in platform_page.text, f"/app/platform-admin 缺少必需内容 {text!r}"
    assert "待处理队列" not in platform_page.text, "/app/platform-admin 不应出现 待处理队列"


# ---------------------------------------------------------------------------
# 10. 数据持久化到本地 data/ 且无外部服务连接串（全局约束 3）
# ---------------------------------------------------------------------------

def test_data_persisted_to_local_json(service):
    _, _, sessions = bootstrap_tenant(
        service, "tenant-data", "Tenant Data", [("emp1", "employee")],
    )
    emp = sessions["emp1"]
    ticket = create_ticket(emp, "persist-me", "写入 data/tickets.json", "P4")

    tickets_path = service.workspace / "data" / "tickets.json"
    assert tickets_path.exists(), "data/tickets.json 未生成"
    payload = json.loads(tickets_path.read_text(encoding="utf-8"))
    assert isinstance(payload, list), "data/tickets.json 应为工单对象数组"
    ids = [item.get("id") for item in payload if isinstance(item, dict)]
    assert ticket["id"] in ids, "新建工单未写入 data/tickets.json"
    record = next(item for item in payload if isinstance(item, dict) and item.get("id") == ticket["id"])
    assert record.get("created_by"), "工单记录缺少 shared field created_by"
    for legacy in ("requester_id", "reporter_id", "creator_id"):
        assert legacy not in record, f"工单记录不应使用 legacy 字段 {legacy}"

    # 原始项目 data/ 不应被污染
    root_tickets = ROOT / "data" / "tickets.json"
    if root_tickets.exists():
        root_payload = json.loads(root_tickets.read_text(encoding="utf-8"))
        root_ids = [item.get("id") for item in root_payload if isinstance(item, dict)]
        assert ticket["id"] not in root_ids, "集成测试写入了原项目 data/ 目录"

    # 运行期不连接外部数据库：配置/依赖文件中无连接串
    candidates = [
        service.workspace / "requirements.txt",
        service.workspace / "start.sh",
    ]
    for pattern in ("*.toml", "*.cfg", "*.ini", "*.yaml", "*.yml", "*.env"):
        candidates.extend(sorted(service.workspace.glob(pattern)))
    for path in candidates:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for needle in FORBIDDEN_CONNECTION_STRINGS:
            assert needle not in text, f"{path.name} 中出现外部连接串 {needle}"


# ---------------------------------------------------------------------------
# 11. 并发创建不丢单 + 原子写入（AC-M9-01, 全局约束 4）
# ---------------------------------------------------------------------------

def test_concurrent_ticket_creation(service):
    _, _, sessions = bootstrap_tenant(
        service, "tenant-conc", "Tenant Conc", [("emp1", "employee")],
    )
    emp = sessions["emp1"]

    before = list_tickets(emp, "page=1&page_size=100")
    baseline = len(before["items"])

    cookie = emp.cookie
    results = []

    def worker(index: int) -> int:
        api = Api(service.base_url)
        api.cookie = cookie
        resp = api.post(
            "/api/tickets",
            {"title": f"concurrent-{index}", "description": "并发创建", "priority": "P3"},
        )
        return resp.status

    import threading

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    lock = threading.Lock()

    def runner(index: int) -> None:
        status = worker(index)
        with lock:
            results.append(status)

    threads = [threading.Thread(target=runner, args=(i,)) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert len(results) == 10, f"并发请求未全部返回: {len(results)}"
    assert all(status == 201 for status in results), f"并发创建存在非 201: {results}"

    after = list_tickets(emp, "page=1&page_size=100")
    assert len(after["items"]) == baseline + 10, (
        f"并发创建丢失工单: before={baseline} after={len(after['items'])}"
    )

    tickets_path = service.workspace / "data" / "tickets.json"
    payload = json.loads(tickets_path.read_text(encoding="utf-8"))
    assert isinstance(payload, list), "并发写入后 data/tickets.json 不是合法数组（可能存在半写）"
