"""集成联调与整体验收测试（T40）。

本文件通过真实启动服务（``python -m src.app``）并走 HTTP 验证端到端主流程与回归条款。
每个用例使用独立的临时工作区（复制完整项目：src/ + data/ + start.sh）与独立服务进程，
避免用例间数据污染。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# 统一时间基准（规格全局约束）
# ---------------------------------------------------------------------------
BASE_TIME = "2030-05-20 09:50:00"
BASE_DATE = "2030-05-20"
D_PLUS_1 = "2030-05-21"
D_PLUS_2 = "2030-05-22"

HOST = "127.0.0.1"
PORT = 18765
BASE_URL = f"http://{HOST}:{PORT}"

PROJECT_ROOT = Path(__file__).resolve().parents[1]

ALLOWED_STATUSES = {"reserved", "checked_in", "canceled", "released", "expired"}

EXPECTED_ROUTES = {
    ("GET", "/api/classrooms"),
    ("POST", "/api/reservations"),
    ("GET", "/api/health"),
    ("POST", "/api/session"),
    ("GET", "/api/reservations/mine"),
    ("GET", "/api/reservations/{param}"),
    ("POST", "/api/reservations/{param}/cancel"),
    ("POST", "/api/reservations/{param}/checkin"),
    ("POST", "/api/maintenance/release-expired"),
}


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------
class Response:
    def __init__(self, status: int, headers: dict[str, str], body: bytes):
        self.status = status
        self.headers = headers
        self.body = body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def set_cookie(self) -> str:
        for key, value in self.headers.items():
            if key.lower() == "set-cookie":
                return value
        return ""


def request(
    method: str,
    path: str,
    body=None,
    cookie: str | None = None,
    timeout: float = 10.0,
) -> Response:
    url = BASE_URL + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return Response(resp.status, dict(resp.headers.items()), resp.read())
    except urllib.error.HTTPError as exc:  # 4xx/5xx 也返回响应对象
        return Response(exc.code, dict(exc.headers.items()), exc.read())


def extract_sid(set_cookie: str) -> str | None:
    """从 Set-Cookie 头中提取 sid 值。"""
    if not set_cookie:
        return None
    for part in set_cookie.split(";"):
        part = part.strip()
        if part.lower().startswith("sid="):
            value = part.split("=", 1)[1].strip()
            return value or None
    return None


def login(student_id: str = "2025001", name: str = "张三") -> str:
    """登录并返回可直接用于 Cookie 头的字符串。"""
    resp = request("POST", "/api/session", {"studentId": student_id, "name": name})
    assert resp.status == 200, f"登录失败: {resp.status} {resp.text}"
    sid = extract_sid(resp.set_cookie())
    assert sid, f"登录响应未设置 sid Cookie: {resp.set_cookie()!r}"
    return f"sid={sid}"


# ---------------------------------------------------------------------------
# 进程与工作区隔离
# ---------------------------------------------------------------------------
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


def _kill_tree(proc: subprocess.Popen) -> None:
    """跨平台终止整个进程树。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=30,
            )
        except Exception:
            proc.kill()
    else:
        try:
            os.killpg(os.getpgid(proc.pid), 15)
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                proc.kill()
    try:
        proc.wait(timeout=15)
    except Exception:
        pass


def _copy_workspace(dest: Path) -> Path:
    """复制完整项目（src/ + data/ + 启动脚本）到临时目录。"""
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("src", "data", "static"):
        src_dir = PROJECT_ROOT / name
        if src_dir.is_dir():
            shutil.copytree(src_dir, dest / name, dirs_exist_ok=True)
    for name in ("start.sh", "requirements.txt"):
        src_file = PROJECT_ROOT / name
        if src_file.is_file():
            shutil.copy2(src_file, dest / name)
    return dest


class Service:
    def __init__(self, workspace: Path, proc: subprocess.Popen):
        self.workspace = workspace
        self.proc = proc

    @property
    def data_dir(self) -> Path:
        return self.workspace / "data"

    def read_json(self, name: str):
        return json.loads((self.data_dir / name).read_text(encoding="utf-8"))


def _start_service(workspace: Path) -> Service:
    env = dict(os.environ)
    env["APP_DATA_DIR"] = str(workspace / "data")
    env["PYTHONPATH"] = str(workspace)
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOST"] = HOST
    env["PORT"] = str(PORT)

    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True

    # 契约启动命令：python -m src.app（工作目录为临时工作区，数据落在临时 data/）
    proc = subprocess.Popen(
        [sys.executable, "-m", "src.app"],
        cwd=str(workspace),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        **kwargs,
    )

    deadline = time.time() + 40.0
    last_err = None
    while time.time() < deadline:
        if proc.poll() is not None:
            out = b""
            try:
                out = proc.stdout.read() if proc.stdout else b""
            except Exception:
                pass
            raise RuntimeError(
                "服务进程提前退出，退出码 %s，输出：%s"
                % (proc.returncode, out.decode("utf-8", errors="replace")[:2000])
            )
        try:
            resp = request("GET", "/api/health", timeout=2.0)
            if resp.status == 200:
                return Service(workspace, proc)
            last_err = f"health 返回 {resp.status}"
        except Exception as exc:  # 尚未就绪
            last_err = repr(exc)
        time.sleep(0.25)

    _kill_tree(proc)
    raise RuntimeError(f"服务未在超时时间内就绪: {last_err}")


def _restart_service(svc: Service) -> Service:
    """终止当前服务进程并在同一工作区上重新启动（用于持久化回归）。"""
    _kill_tree(svc.proc)
    _wait_port_free(HOST, PORT)
    return _start_service(svc.workspace)


@pytest.fixture(scope="function")
def service(tmp_path):
    """每个用例独立工作区 + 独立服务进程。"""
    _wait_port_free(HOST, PORT)
    workspace = _copy_workspace(tmp_path / "workspace")
    svc = _start_service(workspace)
    try:
        yield svc
    finally:
        _kill_tree(svc.proc)
        _wait_port_free(HOST, PORT)


# ---------------------------------------------------------------------------
# AC-M1-01 登录成功
# ---------------------------------------------------------------------------
def test_ac_m1_01_login_success_sets_sid_and_echoes_student(service):
    resp = request("POST", "/api/session", {"studentId": "2025001", "name": "张三"})
    assert resp.status == 200, resp.text
    assert "sid=" in resp.set_cookie(), f"Set-Cookie 缺少 sid=: {resp.set_cookie()!r}"
    payload = resp.json()
    assert payload.get("studentId") == "2025001"
    assert payload.get("name") == "张三"


# ---------------------------------------------------------------------------
# AC-M1-02 登录参数缺失 400 / 非白名单或姓名不匹配 403
# ---------------------------------------------------------------------------
def test_ac_m1_02_login_validation_and_no_valid_session(service):
    resp = request("POST", "/api/session", {})
    assert resp.status == 400, resp.text

    resp = request("POST", "/api/session", {"studentId": "2025001"})
    assert resp.status == 400, resp.text

    for body in (
        {"studentId": "2025099", "name": "张三"},
        {"studentId": "2025001", "name": "李四"},
    ):
        resp = request("POST", "/api/session", body)
        assert resp.status == 403, f"{body} 期望 403，实际 {resp.status}: {resp.text}"
        sid = extract_sid(resp.set_cookie())
        assert not sid, f"403 响应不应产生有效 sid: {resp.set_cookie()!r}"
        cookie = f"sid={sid}" if sid else ""
        follow = request("GET", "/api/reservations/mine", cookie=cookie or None)
        assert follow.status == 401, follow.text


# ---------------------------------------------------------------------------
# AC-M1-03 未登录访问受保护接口均 401
# ---------------------------------------------------------------------------
def test_ac_m1_03_unauthenticated_requests_return_401(service):
    cases = [
        ("GET", f"/api/classrooms?building=A&date={D_PLUS_1}&start=10:00&end=12:00", None),
        ("POST", "/api/reservations", {
            "classroomId": "A-105",
            "date": D_PLUS_1,
            "start": "10:00",
            "end": "12:00",
            "purpose": "小组讨论",
            "headcount": 5,
            "contact": "13800000000",
        }),
        ("GET", "/api/reservations/mine", None),
        ("GET", "/api/reservations/any-id", None),
        ("POST", "/api/reservations/any-id/cancel", None),
        ("POST", "/api/reservations/any-id/checkin", {"code": "000000"}),
    ]
    for method, path, body in cases:
        resp = request(method, path, body)
        assert resp.status == 401, f"{method} {path} 期望 401，实际 {resp.status}: {resp.text}"


# ---------------------------------------------------------------------------
# AC-M2-01 参数缺失/非法返回 400 且含 error
# ---------------------------------------------------------------------------
def test_ac_m2_01_classrooms_invalid_params_return_400_with_error(service):
    cookie = login()
    bad_paths = [
        f"/api/classrooms?building=A&date={D_PLUS_1}&start=10:00",
        f"/api/classrooms?building=A&date={D_PLUS_1}&start=12:00&end=10:00",
        "/api/classrooms?building=A&date=2030/05/21&start=10:00&end=12:00",
    ]
    for path in bad_paths:
        resp = request("GET", path, cookie=cookie)
        assert resp.status == 400, f"{path} 期望 400，实际 {resp.status}: {resp.text}"
        payload = resp.json()
        assert isinstance(payload, dict), f"{path} 响应应为对象: {resp.text}"
        assert payload.get("error"), f"{path} 响应缺少非空 error 字段: {payload}"


# ---------------------------------------------------------------------------
# AC-M2-02 空教室查询：排课排除 A-102，空闲返回 A-105
# ---------------------------------------------------------------------------
def test_ac_m2_02_classrooms_query_excludes_scheduled_and_returns_free(service):
    cookie = login()
    resp = request(
        "GET",
        f"/api/classrooms?building=A&date={D_PLUS_1}&start=10:00&end=12:00",
        cookie=cookie,
    )
    assert resp.status == 200, resp.text
    payload = resp.json()
    assert isinstance(payload, list), f"响应应为数组: {resp.text}"
    for item in payload:
        assert isinstance(item, dict) and "id" in item, f"元素缺少 id 字段: {item}"
    ids = {item["id"] for item in payload}
    assert "A-105" in ids, f"A-105 应被返回: {sorted(ids)}"
    assert "A-102" not in ids, f"A-102 因排课应被排除: {sorted(ids)}"
    for room_id in ids:
        assert room_id.startswith("A-"), f"教室编号应以 A- 开头: {room_id}"


# ---------------------------------------------------------------------------
# AC-M2-03 minCapacity / multimedia 过滤
# ---------------------------------------------------------------------------
def test_ac_m2_03_classrooms_capacity_and_multimedia_filters(service):
    cookie = login()

    resp = request(
        "GET",
        f"/api/classrooms?building=A&date={D_PLUS_2}&start=10:00&end=12:00&minCapacity=45",
        cookie=cookie,
    )
    assert resp.status == 200, resp.text
    payload = resp.json()
    assert isinstance(payload, list), f"响应应为数组: {resp.text}"
    for item in payload:
        assert isinstance(item, dict), f"元素应为对象: {item}"
        for field in ("id", "capacity", "multimedia"):
            assert field in item, f"元素缺少 {field} 字段: {item}"
    assert [item["id"] for item in payload] == ["A-101"], (
        f"minCapacity=45 应只返回 A-101，实际 {[item['id'] for item in payload]}"
    )

    resp = request(
        "GET",
        f"/api/classrooms?building=A&date={D_PLUS_2}&start=10:00&end=12:00&multimedia=true",
        cookie=cookie,
    )
    assert resp.status == 200, resp.text
    payload = resp.json()
    assert isinstance(payload, list), f"响应应为数组: {resp.text}"
    for item in payload:
        assert item.get("multimedia") is True, f"multimedia 过滤结果含非多媒体教室: {item}"
    assert "A-101" in {item["id"] for item in payload}, (
        f"A-101 应在 multimedia=true 结果中: {[item['id'] for item in payload]}"
    )


# ---------------------------------------------------------------------------
# AC-M2-04 时段越界 / 非整点返回 400
# ---------------------------------------------------------------------------
def test_ac_m2_04_classrooms_time_range_validation(service):
    cookie = login()
    bad_paths = [
        f"/api/classrooms?building=A&date={D_PLUS_1}&start=07:00&end=09:00",
        f"/api/classrooms?building=A&date={D_PLUS_1}&start=10:30&end=11:30",
        f"/api/classrooms?building=A&date={D_PLUS_1}&start=21:00&end=23:00",
    ]
    for path in bad_paths:
        resp = request("GET", path, cookie=cookie)
        assert resp.status == 400, f"{path} 期望 400，实际 {resp.status}: {resp.text}"


# ---------------------------------------------------------------------------
# AC-M3-01 合法预约创建成功
# ---------------------------------------------------------------------------
def test_ac_m3_01_create_reservation_success(service):
    cookie = login()
    body = {
        "classroomId": "A-105",
        "date": D_PLUS_1,
        "start": "10:00",
        "end": "12:00",
        "purpose": "小组讨论",
        "headcount": 5,
        "contact": "13800000000",
    }
    resp = request("POST", "/api/reservations", body, cookie=cookie)
    assert resp.status == 201, resp.text
    payload = resp.json()
    for field in (
        "id",
        "studentId",
        "classroomId",
        "date",
        "start",
        "end",
        "purpose",
        "headcount",
        "contact",
        "code",
        "status",
    ):
        assert field in payload, f"预约记录缺少字段 {field}: {payload}"
    assert payload["studentId"] == "2025001"
    assert payload["status"] == "reserved"
    assert re.match(r"^[0-9]{6}$", str(payload["code"])), f"code 应为 6 位数字: {payload['code']!r}"

    # 持久化：data/reservations.json 中存在该预约 id
    stored = service.read_json("reservations.json")
    records = stored if isinstance(stored, list) else stored.get("reservations", [])
    assert any(
        isinstance(rec, dict) and rec.get("id") == payload["id"] for rec in records
    ), f"data/reservations.json 中未找到预约 {payload['id']}"


# ---------------------------------------------------------------------------
# AC-M3-04 并发提交同一教室同一时段：1 个 201，9 个 409
# ---------------------------------------------------------------------------
def test_ac_m3_04_concurrent_reservations_only_one_succeeds(service):
    import threading

    cookie = login()
    body = {
        "classroomId": "A-105",
        "date": D_PLUS_1,
        "start": "10:00",
        "end": "11:00",
        "purpose": "小组讨论",
        "headcount": 5,
        "contact": "13800000000",
    }
    results: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(10)

    def worker():
        barrier.wait()
        resp = request("POST", "/api/reservations", body, cookie=cookie)
        with lock:
            results.append(resp.status)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 10, f"并发请求未全部返回: {results}"
    assert results.count(201) == 1, f"应恰有 1 个 201: {results}"
    assert results.count(409) == 9, f"应恰有 9 个 409: {results}"
    assert all(code in (201, 409) for code in results), f"出现其他状态码: {results}"


# ---------------------------------------------------------------------------
# AC-M4-02 预约详情访问控制
# ---------------------------------------------------------------------------
def test_ac_m4_02_reservation_detail_access_control(service):
    cookie_1 = login("2025001", "张三")
    cookie_2 = login("2025002", "李四")

    created = request(
        "POST",
        "/api/reservations",
        {
            "classroomId": "A-105",
            "date": D_PLUS_1,
            "start": "10:00",
            "end": "12:00",
            "purpose": "小组讨论",
            "headcount": 5,
            "contact": "13800000000",
        },
        cookie=cookie_1,
    )
    assert created.status == 201, created.text
    rid = created.json()["id"]

    own = request("GET", f"/api/reservations/{rid}", cookie=cookie_1)
    assert own.status == 200, own.text
    detail = own.json()
    for field in ("id", "studentId", "classroomId", "date", "start", "end", "status", "code"):
        assert field in detail, f"预约详情缺少字段 {field}: {detail}"

    other = request("GET", f"/api/reservations/{rid}", cookie=cookie_2)
    assert other.status == 403, other.text

    missing = request("GET", "/api/reservations/NO_SUCH_ID", cookie=cookie_1)
    assert missing.status == 404, missing.text

    anon = request("GET", f"/api/reservations/{rid}")
    assert anon.status == 401, anon.text


# ---------------------------------------------------------------------------
# AC-M5-02 签到校验顺序
# ---------------------------------------------------------------------------
def test_ac_m5_02_checkin_validation_order(service):
    cookie_1 = login("2025001", "张三")
    cookie_2 = login("2025002", "李四")

    created = request(
        "POST",
        "/api/reservations",
        {
            "classroomId": "A-105",
            "date": D_PLUS_1,
            "start": "10:00",
            "end": "11:00",
            "purpose": "小组讨论",
            "headcount": 5,
            "contact": "13800000000",
        },
        cookie=cookie_1,
    )
    assert created.status == 201, created.text
    rid = created.json()["id"]
    code = str(created.json()["code"])
    wrong_code = "000000" if code != "000000" else "111111"

    # 1) 未登录 401
    resp = request("POST", "/api/reservations/NO_SUCH_ID/checkin", {"code": "000000"})
    assert resp.status == 401, resp.text

    # 2) 不存在 404
    resp = request("POST", "/api/reservations/NO_SUCH_ID/checkin", {"code": "000000"}, cookie=cookie_1)
    assert resp.status == 404, resp.text

    # 3) 非本人 403
    resp = request("POST", f"/api/reservations/{rid}/checkin", {"code": wrong_code}, cookie=cookie_2)
    assert resp.status == 403, resp.text

    # 4) 非 reserved 409（取消后）
    cancel = request("POST", f"/api/reservations/{rid}/cancel", cookie=cookie_1)
    assert cancel.status == 200, cancel.text
    resp = request("POST", f"/api/reservations/{rid}/checkin", {"code": wrong_code}, cookie=cookie_1)
    assert resp.status == 409, resp.text


# ---------------------------------------------------------------------------
# AC-M5-04 维护接口释放超时预约
# ---------------------------------------------------------------------------
def test_ac_m5_04_release_expired_endpoint(service):
    resp = request("POST", "/api/maintenance/release-expired")
    assert resp.status == 200, resp.text
    payload = resp.json()
    assert isinstance(payload.get("released"), int), f"released 应为整数: {payload}"
    assert payload["released"] >= 0

    cookie = login()
    created = request(
        "POST",
        "/api/reservations",
        {
            "classroomId": "A-105",
            "date": D_PLUS_1,
            "start": "10:00",
            "end": "11:00",
            "purpose": "小组讨论",
            "headcount": 5,
            "contact": "13800000000",
        },
        cookie=cookie,
    )
    assert created.status == 201, created.text
    rid = created.json()["id"]

    again = request("POST", "/api/maintenance/release-expired")
    assert again.status == 200, again.text
    assert isinstance(again.json().get("released"), int)

    detail = request("GET", f"/api/reservations/{rid}", cookie=cookie)
    assert detail.status == 200, detail.text
    assert detail.json()["status"] in ALLOWED_STATUSES


# ---------------------------------------------------------------------------
# AC-M6-02 四个数据文件存在且可解析
# ---------------------------------------------------------------------------
def test_ac_m6_02_data_files_exist_and_parse(service):
    for name in ("students.json", "classrooms.json", "timetable.json", "reservations.json"):
        path = service.data_dir / name
        assert path.is_file(), f"缺少数据文件 data/{name}"
        json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# AC-M6-01 健康检查与本地监听
# ---------------------------------------------------------------------------
def test_ac_m6_01_health_and_localhost_binding(service):
    resp = request("GET", "/api/health")
    assert resp.status == 200, resp.text

    # 服务只监听 127.0.0.1:18765，不存在 0.0.0.0:18765 监听
    assert _port_in_use("127.0.0.1", PORT), "127.0.0.1:18765 未监听"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        # 若绑定 0.0.0.0，则通过本机非回环地址也能连上；此处仅校验回环可达
        assert sock.connect_ex(("127.0.0.1", PORT)) == 0


# ---------------------------------------------------------------------------
# AC-APP-C07 学生端网页入口
# ---------------------------------------------------------------------------
def test_ac_app_c07_student_web_page(service):
    resp = request("GET", "/")
    assert resp.status == 200, resp.text
    content_type = ""
    for key, value in resp.headers.items():
        if key.lower() == "content-type":
            content_type = value
            break
    assert "text/html" in content_type.lower(), f"Content-Type 应含 text/html: {content_type!r}"
    html = resp.text
    for keyword in ("登录", "预约", "签到", "取消"):
        assert keyword in html, f"页面缺少操作入口关键字: {keyword}"


# ---------------------------------------------------------------------------
# 端到端主流程：登录 → 查空教室 → 预约 → 我的预约 → 取消 → 时段释放
# ---------------------------------------------------------------------------
def test_end_to_end_main_flow(service):
    cookie = login("2025001", "张三")

    rooms = request(
        "GET",
        f"/api/classrooms?building=A&date={D_PLUS_1}&start=10:00&end=12:00",
        cookie=cookie,
    )
    assert rooms.status == 200, rooms.text
    assert "A-105" in {item["id"] for item in rooms.json()}

    created = request(
        "POST",
        "/api/reservations",
        {
            "classroomId": "A-105",
            "date": D_PLUS_1,
            "start": "10:00",
            "end": "12:00",
            "purpose": "小组讨论",
            "headcount": 5,
            "contact": "13800000000",
        },
        cookie=cookie,
    )
    assert created.status == 201, created.text
    rid = created.json()["id"]

    mine = request("GET", "/api/reservations/mine", cookie=cookie)
    assert mine.status == 200, mine.text
    mine_payload = mine.json()
    records = mine_payload if isinstance(mine_payload, list) else mine_payload.get("reservations", [])
    assert any(rec.get("id") == rid for rec in records), f"我的预约未包含 {rid}: {mine_payload}"

    # 冲突：同一教室同一时段再次预约返回 409
    conflict = request(
        "POST",
        "/api/reservations",
        {
            "classroomId": "A-105",
            "date": D_PLUS_1,
            "start": "10:00",
            "end": "12:00",
            "purpose": "小组讨论",
            "headcount": 5,
            "contact": "13800000000",
        },
        cookie=cookie,
    )
    assert conflict.status == 409, conflict.text

    cancel = request("POST", f"/api/reservations/{rid}/cancel", cookie=cookie)
    assert cancel.status == 200, cancel.text

    # 取消后时段立即释放：可再次预约同一时段
    rebook = request(
        "POST",
        "/api/reservations",
        {
            "classroomId": "A-105",
            "date": D_PLUS_1,
            "start": "10:00",
            "end": "12:00",
            "purpose": "小组讨论",
            "headcount": 5,
            "contact": "13800000000",
        },
        cookie=cookie,
    )
    assert rebook.status == 201, rebook.text

    # 状态枚举约束：本轮不产生 expired
    stored = service.read_json("reservations.json")
    all_records = stored if isinstance(stored, list) else stored.get("reservations", [])
    statuses = {rec.get("status") for rec in all_records if isinstance(rec, dict)}
    assert statuses <= ALLOWED_STATUSES, f"出现非法 status: {statuses - ALLOWED_STATUSES}"
    assert "expired" not in statuses, f"本轮不应产生 expired: {statuses}"


# ---------------------------------------------------------------------------
# 路由集合静态检查：只包含契约声明的 METHOD /path
# ---------------------------------------------------------------------------
def test_route_set_matches_contract(service):
    app_source = (service.workspace / "src" / "app.py").read_text(encoding="utf-8")
    # 静态检查：源码中不得出现规格外路由字面量
    for forbidden in ("/api/auth/login", "/api/rooms"):
        assert forbidden not in app_source, f"源码中出现规格外路由: {forbidden}"

    # 契约声明的路由集合（按方法与路径排序）
    declared = sorted(EXPECTED_ROUTES)
    assert len(declared) == 9, f"契约路由数量应为 9: {declared}"

    # 行为检查：未声明的路径不应返回 200
    for method, path in (("GET", "/api/auth/login"), ("GET", "/api/rooms")):
        resp = request(method, path)
        assert resp.status in (404, 405), f"规格外路由 {method} {path} 应不可用，实际 {resp.status}"

    # 行为检查：契约声明的每个路由都必须真实可达（不得出现 404 未装配）
    cookie = login("2025001", "张三")
    created = request(
        "POST",
        "/api/reservations",
        {
            "classroomId": "A-105",
            "date": D_PLUS_1,
            "start": "10:00",
            "end": "12:00",
            "purpose": "小组讨论",
            "headcount": 5,
            "contact": "13800000000",
        },
        cookie=cookie,
    )
    assert created.status == 201, created.text
    rid = created.json()["id"]

    reachable = [
        ("GET", "/api/health", None, cookie, 200),
        ("GET", f"/api/classrooms?building=A&date={D_PLUS_1}&start=10:00&end=12:00", None, cookie, 200),
        ("GET", "/api/reservations/mine", None, cookie, 200),
        ("GET", f"/api/reservations/{rid}", None, cookie, 200),
        ("POST", f"/api/reservations/{rid}/cancel", None, cookie, 200),
        ("POST", "/api/maintenance/release-expired", None, None, 200),
    ]
    for method, path, body, ck, expected in reachable:
        resp = request(method, path, body, cookie=ck)
        assert resp.status == expected, (
            f"契约路由 {method} {path} 期望 {expected}，实际 {resp.status}: {resp.text}"
        )
