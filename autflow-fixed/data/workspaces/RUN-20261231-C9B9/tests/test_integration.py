"""集成联调与整体验收测试。

覆盖：
- 未登录 401、越权 403（角色权限硬约束）
- 三类角色 /api/me 与工作台页面导航隔离
- 排班创建校验（时间合法性、容量范围、日期、重叠）
- 预约、取消、候补补位、完成就诊、统计与审计的端到端主流程
- 并发抢号不超卖、时间冲突双向检查、错误码稳定
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from src.app import create_app

TZ = timezone(timedelta(hours=8))

PATIENT_TEXTS = ("找医生", "我的预约", "候补")
DOCTOR_TEXTS = ("我的排班", "我的病人")
ADMIN_TEXTS = ("排班管理", "预约总览", "统计审计")


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

class _Response:
    """最小 HTTP 响应包装，兼容原 test_client 风格的断言写法。"""

    def __init__(self, status_code: int, body: bytes, content_type: str):
        self.status_code = status_code
        self.data = body
        self.content_type = content_type or ""

    @property
    def is_json(self) -> bool:
        return "json" in self.content_type.lower()

    def get_data(self, as_text: bool = False):
        return self.data.decode("utf-8", "replace") if as_text else self.data

    def get_json(self):
        return json.loads(self.data.decode("utf-8"))


class _Client:
    """基于真实 HTTP 的会话客户端（cookie 保存在实例内）。"""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self._cookies: dict[str, str] = {}

    def _cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    def _store_cookies(self, headers) -> None:
        for raw in headers.get_all("Set-Cookie") or []:
            pair = raw.split(";", 1)[0]
            if "=" not in pair:
                continue
            name, value = pair.split("=", 1)
            name = name.strip()
            value = value.strip()
            if value == "" or "max-age=0" in raw.lower():
                self._cookies.pop(name, None)
            else:
                self._cookies[name] = value

    def request(self, method: str, path: str, json_body=None):
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        cookie = self._cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=30) as resp:
                body = resp.read()
                self._store_cookies(resp.headers)
                return _Response(resp.status, body, resp.headers.get("Content-Type", ""))
        except HTTPError as err:
            body = err.read()
            self._store_cookies(err.headers)
            return _Response(err.code, body, err.headers.get("Content-Type", ""))

    def get(self, path: str):
        return self.request("GET", path)

    def post(self, path: str, json=None):
        return self.request("POST", path, json)


class _App:
    """已启动的真实服务句柄。"""

    def __init__(self, base_url: str, data_dir):
        self.base_url = base_url
        self.data_dir = data_dir

    def test_client(self):
        return _Client(self.base_url)


from src.m1.models import DEFAULT_USERS

@pytest.fixture(autouse=True)
def clinic_servers():
    servers = []
    _make_app.servers = servers
    yield
    for server, worker in servers:
        server.shutdown()
        server.server_close()
        worker.join(3)


def _make_app(tmp_path, monkeypatch, app_now=None):
    folder = tmp_path/'data'
    folder.mkdir(parents=True, exist_ok=True)
    for srv, worker in _make_app.servers[:]:
        if srv.folder == str(folder):
            srv.shutdown()
            srv.server_close()
            worker.join(2)
            _make_app.servers.remove((srv, worker))
    # These integration fixtures have deliberately explicit IDs, matching scenario assertions.
    if not (folder/'users.json').exists():
        identities = [dict(row, password=row['username'],
                           id=row['username'] if row['role']=='patient' else row['id'])
                      for row in DEFAULT_USERS]
        (folder/'users.json').write_text(json.dumps(identities), encoding='utf-8')
    monkeypatch.setenv('APP_NOW', app_now or '2030-03-05T08:00:00+08:00')
    server = create_app(data_dir=str(folder), port=0)
    worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
    worker.start()
    _make_app.servers.append((server, worker))
    return _App('http://127.0.0.1:'+str(server.server_port),folder)


def _client(app):
    return app.test_client()


def _login(client, username: str, password: str):
    resp = client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, f"login failed for {username}: {resp.status_code} {resp.get_data(as_text=True)}"
    return resp


def _login_role(app, username: str, password: str):
    client = _client(app)
    _login(client, username, password)
    return client


def _json(resp):
    assert resp.is_json, f"expected JSON response, got {resp.content_type}: {resp.get_data(as_text=True)[:200]}"
    return resp.get_json()


def _schedule_payload(**overrides):
    payload = {
        "doctorId": "d1",
        "date": "2030-03-05",
        "startTime": "09:00",
        "endTime": "09:30",
        "capacity": 1,
    }
    payload.update(overrides)
    return payload


def _create_schedule(admin_client, **overrides):
    resp = admin_client.post("/api/schedules", json=_schedule_payload(**overrides))
    assert resp.status_code == 201, f"create schedule failed: {resp.status_code} {resp.get_data(as_text=True)}"
    return _json(resp)


def _book(patient_client, schedule_id: str):
    return patient_client.post("/api/appointments", json={"scheduleId": schedule_id})


# ---------------------------------------------------------------------------
# 角色与认证
# ---------------------------------------------------------------------------

def test_unauthenticated_protected_endpoint_returns_401_json(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    client = _client(app)
    resp = client.get("/api/appointments/mine")
    assert resp.status_code == 401
    assert resp.is_json
    _json(resp)


def test_patient_cannot_create_schedule_403(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    patient = _login_role(app, "patient1", "patient1")
    resp = patient.post("/api/schedules", json=_schedule_payload())
    assert resp.status_code == 403
    assert resp.is_json


def test_doctor_cannot_read_audit_logs_403(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    doctor = _login_role(app, "doctor1", "doctor1")
    resp = doctor.get("/api/audit-logs")
    assert resp.status_code == 403
    assert resp.is_json


def test_admin_cannot_create_appointment_403(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    resp = admin.post("/api/appointments", json={"scheduleId": "s1"})
    assert resp.status_code == 403
    assert resp.is_json


def test_patient_cannot_list_all_appointments_403(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    patient = _login_role(app, "patient1", "patient1")
    resp = patient.get("/api/appointments")
    assert resp.status_code == 403
    assert resp.is_json


def test_patient_and_doctor_cannot_read_audit_logs_403(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    patient = _login_role(app, "patient1", "patient1")
    doctor = _login_role(app, "doctor1", "doctor1")
    assert patient.get("/api/audit-logs").status_code == 403
    assert doctor.get("/api/audit-logs").status_code == 403


# ---------------------------------------------------------------------------
# /api/me 与工作台页面
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "username,password,role,home,own_texts,other_texts",
    [
        ("patient1", "patient1", "patient", "/patient", PATIENT_TEXTS, DOCTOR_TEXTS + ADMIN_TEXTS),
        ("doctor1", "doctor1", "doctor", "/doctor", DOCTOR_TEXTS, PATIENT_TEXTS + ADMIN_TEXTS),
        ("admin", "admin", "admin", "/admin", ADMIN_TEXTS, PATIENT_TEXTS + DOCTOR_TEXTS),
    ],
)
def test_me_and_role_home_page(tmp_path, monkeypatch, username, password, role, home, own_texts, other_texts):
    app = _make_app(tmp_path, monkeypatch)
    client = _login_role(app, username, password)

    me_resp = client.get("/api/me")
    assert me_resp.status_code == 200
    me = _json(me_resp)
    assert me["role"] == role
    assert me["defaultHome"] == home
    assert isinstance(me["menu"], list)
    assert all(isinstance(item, str) for item in me["menu"])

    page = client.get(home)
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    for text in own_texts:
        assert text in html, f"{role} page missing own text {text!r}"
    for text in other_texts:
        assert text not in html, f"{role} page leaked other role text {text!r}"


def test_role_menus_are_distinct(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    menus = {}
    for username, password in (("patient1", "patient1"), ("doctor1", "doctor1"), ("admin", "admin")):
        client = _login_role(app, username, password)
        me = _json(client.get("/api/me"))
        menus[username] = frozenset(me["menu"])
    assert menus["patient1"] != menus["doctor1"]
    assert menus["patient1"] != menus["admin"]
    assert menus["doctor1"] != menus["admin"]


# ---------------------------------------------------------------------------
# 排班创建校验
# ---------------------------------------------------------------------------

def test_create_schedule_success_201(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    resp = admin.post("/api/schedules", json=_schedule_payload())
    assert resp.status_code == 201
    data = _json(resp)
    for field in ("id", "doctorId", "date", "startTime", "endTime", "capacity"):
        assert field in data
    assert data["capacity"] == 1
    assert data["doctorId"] == "d1"
    assert data["date"] == "2030-03-05"
    assert data["startTime"] == "09:00"
    assert data["endTime"] == "09:30"


@pytest.mark.parametrize(
    "start,end",
    [
        ("09:30", "09:00"),
        ("09:00", "09:00"),
        ("9:00", "09:30"),
        ("09:00", "25:00"),
    ],
)
def test_create_schedule_invalid_time_400(tmp_path, monkeypatch, start, end):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    resp = admin.post("/api/schedules", json=_schedule_payload(startTime=start, endTime=end))
    assert resp.status_code == 400
    assert resp.is_json


@pytest.mark.parametrize("capacity", [0, 51, 1000])
def test_create_schedule_capacity_out_of_range_400(tmp_path, monkeypatch, capacity):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    resp = admin.post("/api/schedules", json=_schedule_payload(capacity=capacity))
    assert resp.status_code == 400
    assert resp.is_json


@pytest.mark.parametrize("capacity", [1, 50])
def test_create_schedule_capacity_boundaries_201(tmp_path, monkeypatch, capacity):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    resp = admin.post("/api/schedules", json=_schedule_payload(capacity=capacity))
    assert resp.status_code == 201
    assert _json(resp)["capacity"] == capacity


def test_create_schedule_past_date_400_and_today_201(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch, app_now="2030-03-05T08:00:00+08:00")
    admin = _login_role(app, "admin", "admin")
    past = admin.post("/api/schedules", json=_schedule_payload(date="2030-03-04"))
    assert past.status_code == 400
    today = admin.post("/api/schedules", json=_schedule_payload(date="2030-03-05"))
    assert today.status_code == 201


def test_create_schedule_overlap_same_doctor_409_and_other_doctor_201(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    first = admin.post("/api/schedules", json=_schedule_payload())
    assert first.status_code == 201
    overlap = admin.post(
        "/api/schedules",
        json=_schedule_payload(startTime="09:15", endTime="09:45"),
    )
    assert overlap.status_code == 409
    other = admin.post(
        "/api/schedules",
        json=_schedule_payload(doctorId="d2", startTime="09:00", endTime="09:30"),
    )
    assert other.status_code == 201


def test_filter_schedules_by_doctor_department_date(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    created = _create_schedule(admin, doctorId="d1", departmentId="dept1", date="2030-03-05")
    _create_schedule(admin, doctorId="d2", departmentId="dept2", date="2030-03-06")

    patient = _login_role(app, "patient1", "patient1")
    resp = patient.get("/api/schedules?doctorId=d1&departmentId=dept1&date=2030-03-05")
    assert resp.status_code == 200
    items = _json(resp)
    if isinstance(items, dict):
        items = items.get("items", items.get("schedules", []))
    assert items
    for item in items:
        assert item["doctorId"] == "d1"
        assert item["departmentId"] == "dept1"
        assert item["date"] == "2030-03-05"
    assert any(item["id"] == created["id"] for item in items)


# ---------------------------------------------------------------------------
# 预约与取消
# ---------------------------------------------------------------------------

def test_book_future_schedule_success_and_duplicate_409(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    schedule = _create_schedule(admin)
    patient = _login_role(app, "patient1", "patient1")

    first = _book(patient, schedule["id"])
    assert first.status_code == 201
    assert _json(first)["status"] == "booked"

    second = _book(patient, schedule["id"])
    assert second.status_code == 409
    assert second.is_json


def test_book_started_schedule_409_and_before_start_201(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch, app_now="2030-03-05T09:00:00+08:00")
    admin = _login_role(app, "admin", "admin")
    schedule = _create_schedule(admin)
    patient = _login_role(app, "patient1", "patient1")
    resp = _book(patient, schedule["id"])
    assert resp.status_code == 409

    app2 = _make_app(tmp_path / "second", monkeypatch, app_now="2030-03-05T08:59:59+08:00")
    admin2 = _login_role(app2, "admin", "admin")
    schedule2 = _create_schedule(admin2)
    patient2 = _login_role(app2, "patient1", "patient1")
    resp2 = _book(patient2, schedule2["id"])
    assert resp2.status_code == 201


def test_time_conflict_across_doctors_409(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    s1 = _create_schedule(admin, doctorId="d1", startTime="09:00", endTime="09:30")
    s2 = _create_schedule(admin, doctorId="d2", startTime="09:15", endTime="09:45")
    patient = _login_role(app, "patient1", "patient1")

    assert _book(patient, s1["id"]).status_code == 201
    conflict = _book(patient, s2["id"])
    assert conflict.status_code == 409
    assert conflict.is_json


def test_concurrent_booking_no_oversell(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    schedule = _create_schedule(admin, capacity=1)

    patients = []
    for i in range(10):
        username = f"patient{i + 1}"
        client = _login_role(app, username, username)
        patients.append(client)

    results = []
    lock = threading.Lock()
    barrier = threading.Barrier(len(patients))

    def worker(client):
        barrier.wait()
        resp = _book(client, schedule["id"])
        with lock:
            results.append(resp.status_code)

    threads = [threading.Thread(target=worker, args=(c,)) for c in patients]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count(201) == 1, f"expected exactly one 201, got {results}"
    assert results.count(409) == 9, f"expected nine 409, got {results}"
    assert 500 not in results

    detail = admin.get(f"/api/schedules/{schedule['id']}")
    assert detail.status_code == 200
    assert _json(detail)["bookedCount"] == 1


def test_cancel_permissions_and_duplicate_cancel_409(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    schedule = _create_schedule(admin)
    patient_a = _login_role(app, "patient1", "patient1")
    patient_b = _login_role(app, "patient2", "patient2")
    doctor = _login_role(app, "doctor1", "doctor1")

    booked = _book(patient_a, schedule["id"])
    assert booked.status_code == 201
    appointment_id = _json(booked)["id"]

    assert doctor.post(f"/api/appointments/{appointment_id}/cancel").status_code == 403
    assert patient_b.post(f"/api/appointments/{appointment_id}/cancel").status_code == 403

    cancelled = admin.post(f"/api/appointments/{appointment_id}/cancel")
    assert cancelled.status_code == 200

    again = admin.post(f"/api/appointments/{appointment_id}/cancel")
    assert again.status_code == 409
    assert again.is_json


# ---------------------------------------------------------------------------
# 候补与自动补位
# ---------------------------------------------------------------------------

def test_waitlist_join_and_auto_promote_in_order(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    schedule = _create_schedule(admin, capacity=1)
    patient_a = _login_role(app, "patient1", "patient1")
    patient_b = _login_role(app, "patient2", "patient2")
    patient_c = _login_role(app, "patient3", "patient3")

    booked = _book(patient_a, schedule["id"])
    assert booked.status_code == 201
    appointment_id = _json(booked)["id"]

    join_b = patient_b.post("/api/waitlist", json={"scheduleId": schedule["id"]})
    assert join_b.status_code == 201
    data_b = _json(join_b)
    assert data_b["position"] == 1
    assert "joinedAt" in data_b

    join_c = patient_c.post("/api/waitlist", json={"scheduleId": schedule["id"]})
    assert join_c.status_code == 201
    assert _json(join_c)["position"] == 2

    cancel = patient_a.post(f"/api/appointments/{appointment_id}/cancel")
    assert cancel.status_code == 200

    admin_waitlist = admin.get(f"/api/waitlist?scheduleId={schedule['id']}")
    assert admin_waitlist.status_code == 200
    records = _json(admin_waitlist)
    if isinstance(records, dict):
        records = records.get("items", records.get("waitlist", []))
    by_patient = {r["patientId"]: r for r in records}
    assert by_patient["patient2"]["status"] == "promoted"
    assert by_patient["patient3"]["status"] == "waiting"

    patient_waitlist = patient_b.get(f"/api/waitlist?scheduleId={schedule['id']}")
    assert patient_waitlist.status_code == 200
    own = _json(patient_waitlist)
    if isinstance(own, dict):
        own = own.get("items", own.get("waitlist", []))
    assert own
    assert all(r["patientId"] == "patient2" for r in own)

    mine = patient_b.get("/api/appointments/mine")
    assert mine.status_code == 200
    mine_items = _json(mine)
    if isinstance(mine_items, dict):
        mine_items = mine_items.get("items", mine_items.get("appointments", []))
    assert any(
        item["scheduleId"] == schedule["id"] and item["status"] == "booked"
        for item in mine_items
    )

    detail = admin.get(f"/api/schedules/{schedule['id']}")
    assert detail.status_code == 200
    assert _json(detail)["bookedCount"] == 1


def test_waitlist_join_missing_schedule_404(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    patient = _login_role(app, "patient1", "patient1")
    resp = patient.post("/api/waitlist", json={"scheduleId": "missing"})
    assert resp.status_code == 404
    assert resp.is_json


def test_waitlist_skips_conflicting_patient(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    s1 = _create_schedule(admin, doctorId="d1", startTime="09:00", endTime="09:30", capacity=1)
    patient_a = _login_role(app, "patient1", "patient1")
    patient_b = _login_role(app, "patient2", "patient2")
    patient_c = _login_role(app, "patient3", "patient3")

    booked_a = _book(patient_a, s1["id"])
    assert booked_a.status_code == 201
    appointment_a_id = _json(booked_a)["id"]

    join_b = patient_b.post("/api/waitlist", json={"scheduleId": s1["id"]})
    assert join_b.status_code == 201
    position_b = _json(join_b)["position"]

    s2 = _create_schedule(admin, doctorId="d2", startTime="09:15", endTime="09:45", capacity=1)
    assert _book(patient_b, s2["id"]).status_code == 201

    join_c = patient_c.post("/api/waitlist", json={"scheduleId": s1["id"]})
    assert join_c.status_code == 201

    cancel = patient_a.post(f"/api/appointments/{appointment_a_id}/cancel")
    assert cancel.status_code == 200

    waitlist = admin.get(f"/api/waitlist?scheduleId={s1['id']}")
    assert waitlist.status_code == 200
    records = _json(waitlist)
    if isinstance(records, dict):
        records = records.get("items", records.get("waitlist", []))
    by_patient = {r["patientId"]: r for r in records}
    assert by_patient["patient2"]["status"] == "waiting"
    assert by_patient["patient2"]["position"] == position_b
    assert by_patient["patient3"]["status"] == "promoted"

    detail = admin.get(f"/api/schedules/{s1['id']}")
    assert detail.status_code == 200
    assert _json(detail)["bookedCount"] == 1


# ---------------------------------------------------------------------------
# 医生完成就诊与预约查询
# ---------------------------------------------------------------------------

def test_doctor_complete_appointment_and_note_validation(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    schedule = _create_schedule(admin, doctorId="d1")
    patient = _login_role(app, "patient1", "patient1")
    doctor = _login_role(app, "doctor1", "doctor1")
    doctor2 = _login_role(app, "doctor2", "doctor2")

    booked = _book(patient, schedule["id"])
    assert booked.status_code == 201
    appointment_id = _json(booked)["id"]

    empty_note = doctor.post(
        f"/api/appointments/{appointment_id}/complete",
        json={"note": ""},
    )
    assert empty_note.status_code == 400
    assert empty_note.is_json

    wrong_doctor = doctor2.post(
        f"/api/appointments/{appointment_id}/complete",
        json={"note": "已就诊"},
    )
    assert wrong_doctor.status_code == 403

    done = doctor.post(
        f"/api/appointments/{appointment_id}/complete",
        json={"note": "已就诊"},
    )
    assert done.status_code == 200
    data = _json(done)
    assert data["status"] == "completed"
    assert data["note"] == "已就诊"


def test_appointment_queries_by_role(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    s1 = _create_schedule(admin, doctorId="d1", date="2030-03-05", startTime="09:00", endTime="09:30")
    s2 = _create_schedule(admin, doctorId="d2", date="2030-03-05", startTime="10:00", endTime="10:30")
    patient_a = _login_role(app, "patient1", "patient1")
    patient_b = _login_role(app, "patient2", "patient2")
    doctor = _login_role(app, "doctor1", "doctor1")

    assert _book(patient_a, s1["id"]).status_code == 201
    assert _book(patient_b, s2["id"]).status_code == 201

    mine = patient_a.get("/api/appointments/mine")
    assert mine.status_code == 200
    mine_items = _json(mine)
    if isinstance(mine_items, dict):
        mine_items = mine_items.get("items", mine_items.get("appointments", []))
    assert mine_items
    assert all(item["patientId"] == "patient1" for item in mine_items)

    doctor_view = doctor.get("/api/appointments?date=2030-03-05")
    assert doctor_view.status_code == 200
    doctor_items = _json(doctor_view)
    if isinstance(doctor_items, dict):
        doctor_items = doctor_items.get("items", doctor_items.get("appointments", []))
    assert doctor_items
    assert all(item["doctorId"] == "d1" for item in doctor_items)

    admin_view = admin.get("/api/appointments?date=2030-03-05")
    assert admin_view.status_code == 200
    admin_items = _json(admin_view)
    if isinstance(admin_items, dict):
        admin_items = admin_items.get("items", admin_items.get("appointments", []))
    assert {item["doctorId"] for item in admin_items} >= {"d1", "d2"}


# ---------------------------------------------------------------------------
# 统计与审计
# ---------------------------------------------------------------------------

def test_stats_and_audit_logs_end_to_end(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    patient_a = _login_role(app, "patient1", "patient1")
    patient_b = _login_role(app, "patient2", "patient2")
    doctor = _login_role(app, "doctor1", "doctor1")

    schedule = _create_schedule(admin, doctorId="d1", capacity=1)
    booked = _book(patient_a, schedule["id"])
    assert booked.status_code == 201
    appointment_id = _json(booked)["id"]

    join = patient_b.post("/api/waitlist", json={"scheduleId": schedule["id"]})
    assert join.status_code == 201

    cancel = patient_a.post(f"/api/appointments/{appointment_id}/cancel")
    assert cancel.status_code == 200

    # 候补补位后 patient_b 获得预约，医生完成就诊
    mine_b = patient_b.get("/api/appointments/mine")
    assert mine_b.status_code == 200
    mine_items = _json(mine_b)
    if isinstance(mine_items, dict):
        mine_items = mine_items.get("items", mine_items.get("appointments", []))
    promoted = [item for item in mine_items if item["scheduleId"] == schedule["id"]]
    assert promoted
    promoted_id = promoted[0]["id"]

    done = doctor.post(
        f"/api/appointments/{promoted_id}/complete",
        json={"note": "已就诊"},
    )
    assert done.status_code == 200

    stats_resp = admin.get("/api/stats")
    assert stats_resp.status_code == 200
    stats = _json(stats_resp)
    for field in ("bookedCount", "cancelledCount", "completedCount", "waitingCount", "scheduleCount"):
        assert field in stats
        assert isinstance(stats[field], (int, float))
    assert stats["scheduleCount"] >= 1
    assert stats["completedCount"] >= 1
    assert stats["cancelledCount"] >= 1

    audit_resp = admin.get("/api/audit-logs")
    assert audit_resp.status_code == 200
    logs = _json(audit_resp)
    if isinstance(logs, dict):
        logs = logs.get("items", logs.get("logs", []))
    actions = {entry.get("action") for entry in logs}
    for expected in (
        "schedule.create",
        "appointment.create",
        "waitlist.join",
        "appointment.cancel",
        "appointment.complete",
    ):
        assert expected in actions, f"missing audit action {expected}"


# ---------------------------------------------------------------------------
# 错误码稳定性
# ---------------------------------------------------------------------------

def test_error_codes_are_stable_and_json(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    patient = _login_role(app, "patient1", "patient1")

    bad_param = admin.post("/api/schedules", json=_schedule_payload(startTime="bad"))
    assert bad_param.status_code == 400
    assert bad_param.is_json

    not_found = admin.get("/api/schedules/does-not-exist")
    assert not_found.status_code == 404
    assert not_found.is_json

    missing_schedule = _book(patient, "does-not-exist")
    assert missing_schedule.status_code == 404
    assert missing_schedule.is_json

    schedule = _create_schedule(admin)
    booked = _book(patient, schedule["id"])
    assert booked.status_code == 201
    appointment_id = _json(booked)["id"]
    assert patient.post(f"/api/appointments/{appointment_id}/cancel").status_code == 200
    duplicate_cancel = patient.post(f"/api/appointments/{appointment_id}/cancel")
    assert duplicate_cancel.status_code == 409
    assert duplicate_cancel.is_json


# ---------------------------------------------------------------------------
# 数据持久化（重启后数据保留）
# ---------------------------------------------------------------------------

def test_data_persists_across_app_restart(tmp_path, monkeypatch):
    app = _make_app(tmp_path, monkeypatch)
    admin = _login_role(app, "admin", "admin")
    schedule = _create_schedule(admin)
    patient = _login_role(app, "patient1", "patient1")
    assert _book(patient, schedule["id"]).status_code == 201

    app2 = _make_app(tmp_path, monkeypatch)
    patient2 = _login_role(app2, "patient1", "patient1")
    mine = patient2.get("/api/appointments/mine")
    assert mine.status_code == 200
    items = _json(mine)
    if isinstance(items, dict):
        items = items.get("items", items.get("appointments", []))
    assert any(item["scheduleId"] == schedule["id"] for item in items)
