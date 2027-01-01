"""Independent HTTP acceptance for the original 30 module scenarios and globals."""
import concurrent.futures
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

NOW = "2025-01-06T09:00:00Z"
PASSWORD = "Passw0rd!"
ROOT = Path(__file__).resolve().parents[1]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Application:
    def __init__(self, directory):
        self.directory = directory
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.proc = None
        self.start(NOW)

    def start(self, now):
        self.stop()
        env = os.environ.copy()
        env.update(APP_NOW=now, APP_DATA_DIR=str(self.directory), DATA_DIR=str(self.directory),
                   HOST="127.0.0.1", APP_HOST="127.0.0.1", PORT=str(self.port), APP_PORT=str(self.port),
                   PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        self.log = open(self.directory.parent / "server.log", "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", "src.app"], cwd=ROOT, env=env,
                                     stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                if self.request("GET", "/health")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(.05)
        self.stop()
        pytest.fail((self.directory.parent / "server.log").read_text(encoding="utf-8", errors="replace")[-4000:])

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None
            self.log.close()

    def request(self, method, path, body=None, cookie=None):
        headers = {}
        if cookie:
            headers["Cookie"] = cookie
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            result = urllib.request.build_opener(NoRedirect()).open(req, timeout=10)
        except urllib.error.HTTPError as exc:
            result = exc
        raw = result.read().decode("utf-8")
        content_type = result.headers.get("Content-Type", "")
        payload = json.loads(raw) if "application/json" in content_type else raw
        return result.status, payload, dict(result.headers)

    def ok(self, method, path, body=None, cookie=None, expected=200):
        status, payload, headers = self.request(method, path, body, cookie)
        assert status == expected, (method, path, status, payload)
        return payload

    def login(self, tenant, username):
        status, payload, headers = self.request("POST", "/api/auth/login", {"tenant_id": tenant, "username": username, "password": PASSWORD})
        assert status == 200, payload
        cookie = next((v for k, v in headers.items() if k.lower() == "set-cookie"), "").split(";", 1)[0]
        assert cookie.startswith("session_id=")
        return cookie, payload

    def create(self, cookie, title="ticket", priority="P1"):
        return self.ok("POST", "/api/tickets", {"title": title, "description": "description", "priority": priority}, cookie, 201)

    def seed(self):
        self.platform, _ = self.login(None, "platform_admin")
        self.tenants = []
        self.cookies = {}
        self.users = {}
        for suffix in ("a", "b"):
            tenant = self.ok("POST", "/api/tenants", {"name": f"Tenant {suffix}"}, self.platform, 201)["id"]
            self.tenants.append(tenant)
            for username, role in (("alice", "employee"), ("employee2", "employee"), ("agent1", "agent"), ("agent2", "agent"), ("admin", "tenant_admin")):
                user = self.ok("POST", f"/api/tenants/{tenant}/users", {"username": username, "password": PASSWORD, "role": role}, self.platform, 201)
                self.users[suffix, username] = user
                self.cookies[suffix, username], _ = self.login(tenant, username)


@pytest.fixture
def app(tmp_path):
    instance = Application(tmp_path / "data")
    try:
        instance.seed()
        yield instance
    finally:
        instance.stop()


def denied(app, method, path, cookie, status, code, body=None):
    actual, payload, headers = app.request(method, path, body, cookie)
    assert actual == status, payload
    assert "application/json" in next(v for k, v in headers.items() if k.lower() == "content-type")
    assert payload["error"]["code"] == code


def assign(app, ticket):
    return app.ok("POST", f"/api/tickets/{ticket['id']}/assign", {"assignee_id": app.users['a', 'agent1']["id"]}, app.cookies['a', 'admin'])


def test_ac_m1_authentication_and_cross_tenant(app):
    """AC-M1-01..03 and JSON errors."""
    for index, suffix in enumerate(("a", "b")):
        me = app.ok("GET", "/api/auth/me", cookie=app.cookies[suffix, "alice"])
        assert me["tenant_id"] == app.tenants[index]
    for path in ("/api/tickets", "/api/auth/me"):
        denied(app, "GET", path, None, 401, "UNAUTHENTICATED")
    ticket = app.create(app.cookies["b", "alice"], "tenant-b-secret")
    denied(app, "GET", f"/api/tickets/{ticket['id']}", app.cookies["a", "agent1"], 404, "NOT_FOUND")
    rows = app.ok("GET", "/api/tickets", cookie=app.cookies["a", "agent1"])
    assert ticket["id"] not in {item["id"] for item in rows["items"]}
    assert "tenant-b-secret" not in json.dumps(rows)


def test_ac_m2_creation_deadlines_and_policy(app):
    """AC-M2-01..02; unified APP_NOW, UTC and fixed storage."""
    ticket = app.create(app.cookies["a", "alice"])
    assert ticket["first_response_due_at"] == "2025-01-06T09:30:00Z"
    assert ticket["resolution_due_at"] == "2025-01-06T13:00:00Z"
    policies = app.ok("GET", "/api/sla-policies", cookie=app.cookies["a", "alice"])["items"]
    indexed = {p["priority"]: p for p in policies}
    assert set(indexed) >= {"P1", "P2", "P3", "P4"}
    assert (indexed["P1"]["first_response_minutes"], indexed["P1"]["resolution_minutes"]) == (30, 240)
    assert any(t["id"] == ticket["id"] for t in json.loads((app.directory / "tickets.json").read_text(encoding="utf-8")))


def test_ac_m3_lifecycle_conflicts_and_parallel_resolve(app):
    """AC-M3-01..05."""
    employee, admin, agent = (app.cookies["a", user] for user in ("alice", "admin", "agent1"))
    ticket = app.create(employee)
    path = f"/api/tickets/{ticket['id']}"
    denied(app, "POST", path + "/resolve", admin, 409, "INVALID_TRANSITION", {"resolution_note": "test"})
    denied(app, "POST", path + "/close", admin, 409, "INVALID_TRANSITION", {})
    current = assign(app, ticket)
    assert current["status"] == "open"
    for action, expected in (("suspend", "pending"), ("resume", "open")):
        current = app.ok("POST", path + "/" + action, {}, agent)
        assert current["status"] == expected
    denied(app, "POST", path + "/resolve", agent, 400, "VALIDATION_ERROR", {})
    old = current["version"]
    current = app.ok("PATCH", path, {"version": old, "title": "updated"}, agent)
    denied(app, "PATCH", path, agent, 409, "VERSION_CONFLICT", {"version": old, "title": "stale"})
    version = current["version"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: app.request("POST", path + "/resolve", {"version": version, "resolution_note": "done"}, agent), range(2)))
    assert sorted(r[0] for r in results) == [200, 409], results
    assert next(r[1] for r in results if r[0] == 409)["error"]["code"] == "VERSION_CONFLICT"
    current = app.ok("GET", path, cookie=agent)
    assert current["status"] == "resolved" and current["version"] == version + 1
    assert app.ok("POST", path + "/close", {}, admin)["status"] == "closed"
    assert app.ok("POST", path + "/reopen", {}, admin)["status"] == "open"


def test_ac_m4_comments_first_response_visibility(app):
    """AC-M4-01..03."""
    ticket = app.create(app.cookies["a", "alice"])
    assign(app, ticket)
    path = f"/api/tickets/{ticket['id']}"
    assert app.ok("GET", path, cookie=app.cookies["a", "agent1"]).get("first_response_at") is None
    app.ok("POST", path + "/comments", {"body": "internal-note", "visibility": "internal"}, app.cookies["a", "agent1"], 201)
    detail = app.ok("GET", path, cookie=app.cookies["a", "alice"])
    assert detail["first_response_at"].endswith("Z")
    assert "internal-note" not in json.dumps(detail)
    rows = app.ok("GET", "/api/tickets", cookie=app.cookies["a", "alice"])
    assert "internal-note" not in json.dumps(rows)
    denied(app, "POST", path + "/resolve", app.cookies["a", "alice"], 403, "FORBIDDEN", {"resolution_note": "done"})


def test_ac_m5_holiday_and_business_calendar(app):
    """AC-M5-01: holiday does not advance business SLA time."""
    app.start("2025-01-06T17:45:00Z")
    admin, _ = app.login(app.tenants[0], "admin")
    employee, _ = app.login(app.tenants[0], "alice")
    app.ok("PUT", "/api/work-hours", {"weekdays": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00", "timezone": "UTC"}, admin)
    app.ok("POST", "/api/holidays", {"date": "2025-01-07"}, admin, 201)
    ticket = app.create(employee)
    assert ticket["first_response_due_at"] == "2025-01-08T09:15:00Z"
    assert ticket["resolution_due_at"] == "2025-01-08T12:45:00Z"


def test_ac_m5_suspend_and_overdue_scan(app):
    """AC-M5-02..03: pending does not pause deadlines; scan and alert persistence."""
    ticket = app.create(app.cookies["a", "alice"])
    assign(app, ticket)
    path = f"/api/tickets/{ticket['id']}"
    pending = app.ok("POST", path + "/suspend", {}, app.cookies["a", "agent1"])
    assert pending["status"] == "pending"
    assert pending["resolution_due_at"] == ticket["resolution_due_at"]
    app.start("2025-01-06T13:01:00Z")
    admin, _ = app.login(app.tenants[0], "admin")
    app.ok("POST", "/api/sla/scan", {}, admin)
    alerts = app.ok("GET", "/api/sla/alerts", cookie=admin)["alerts"]
    assert any(a["ticket_id"] == ticket["id"] and a["alert_type"] == "OVERDUE" for a in alerts)
    assert isinstance(json.loads((app.directory / "sla.json").read_text(encoding="utf-8")), dict)


def test_ac_m6_role_permission_boundaries(app):
    """AC-M6-01..04."""
    ticket = app.create(app.cookies["a", "alice"], "employee1-only")
    path = f"/api/tickets/{ticket['id']}"
    denied(app, "POST", "/api/tenants", app.cookies["a", "admin"], 403, "FORBIDDEN", {"name": "illegal"})
    denied(app, "GET", path, app.platform, 403, "FORBIDDEN")
    denied(app, "GET", path, app.cookies["a", "employee2"], 404, "NOT_FOUND")
    assign(app, ticket)
    denied(app, "POST", path + "/suspend", app.cookies["a", "agent2"], 403, "FORBIDDEN", {})


def test_ac_m7_statistics_audit_and_platform_summary(app):
    """AC-M7-01..03."""
    employee, admin = app.cookies["a", "alice"], app.cookies["a", "admin"]
    for index in range(3):
        app.create(employee, f"ticket-{index}")
    stats = app.ok("GET", "/api/stats/overview", cookie=admin)
    assert stats["total"] == 3
    assert set(stats["by_status"]) == {"new", "open", "pending", "resolved", "closed"}
    assert isinstance(stats["sla_overdue"], int) and stats["sla_overdue"] >= 0
    rows = app.ok("GET", "/api/tickets", cookie=admin)["items"]
    current = assign(app, rows[0])
    app.ok("POST", f"/api/tickets/{current['id']}/resolve", {"resolution_note": "done", "version": current["version"]}, app.cookies["a", "agent1"])
    entries = app.ok("GET", "/api/audit-logs", cookie=admin)["entries"]
    assert {"ASSIGN", "RESOLVE"} <= {entry["action"] for entry in entries}
    assert all(set(entry) >= {"action", "actor_id", "ticket_id", "created_at"} for entry in entries)
    app.ok("POST", "/api/platform/users", {"username": "platform2", "password": PASSWORD, "role": "platform_admin"}, app.platform, 201)
    summary = app.ok("GET", "/api/tenants", cookie=app.platform)
    assert all(set(row) >= {"id", "name", "ticket_count"} for row in summary["items"])
    assert "description" not in json.dumps(summary) and "ticket-0" not in json.dumps(summary)


@pytest.mark.parametrize("role,username,required,forbidden", [
    ("employee", "alice", ["我的工单", "新建工单"], ["统计", "审计", "待处理队列", "租户管理"]),
    ("agent", "agent1", ["待处理队列", "我负责的工单"], ["租户管理", "全局配置", "审计"]),
    ("tenant-admin", "admin", ["本租户工单", "成员", "SLA 策略", "统计", "审计"], ["平台账号"]),
    ("platform-admin", None, ["租户管理", "平台账号", "全局配置"], ["待处理队列"]),
])
def test_ac_m8_role_html_and_login_redirect(app, role, username, required, forbidden):
    """AC-M8-01..04: checks raw HTTP HTML, including negative strings."""
    path = "/app/" + role
    status, _, headers = app.request("GET", path)
    assert status == 302 and any(k.lower() == "location" for k in headers)
    cookie = app.cookies["a", username] if username else app.platform
    html = app.ok("GET", path, cookie=cookie)
    assert isinstance(html, str)
    assert all(word in html for word in required)
    assert all(word not in html for word in forbidden)


def test_ac_m9_restart_pagination_and_concurrent_create(app):
    """AC-M9-01..03 and atomic write global constraint."""
    employee, admin = app.cookies["a", "alice"], app.cookies["a", "admin"]
    first = app.create(employee, "survives-restart")
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
        created = list(pool.map(lambda i: app.create(employee, f"parallel-{i}"), range(10)))
    assert len({row["id"] for row in created}) == 10
    rows = app.ok("GET", "/api/tickets?page=1&page_size=100", cookie=admin)
    assert rows["meta"]["total"] == 11 and len(rows["items"]) == 11
    paged = app.ok("GET", "/api/tickets?page=2&page_size=3&status=new", cookie=admin)
    assert paged["meta"] == {"page": 2, "page_size": 3, "total": 11}
    assert len(paged["items"]) == 3 and all(t["status"] == "new" for t in paged["items"])
    assert len(json.loads((app.directory / "tickets.json").read_text(encoding="utf-8"))) == 11
    app.start(NOW)
    employee, _ = app.login(app.tenants[0], "alice")
    assert app.ok("GET", f"/api/tickets/{first['id']}", cookie=employee)["title"] == "survives-restart"


def test_policy_update_role_guards_and_agent_self_assignment(app):
    employee, admin, agent = (app.cookies["a", name] for name in ("alice", "admin", "agent1"))
    policy = {"first_response_minutes": 45, "resolution_minutes": 120}
    denied(app, "PUT", "/api/sla-policies/P1", employee, 403, "FORBIDDEN", policy)
    app.ok("PUT", "/api/sla-policies/P1", policy, admin)
    ticket = app.create(employee)
    assert ticket["first_response_due_at"] == "2025-01-06T09:45:00Z"
    assert ticket["resolution_due_at"] == "2025-01-06T11:00:00Z"
    path = f"/api/tickets/{ticket['id']}"
    assigned = app.ok("POST", path + "/assign", {"assignee_id": app.users["a", "agent1"]["id"], "version": ticket["version"]}, agent)
    assert assigned["status"] == "open"
    denied(app, "POST", path + "/suspend", agent, 409, "VERSION_CONFLICT", {"version": ticket["version"]})
    for protected in ("/api/stats/overview", "/api/audit-logs"):
        denied(app, "GET", protected, employee, 403, "FORBIDDEN")
    denied(app, "GET", "/api/work-hours", app.platform, 403, "FORBIDDEN")
    assert app.request("GET", "/app/tenant-admin", cookie=employee)[0] == 403
    summary = app.ok("GET", "/api/platform/overview", cookie=app.platform)
    assert summary["tenant_count"] == 2 and summary["ticket_count"] == 1


def test_invalid_json_query_version_and_path_are_controlled(app):
    employee = app.cookies["a", "alice"]
    for path in ("/api/tickets?page=abc", "/api/tickets?page_size=oops"):
        denied(app, "GET", path, employee, 400, "VALIDATION_ERROR")
    ticket = app.create(employee)
    denied(app, "POST", f"/api/tickets/{ticket['id']}/assign", app.cookies["a", "admin"], 400, "VALIDATION_ERROR", {"version": "oops", "assignee_id": app.users["a", "agent1"]["id"]})
    denied(app, "GET", "/api/stats/overview", employee, 403, "FORBIDDEN")
    status, payload, _ = app.request("GET", "/api//tickets", cookie=employee)
    assert status == 404, payload
