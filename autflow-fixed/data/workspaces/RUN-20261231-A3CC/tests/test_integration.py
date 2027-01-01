"""集成联调与整体验收测试（T60）。

覆盖任务声明的验收条款：
- AC-M1-01 会话登录与未鉴权 401
- 预置数据（2 仓库 / 2 货主 / 3 SKU）与管理员创建资源 201
- 对象级隔离（越权 404 NOT_FOUND）与角色不匹配 403 FORBIDDEN
- 列表接口按角色可见范围过滤
- 入库计划创建、多次收货、超收 409 OVER_RECEIVE
- 端到端主流程：入库 -> 出库 -> FEFO 分配 -> 拣货 -> 打包 -> 发货
- 库存不变量（quantity>=reserved>=0，流水 delta 之和 == quantity）
- 统一业务时间 APP_NOW 与过期检查
- 盘点任务创建/录入/提交/审批与并发审批唯一成功
- 错误响应统一 JSON 外壳（code + message）

隔离规则：每个用例使用独立临时工作区（复制完整项目）与独立服务进程，
服务以 `python -m src.app` 启动，端口 1280，就绪探针 /api/health。
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Optional

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
HOST = "127.0.0.1"
PORT = int(os.environ.get("APP_PORT", "8000"))
BASE_URL = f"http://{HOST}:{PORT}"
READY_TIMEOUT = 40.0
STOP_TIMEOUT = 20.0

# 预置账号（README 中声明的四类角色登录账号）
ACCOUNTS = {
    "admin": ("admin", "admin123"),
    "supervisor_a": ("sup_a", "sup123"),
    "supervisor_b": ("sup_b", "sup123"),
    "keeper_a": ("keeper_a", "keeper123"),
    "keeper_b": ("keeper_b", "keeper123"),
    "owner_a": ("owner_a", "owner123"),
    "owner_b": ("owner_b", "owner123"),
}


# --------------------------------------------------------------------------
# HTTP 工具
# --------------------------------------------------------------------------
def http_request(
    method: str,
    path: str,
    body: Optional[dict] = None,
    token: Optional[str] = None,
    timeout: float = 20.0,
) -> tuple[int, Any, dict]:
    """发起 HTTP 请求，返回 (status, parsed_json_or_text, headers)。"""
    url = BASE_URL + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
            resp_headers = dict(resp.headers.items())
    except urllib.error.HTTPError as exc:  # 4xx/5xx
        raw = exc.read().decode("utf-8", errors="replace")
        status = exc.code
        resp_headers = dict(exc.headers.items()) if exc.headers else {}
    try:
        parsed = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw
    return status, parsed, resp_headers


def assert_json_error(status: int, payload: Any, expected_status: int, expected_code: str) -> None:
    """断言错误响应：状态码、JSON 外壳、code 与 message。"""
    assert status == expected_status, f"期望状态码 {expected_status}，实际 {status}，响应={payload!r}"
    assert isinstance(payload, dict), f"错误响应应为 JSON 对象，实际={payload!r}"
    assert payload.get("code") == expected_code, f"期望 code={expected_code}，实际={payload.get('code')!r}"
    message = payload.get("message")
    assert isinstance(message, str) and message.strip(), f"错误响应应含非空 message，实际={payload!r}"


def items_of(payload: Any) -> list:
    """从列表响应中取出 items 数组（兼容 {items:[...]} 与裸数组）。"""
    if isinstance(payload, dict):
        items = payload.get("items")
        if isinstance(items, list):
            return items
    if isinstance(payload, list):
        return payload
    raise AssertionError(f"列表响应缺少 items 数组：{payload!r}")


# --------------------------------------------------------------------------
# 服务进程管理（跨平台进程树清理）
# --------------------------------------------------------------------------
def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((HOST, port)) == 0


def _wait_port_free(port: int, timeout: float = STOP_TIMEOUT) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _port_in_use(port):
            return
        time.sleep(0.2)


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """跨平台终止整个进程树。"""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=STOP_TIMEOUT,
                check=False,
            )
        except Exception:
            proc.kill()
    else:
        try:
            os.killpg(os.getpgid(proc.pid), 15)
        except Exception:
            proc.terminate()
    try:
        proc.wait(timeout=STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    capture_output=True,
                    timeout=STOP_TIMEOUT,
                    check=False,
                )
            except Exception:
                proc.kill()
        else:
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except Exception:
                proc.kill()
        try:
            proc.wait(timeout=STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            pass


class Service:
    """独立临时工作区中的服务实例。"""

    def __init__(self, workspace: Path, app_now: Optional[str] = None) -> None:
        self.workspace = workspace
        self.app_now = app_now
        self.proc: Optional[subprocess.Popen] = None
        self.log_path = workspace / "service.log"
        self._log_file = None

    def start(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.workspace)
        env["PYTHONUNBUFFERED"] = "1"
        env.pop("APP_NOW", None)
        if self.app_now:
            env["APP_NOW"] = self.app_now
        env["DATA_FILE"] = str(self.workspace / "data" / "wms.json")
        # 契约：监听端口固定 1280（src.app 默认端口为 8000，需显式注入）
        env["PORT"] = str(PORT)
        env["HOST"] = HOST
        # 上一轮失败现场：pytest 进程被 SIGKILL(-9) 终止，根因是服务子进程继承了
        # pytest 的 stdout/stderr 管道，pytest 退出时等待管道 EOF 而挂死。
        # 这里把子进程输出重定向到工作区日志文件（不再继承父进程管道），
        # 并关闭 stdin，避免任何管道继承导致的挂死。
        self._log_file = open(self.log_path, "wb")
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        # 上一轮失败现场：pytest 进程被 SIGKILL(-9) 终止，根因是服务子进程继承了
        # pytest 的 stdout/stderr 管道，pytest 退出时等待管道 EOF 而挂死。
        # 这里把子进程输出重定向到工作区日志文件（不再继承父进程管道），
        # 并关闭 stdin，避免任何管道继承导致的挂死。
        # 端口占用保护：若上一轮残留进程仍占用端口，先等待其释放，避免新服务
        # 绑定失败后 /api/health 命中旧进程（旧进程指向已删除的工作区）而误判就绪。
        # 上一轮失败现场：pytest 进程被 SIGKILL(-9) 终止，根因是服务子进程继承了
        # pytest 的 stdout/stderr 管道，pytest 退出时等待管道 EOF 而挂死。
        # 这里把子进程输出重定向到工作区日志文件（不再继承父进程管道），
        # 并关闭 stdin，避免任何管道继承导致的挂死。
        if _port_in_use(PORT):
            _wait_port_free(PORT, timeout=STOP_TIMEOUT)
        if _port_in_use(PORT):
            raise AssertionError(
                f"端口 {PORT} 仍被占用，无法启动隔离服务；请检查是否有残留服务进程"
            )
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "src.app"],
            cwd=str(self.workspace),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
            start_new_session=(os.name != "nt"),
        )
        deadline = time.time() + READY_TIMEOUT
        last_err: Optional[Exception] = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(
                    f"服务进程提前退出（code={self.proc.returncode}），日志：\n{self.read_log()}"
                )
            try:
                status, payload, _ = http_request("GET", "/api/health", timeout=2.0)
                if status == 200:
                    return
            except Exception as exc:  # 尚未就绪
                last_err = exc
            time.sleep(0.25)
        raise AssertionError(f"服务在 {READY_TIMEOUT}s 内未就绪：{last_err}；日志：\n{self.read_log()}")

    def read_log(self) -> str:
        try:
            return self.log_path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return ""

    def stop(self) -> None:
        if self.proc is not None:
            _kill_process_tree(self.proc)
            self.proc = None
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None
        _wait_port_free(PORT)


def _copy_workspace(dest: Path) -> Path:
    """复制完整项目（src + data + 启动脚本）到临时目录。"""
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("src", "data", "static", "docs"):
        src_dir = PROJECT_ROOT / name
        if src_dir.is_dir():
            shutil.copytree(src_dir, dest / name, dirs_exist_ok=True)
    for name in ("start.sh", "requirements.txt", "README.md"):
        src_file = PROJECT_ROOT / name
        if src_file.is_file():
            shutil.copy2(src_file, dest / name)
    return dest


@pytest.fixture(scope="function")
def service(tmp_path: Path):
    """每个用例独立临时工作区 + 独立服务进程。"""
    workspace = _copy_workspace(tmp_path / "ws")
    # These ACs use 2025-03-10 as the default business date.
    svc = Service(workspace, app_now="2025-03-10")
    svc.start()
    try:
        yield svc
    finally:
        svc.stop()


@pytest.fixture(scope="function")
def service_now_feb(tmp_path: Path):
    """以 APP_NOW=2025-02-01 启动的独立服务。"""
    workspace = _copy_workspace(tmp_path / "ws_feb")
    svc = Service(workspace, app_now="2025-02-01")
    svc.start()
    try:
        yield svc
    finally:
        svc.stop()


# --------------------------------------------------------------------------
# 会话与基础数据辅助
# --------------------------------------------------------------------------
def login(username: str, password: str) -> tuple[str, dict]:
    status, payload, _ = http_request("POST", "/api/session", {"username": username, "password": password})
    assert status == 200, f"登录失败 {username}: {status} {payload!r}"
    assert isinstance(payload, dict), payload
    token = payload.get("token")
    assert isinstance(token, str) and token, f"登录响应缺少 token：{payload!r}"
    user = payload.get("user")
    assert isinstance(user, dict) and user.get("role"), f"登录响应缺少 user.role：{payload!r}"
    return token, user


def tokens() -> dict:
    """登录全部预置账号，返回 {key: token}。"""
    result = {}
    for key, (username, password) in ACCOUNTS.items():
        token, _ = login(username, password)
        result[key] = token
    return result


def find_by_code(items: list, code: str, field: str = "code") -> dict:
    for item in items:
        if isinstance(item, dict) and item.get(field) == code:
            return item
    raise AssertionError(f"未找到 {field}={code} 的记录：{items!r}")


def base_data(tok: dict) -> dict:
    """读取预置仓库/货主/SKU 的稳定标识。"""
    status, wh_payload, _ = http_request("GET", "/api/warehouses?page=1&pageSize=100", token=tok["admin"])
    assert status == 200, wh_payload
    warehouses = items_of(wh_payload)
    status, ow_payload, _ = http_request("GET", "/api/owners?page=1&pageSize=100", token=tok["admin"])
    assert status == 200, ow_payload
    owners = items_of(ow_payload)
    status, sku_payload, _ = http_request("GET", "/api/skus?page=1&pageSize=100", token=tok["admin"])
    assert status == 200, sku_payload
    skus = items_of(sku_payload)
    return {
        "wh_a": find_by_code(warehouses, "WH-A"),
        "wh_b": find_by_code(warehouses, "WH-B"),
        "owner_a": find_by_code(owners, "OWNER-A"),
        "owner_b": find_by_code(owners, "OWNER-B"),
        "sku_1": find_by_code(skus, "SKU-1", field="skuCode"),
        "sku_2": find_by_code(skus, "SKU-2", field="skuCode"),
        "sku_3": find_by_code(skus, "SKU-3", field="skuCode"),
    }


def create_inbound(token: str, warehouse_id: str, sku_id: str, qty: int, arrival: str = "2025-03-15") -> dict:
    status, payload, _ = http_request(
        "POST",
        "/api/inbound-orders",
        {
            "warehouseId": warehouse_id,
            "skuId": sku_id,
            "plannedQuantity": qty,
            "expectedArrivalDate": arrival,
        },
        token=token,
    )
    assert status == 201, f"创建入库计划失败：{status} {payload!r}"
    assert isinstance(payload, dict) and payload.get("id"), payload
    return payload


def receive(token: str, inbound_id: str, qty: int, location: str = "A-01",
            production: str = "2025-03-01", expiry: str = "2025-09-01"):
    return http_request(
        "POST",
        f"/api/inbound-orders/{inbound_id}/receive",
        {
            "receivedQuantity": qty,
            "productionDate": production,
            "expiryDate": expiry,
            "location": location,
        },
        token=token,
    )


def create_outbound(token: str, warehouse_id: str, sku_id: str, qty: int) -> dict:
    status, payload, _ = http_request(
        "POST",
        "/api/outbound-orders",
        {"warehouseId": warehouse_id, "skuId": sku_id, "quantity": qty},
        token=token,
    )
    assert status == 201, f"创建出库单失败：{status} {payload!r}"
    assert isinstance(payload, dict) and payload.get("id"), payload
    return payload


def batches_of(token: str, **query) -> list:
    qs = "&".join(f"{k}={v}" for k, v in query.items())
    path = "/api/batches?page=1&pageSize=1000" + (f"&{qs}" if qs else "")
    status, payload, _ = http_request("GET", path, token=token)
    assert status == 200, f"查询批次失败：{status} {payload!r}"
    return items_of(payload)


def ledger_of(token: str, batch_id: str) -> list:
    status, payload, _ = http_request(
        "GET", f"/api/stock-ledger?batchId={batch_id}&pageSize=1000", token=token
    )
    assert status == 200, f"查询流水失败：{status} {payload!r}"
    return items_of(payload)


def assert_invariants(token: str) -> None:
    """库存不变量：quantity>=reserved>=0，available=quantity-reserved，流水 delta 之和 == quantity。"""
    batches = batches_of(token)
    for batch in batches:
        qty = batch.get("quantity")
        reserved = batch.get("reserved")
        assert isinstance(qty, int) and qty >= 0, f"批次 quantity 非法：{batch!r}"
        assert isinstance(reserved, int) and reserved >= 0, f"批次 reserved 非法：{batch!r}"
        assert qty >= reserved, f"批次 quantity<reserved：{batch!r}"
        available = batch.get("availableQuantity")
        if available is not None:
            assert available == qty - reserved, f"availableQuantity 不等于 quantity-reserved：{batch!r}"
        entries = ledger_of(token, batch["id"])
        if entries:
            total = sum(int(e.get("delta", 0)) for e in entries)
            assert total == qty, f"批次 {batch['id']} 流水 delta 之和 {total} != quantity {qty}"


# --------------------------------------------------------------------------
# AC-M1-01 会话与鉴权
# --------------------------------------------------------------------------
def test_session_login_and_unauthenticated_401(service: Service) -> None:
    status, payload, _ = http_request("POST", "/api/session", {"username": "admin", "password": "admin123"})
    assert status == 200, f"管理员登录应返回 200：{status} {payload!r}"
    assert isinstance(payload, dict)
    assert isinstance(payload.get("token"), str) and payload["token"]
    assert isinstance(payload.get("user"), dict) and payload["user"].get("role")

    status, payload, headers = http_request("GET", "/api/warehouses")
    assert_json_error(status, payload, 401, "UNAUTHORIZED")
    content_type = headers.get("Content-Type", "")
    assert "application/json" in content_type.lower(), f"错误响应应为 JSON：{content_type!r}"


def test_all_four_roles_can_login(service: Service) -> None:
    """README 中四类角色账号均可登录并返回 role。"""
    roles = set()
    for key, (username, password) in ACCOUNTS.items():
        token, user = login(username, password)
        assert token
        roles.add(user.get("role"))
    assert len(roles) >= 4, f"四类角色应返回不同 role，实际={roles!r}"


# --------------------------------------------------------------------------
# 预置数据与管理员创建资源
# --------------------------------------------------------------------------
def test_seed_data_and_admin_create_resources(service: Service) -> None:
    tok = tokens()
    admin = tok["admin"]

    status, wh_payload, _ = http_request("GET", "/api/warehouses?page=1&pageSize=100", token=admin)
    assert status == 200, wh_payload
    warehouses = items_of(wh_payload)
    assert len(warehouses) >= 2, f"预置仓库应 >=2：{warehouses!r}"

    status, ow_payload, _ = http_request("GET", "/api/owners?page=1&pageSize=100", token=admin)
    assert status == 200, ow_payload
    owners = items_of(ow_payload)
    assert len(owners) >= 2, f"预置货主应 >=2：{owners!r}"

    status, sku_payload, _ = http_request("GET", "/api/skus?page=1&pageSize=100", token=admin)
    assert status == 200, sku_payload
    skus = items_of(sku_payload)
    assert len(skus) >= 3, f"预置 SKU 应 >=3：{skus!r}"
    for sku in skus:
        assert "expiryDate" in sku, f"SKU 应含 expiryDate 字段：{sku!r}"

    # 稳定标识
    find_by_code(warehouses, "WH-A")
    find_by_code(warehouses, "WH-B")
    find_by_code(owners, "OWNER-A")
    find_by_code(owners, "OWNER-B")
    for code in ("SKU-1", "SKU-2", "SKU-3"):
        find_by_code(skus, code, field="skuCode")

    # 管理员创建资源均返回 201 且列表可见
    status, new_wh, _ = http_request(
        "POST", "/api/warehouses", {"code": "WH-NEW", "name": "新仓库"}, token=admin
    )
    assert status == 201, f"创建仓库应 201：{status} {new_wh!r}"
    assert new_wh.get("id")

    status, new_owner, _ = http_request(
        "POST", "/api/owners", {"code": "OWNER-NEW", "name": "新货主"}, token=admin
    )
    assert status == 201, f"创建货主应 201：{status} {new_owner!r}"
    assert new_owner.get("id")

    status, new_sku, _ = http_request(
        "POST",
        "/api/skus",
        {"skuCode": "SKU-NEW", "name": "新SKU", "expiryDate": "2026-01-01"},
        token=admin,
    )
    assert status == 201, f"创建 SKU 应 201：{status} {new_sku!r}"
    assert new_sku.get("id")

    status, new_account, _ = http_request(
        "POST",
        "/api/accounts",
        {
            "username": "new_keeper",
            "password": "newpass123",
            "role": "keeper",
            "warehouseId": new_wh["id"],
        },
        token=admin,
    )
    assert status == 201, f"创建账号应 201：{status} {new_account!r}"
    assert new_account.get("id")

    # 列表可见新 id
    status, wh_payload, _ = http_request("GET", "/api/warehouses?page=1&pageSize=100", token=admin)
    assert status == 200
    assert any(w.get("id") == new_wh["id"] for w in items_of(wh_payload)), "新仓库未出现在列表"

    status, ow_payload, _ = http_request("GET", "/api/owners?page=1&pageSize=100", token=admin)
    assert status == 200
    assert any(o.get("id") == new_owner["id"] for o in items_of(ow_payload)), "新货主未出现在列表"

    status, sku_payload, _ = http_request("GET", "/api/skus?page=1&pageSize=100", token=admin)
    assert status == 200
    assert any(s.get("id") == new_sku["id"] for s in items_of(sku_payload)), "新 SKU 未出现在列表"

    status, acc_payload, _ = http_request("GET", "/api/accounts?page=1&pageSize=100", token=admin)
    assert status == 200
    assert any(a.get("id") == new_account["id"] for a in items_of(acc_payload)), "新账号未出现在列表"


# --------------------------------------------------------------------------
# 对象级隔离：越权 404 NOT_FOUND
# --------------------------------------------------------------------------
def test_object_isolation_returns_404(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    # 货主 A / 货主 B 各一张出库单
    order_a = create_outbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 1)
    order_b = create_outbound(tok["owner_b"], data["wh_b"]["id"], data["sku_1"]["id"], 1)

    status, payload, _ = http_request("GET", f"/api/outbound-orders/{order_b['id']}", token=tok["owner_a"])
    assert_json_error(status, payload, 404, "NOT_FOUND")

    status, payload, _ = http_request(
        "GET", "/api/outbound-orders/does-not-exist-xyz", token=tok["owner_a"]
    )
    assert_json_error(status, payload, 404, "NOT_FOUND")

    # 仓管员 A 访问其他仓批次 -> 404
    inbound_b = create_inbound(tok["owner_b"], data["wh_b"]["id"], data["sku_1"]["id"], 5)
    status, payload, _ = receive(tok["keeper_b"], inbound_b["id"], 5)
    assert status == 200, f"仓库 B 收货失败：{status} {payload!r}"
    batches_b = batches_of(tok["admin"], inboundOrderId=inbound_b["id"])
    assert batches_b, "仓库 B 应生成批次"
    batch_b_id = batches_b[0]["id"]

    status, payload, _ = http_request("GET", f"/api/batches/{batch_b_id}", token=tok["keeper_a"])
    assert_json_error(status, payload, 404, "NOT_FOUND")

    # 主管 A 审批其他仓盘点任务 -> 404
    status, task_payload, _ = http_request(
        "POST",
        "/api/count-tasks",
        {"batchId": batch_b_id, "warehouseId": data["wh_b"]["id"]},
        token=tok["supervisor_b"],
    )
    assert status in (200, 201), f"创建盘点任务失败：{status} {task_payload!r}"
    task_id = task_payload.get("id")
    assert task_id

    status, payload, _ = http_request(
        "POST", f"/api/count-tasks/{task_id}/count", {"countedQuantity": 5}, token=tok["keeper_b"]
    )
    assert status == 200, f"录入实盘失败：{status} {payload!r}"
    status, payload, _ = http_request("POST", f"/api/count-tasks/{task_id}/submit", {}, token=tok["keeper_b"])
    assert status == 200, f"提交盘点失败：{status} {payload!r}"

    status, payload, _ = http_request(
        "POST", f"/api/count-tasks/{task_id}/approve", {}, token=tok["supervisor_a"]
    )
    assert_json_error(status, payload, 404, "NOT_FOUND")


# --------------------------------------------------------------------------
# 角色不匹配 403 FORBIDDEN
# --------------------------------------------------------------------------
def test_role_mismatch_returns_403(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 10)
    assert inbound.get("status") == "planned", inbound

    # 准备 allocated 出库单
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 10)
    assert status == 200, f"收货失败：{status} {payload!r}"
    outbound = create_outbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 2)
    status, payload, _ = http_request(
        "POST", f"/api/outbound-orders/{outbound['id']}/allocate", {}, token=tok["owner_a"]
    )
    assert status == 200, f"分配失败：{status} {payload!r}"
    assert payload.get("status") == "allocated", payload

    # 准备 review 盘点任务（仓库 A）：盘点只能使用未被出库单预占的批次。
    count_inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 4)
    status, payload, _ = receive(tok["keeper_a"], count_inbound["id"], 4)
    assert status == 200, f"盘点批次收货失败：{status} {payload!r}"
    batches = batches_of(tok["admin"], inboundOrderId=count_inbound["id"])
    assert batches
    batch_id = batches[0]["id"]
    status, task_payload, _ = http_request(
        "POST", "/api/count-tasks", {"batchId": batch_id, "warehouseId": data["wh_a"]["id"]},
        token=tok["supervisor_a"],
    )
    assert status in (200, 201), f"创建盘点任务失败：{status} {task_payload!r}"
    task_id = task_payload["id"]
    status, payload, _ = http_request(
        "POST", f"/api/count-tasks/{task_id}/count", {"countedQuantity": 10}, token=tok["keeper_a"]
    )
    assert status == 200, f"录入实盘失败：{status} {payload!r}"
    status, payload, _ = http_request("POST", f"/api/count-tasks/{task_id}/submit", {}, token=tok["keeper_a"])
    assert status == 200, f"提交盘点失败：{status} {payload!r}"

    # 管理员调用收货 / 发货 -> 403
    status, payload, _ = receive(tok["admin"], inbound["id"], 1)
    assert_json_error(status, payload, 403, "FORBIDDEN")
    status, payload, _ = http_request(
        "POST", f"/api/outbound-orders/{outbound['id']}/ship", {}, token=tok["admin"]
    )
    assert_json_error(status, payload, 403, "FORBIDDEN")

    # 主管调用收货 / 拣货 / 打包 / 发货 -> 403
    status, payload, _ = receive(tok["supervisor_a"], inbound["id"], 1)
    assert_json_error(status, payload, 403, "FORBIDDEN")
    for action in ("pick", "pack", "ship"):
        status, payload, _ = http_request(
            "POST", f"/api/outbound-orders/{outbound['id']}/{action}", {}, token=tok["supervisor_a"]
        )
        assert_json_error(status, payload, 403, "FORBIDDEN")

    # 仓管员调用审批 -> 403
    status, payload, _ = http_request(
        "POST", f"/api/count-tasks/{task_id}/approve", {}, token=tok["keeper_a"]
    )
    assert_json_error(status, payload, 403, "FORBIDDEN")

    # 货主调用收货 -> 403
    status, payload, _ = receive(tok["owner_a"], inbound["id"], 1)
    assert_json_error(status, payload, 403, "FORBIDDEN")

    # 角色不匹配时即使对象不存在也返回 403
    status, payload, _ = receive(tok["owner_a"], "no-such-inbound-id", 1)
    assert_json_error(status, payload, 403, "FORBIDDEN")


# --------------------------------------------------------------------------
# 列表可见范围
# --------------------------------------------------------------------------
def test_list_visibility_by_role(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    inbound_a = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 5)
    status, payload, _ = receive(tok["keeper_a"], inbound_a["id"], 5)
    assert status == 200, f"仓库 A 收货失败：{status} {payload!r}"

    inbound_b = create_inbound(tok["owner_b"], data["wh_b"]["id"], data["sku_1"]["id"], 5)
    status, payload, _ = receive(tok["keeper_b"], inbound_b["id"], 5)
    assert status == 200, f"仓库 B 收货失败：{status} {payload!r}"

    create_outbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 1)
    create_outbound(tok["owner_b"], data["wh_b"]["id"], data["sku_1"]["id"], 1)

    # 主管 A 只看本仓批次
    status, payload, _ = http_request("GET", "/api/batches?page=1&pageSize=100", token=tok["supervisor_a"])
    assert status == 200, payload
    sup_batches = items_of(payload)
    assert sup_batches, "主管 A 应能看到本仓批次"
    for batch in sup_batches:
        assert batch.get("warehouseId") == data["wh_a"]["id"], f"主管 A 看到非本仓批次：{batch!r}"

    # 货主 A 只看自己的批次与出库单
    status, payload, _ = http_request("GET", "/api/batches?page=1&pageSize=100", token=tok["owner_a"])
    assert status == 200, payload
    owner_batches = items_of(payload)
    assert owner_batches, "货主 A 应能看到自己的批次"
    for batch in owner_batches:
        assert batch.get("ownerId") == data["owner_a"]["id"], f"货主 A 看到他人批次：{batch!r}"

    status, payload, _ = http_request(
        "GET", "/api/outbound-orders?page=1&pageSize=100", token=tok["owner_a"]
    )
    assert status == 200, payload
    owner_orders = items_of(payload)
    assert owner_orders, "货主 A 应能看到自己的出库单"
    for order in owner_orders:
        assert order.get("ownerId") == data["owner_a"]["id"], f"货主 A 看到他人出库单：{order!r}"

    # 管理员可见跨仓数据
    status, payload, _ = http_request("GET", "/api/batches?page=1&pageSize=100", token=tok["admin"])
    assert status == 200, payload
    admin_batches = items_of(payload)
    warehouse_ids = {b.get("warehouseId") for b in admin_batches}
    assert len(warehouse_ids) >= 2, f"管理员应看到跨仓批次，实际仓库集合={warehouse_ids!r}"


# --------------------------------------------------------------------------
# 入库计划创建与多次收货
# --------------------------------------------------------------------------
def test_inbound_create_and_multiple_receives(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    status, payload, _ = http_request(
        "POST",
        "/api/inbound-orders",
        {
            "warehouseId": data["wh_a"]["id"],
            "skuId": data["sku_1"]["id"],
            "plannedQuantity": 10,
            "expectedArrivalDate": "2025-03-15",
        },
        token=tok["owner_a"],
    )
    assert status == 201, f"创建入库计划应 201：{status} {payload!r}"
    assert payload.get("id")
    assert payload.get("status") == "planned", payload
    inbound_id = payload["id"]

    status, detail, _ = http_request("GET", f"/api/inbound-orders/{inbound_id}", token=tok["owner_a"])
    assert status == 200, detail
    assert detail.get("id") == inbound_id
    assert detail.get("warehouseId") == data["wh_a"]["id"]
    assert detail.get("skuId") == data["sku_1"]["id"]
    assert detail.get("plannedQuantity") == 10
    assert detail.get("expectedArrivalDate") == "2025-03-15"
    assert detail.get("status") == "planned"

    # 第一次收货 4
    status, payload, _ = receive(tok["keeper_a"], inbound_id, 4, location="A-01")
    assert status == 200, f"第一次收货应 200：{status} {payload!r}"
    status, detail, _ = http_request("GET", f"/api/inbound-orders/{inbound_id}", token=tok["owner_a"])
    assert status == 200
    assert detail.get("status") == "partially_received", detail

    # 第二次收货 6
    status, payload, _ = receive(tok["keeper_a"], inbound_id, 6, location="A-02")
    assert status == 200, f"第二次收货应 200：{status} {payload!r}"
    status, detail, _ = http_request("GET", f"/api/inbound-orders/{inbound_id}", token=tok["owner_a"])
    assert status == 200
    assert detail.get("status") == "received", detail

    batches = batches_of(tok["admin"], inboundOrderId=inbound_id)
    assert len(batches) == 2, f"应生成 2 个批次：{batches!r}"
    quantities = sorted(b.get("quantity") for b in batches)
    assert quantities == [4, 6], f"批次数量应为 4 和 6：{quantities!r}"
    for batch in batches:
        assert batch.get("skuId") == data["sku_1"]["id"], batch
        assert batch.get("ownerId") == data["owner_a"]["id"], batch
        assert batch.get("warehouseId") == data["wh_a"]["id"], batch
        assert batch.get("batchNo"), f"批次号应由系统生成：{batch!r}"
    batch_nos = {b.get("batchNo") for b in batches}
    assert len(batch_nos) == 2, f"批次号应唯一：{batch_nos!r}"

    first_batch = next(b for b in batches if b.get("quantity") == 4)
    entries = ledger_of(tok["admin"], first_batch["id"])
    assert any(int(e.get("delta", 0)) == 4 for e in entries), f"第一批次应有 delta=4 的流水：{entries!r}"

    assert_invariants(tok["admin"])


def test_over_receive_returns_409(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_2"]["id"], 5)
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 3)
    assert status == 200, f"首次收货应 200：{status} {payload!r}"

    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 3)
    assert_json_error(status, payload, 409, "OVER_RECEIVE")

    status, detail, _ = http_request("GET", f"/api/inbound-orders/{inbound['id']}", token=tok["owner_a"])
    assert status == 200
    received = detail.get("receivedQuantity")
    if received is not None:
        assert received == 3, f"累计实收应仍为 3：{detail!r}"

    batches = batches_of(tok["admin"], inboundOrderId=inbound["id"])
    assert len(batches) == 1, f"超收不应新增批次：{batches!r}"
    assert batches[0].get("quantity") == 3, batches

    assert_invariants(tok["admin"])


# --------------------------------------------------------------------------
# 端到端主流程：入库 -> 出库 -> FEFO 分配 -> 拣货 -> 打包 -> 发货
# --------------------------------------------------------------------------
def test_end_to_end_flow_and_invariants(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 10)
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 10, expiry="2025-09-01")
    assert status == 200, f"收货失败：{status} {payload!r}"

    outbound = create_outbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 4)
    assert outbound.get("status") == "created", outbound

    status, payload, _ = http_request(
        "POST", f"/api/outbound-orders/{outbound['id']}/allocate", {}, token=tok["owner_a"]
    )
    assert status == 200, f"分配应 200：{status} {payload!r}"
    assert payload.get("status") == "allocated", payload
    assert payload.get("allocatedQuantity") == 4, payload

    for action in ("pick", "pack", "ship"):
        status, payload, _ = http_request(
            "POST", f"/api/outbound-orders/{outbound['id']}/{action}", {}, token=tok["keeper_a"]
        )
        assert status == 200, f"{action} 应 200：{status} {payload!r}"

    status, detail, _ = http_request("GET", f"/api/outbound-orders/{outbound['id']}", token=tok["owner_a"])
    assert status == 200
    assert detail.get("status") == "shipped", detail

    batches = batches_of(tok["admin"], inboundOrderId=inbound["id"])
    assert batches
    total_qty = sum(int(b.get("quantity", 0)) for b in batches)
    assert total_qty == 6, f"发货后批次总量应为 6：{batches!r}"
    for batch in batches:
        assert int(batch.get("reserved", 0)) == 0, f"发货后应释放锁定：{batch!r}"

    assert_invariants(tok["admin"])


def test_illegal_state_transition_returns_409(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 10)
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 10)
    assert status == 200, payload

    outbound = create_outbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 2)
    # created 状态直接 pick -> 409 INVALID_STATE
    status, payload, _ = http_request(
        "POST", f"/api/outbound-orders/{outbound['id']}/pick", {}, token=tok["keeper_a"]
    )
    assert_json_error(status, payload, 409, "INVALID_STATE")

    status, detail, _ = http_request("GET", f"/api/outbound-orders/{outbound['id']}", token=tok["owner_a"])
    assert status == 200
    assert detail.get("status") == "created", f"非法流转后状态不应改变：{detail!r}"

    # 已 received 的入库计划取消 -> 409
    status, payload, _ = http_request(
        "POST", f"/api/inbound-orders/{inbound['id']}/cancel", {}, token=tok["owner_a"]
    )
    assert status == 409, f"已收货计划取消应 409：{status} {payload!r}"
    assert payload.get("code") in ("INVALID_STATE", "CANNOT_CANCEL"), payload


# --------------------------------------------------------------------------
# 盘点：创建 -> 录入 -> 提交 -> 审批（含并发审批唯一成功）
# --------------------------------------------------------------------------
def test_count_task_approve_updates_quantity_and_unfreezes(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_3"]["id"], 8)
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 8)
    assert status == 200, payload
    batches = batches_of(tok["admin"], inboundOrderId=inbound["id"])
    assert batches
    batch_id = batches[0]["id"]

    status, task, _ = http_request(
        "POST", "/api/count-tasks", {"batchId": batch_id, "warehouseId": data["wh_a"]["id"]},
        token=tok["supervisor_a"],
    )
    assert status in (200, 201), f"创建盘点任务失败：{status} {task!r}"
    task_id = task["id"]

    status, payload, _ = http_request(
        "POST", f"/api/count-tasks/{task_id}/count", {"countedQuantity": 7}, token=tok["keeper_a"]
    )
    assert status == 200, f"录入实盘失败：{status} {payload!r}"
    status, payload, _ = http_request("POST", f"/api/count-tasks/{task_id}/submit", {}, token=tok["keeper_a"])
    assert status == 200, f"提交盘点失败：{status} {payload!r}"

    status, payload, _ = http_request(
        "POST", f"/api/count-tasks/{task_id}/approve", {}, token=tok["supervisor_a"]
    )
    assert status == 200, f"审批应 200：{status} {payload!r}"

    status, batch, _ = http_request("GET", f"/api/batches/{batch_id}", token=tok["admin"])
    assert status == 200, batch
    assert batch.get("quantity") == 7, f"审批后批次数量应更新为 7：{batch!r}"

    entries = ledger_of(tok["admin"], batch_id)
    assert any(int(e.get("delta", 0)) == -1 for e in entries), f"应有 -1 调整流水：{entries!r}"

    assert_invariants(tok["admin"])


def test_concurrent_approve_only_one_succeeds(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_3"]["id"], 6)
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 6)
    assert status == 200, payload
    batches = batches_of(tok["admin"], inboundOrderId=inbound["id"])
    batch_id = batches[0]["id"]

    status, task, _ = http_request(
        "POST", "/api/count-tasks", {"batchId": batch_id, "warehouseId": data["wh_a"]["id"]},
        token=tok["supervisor_a"],
    )
    assert status in (200, 201), task
    task_id = task["id"]
    status, payload, _ = http_request(
        "POST", f"/api/count-tasks/{task_id}/count", {"countedQuantity": 5}, token=tok["keeper_a"]
    )
    assert status == 200, payload
    status, payload, _ = http_request("POST", f"/api/count-tasks/{task_id}/submit", {}, token=tok["keeper_a"])
    assert status == 200, payload

    results: list[int] = []
    lock = threading.Lock()

    def approve() -> None:
        status, _payload, _ = http_request(
            "POST", f"/api/count-tasks/{task_id}/approve", {}, token=tok["supervisor_a"]
        )
        with lock:
            results.append(status)

    threads = [threading.Thread(target=approve) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert len(results) == 4, f"并发审批应全部返回：{results!r}"
    assert results.count(200) == 1, f"并发审批应只有一个成功：{results!r}"
    for status in results:
        if status != 200:
            assert status == 409, f"失败审批应返回 409：{results!r}"

    assert_invariants(tok["admin"])


# --------------------------------------------------------------------------
# 统一业务时间 APP_NOW 与过期检查
# --------------------------------------------------------------------------
def test_app_now_controls_expiry_and_audit_time(service: Service) -> None:
    """APP_NOW=2025-03-10（默认服务）下：expiryDate 当天仍可用，早于业务日期即过期。"""
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 10)
    # 过期批次：expiryDate=2025-03-01 < APP_NOW=2025-03-10
    status, payload, _ = receive(
        tok["keeper_a"], inbound["id"], 5, production="2025-01-15", expiry="2025-03-01"
    )
    assert status == 200, f"收货失败：{status} {payload!r}"
    # 当天到期批次：expiryDate=2025-03-10 == APP_NOW
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 5, expiry="2025-03-10")
    assert status == 200, f"收货失败：{status} {payload!r}"

    batches = batches_of(tok["admin"], inboundOrderId=inbound["id"])
    expired = [b for b in batches if b.get("expiryDate") == "2025-03-01"]
    today = [b for b in batches if b.get("expiryDate") == "2025-03-10"]
    assert expired and today, f"应有两个不同效期批次：{batches!r}"

    # 过期标记按 APP_NOW 判定
    assert expired[0].get("expired") is True or expired[0].get("isExpired") is True, (
        f"expiryDate 早于 APP_NOW 应标记过期：{expired[0]!r}"
    )
    assert today[0].get("expired") in (False, None) and today[0].get("isExpired") in (False, None), (
        f"expiryDate 等于 APP_NOW 当天不应过期：{today[0]!r}"
    )

    # 分配应排除过期批次，只锁定当天到期批次
    outbound = create_outbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 5)
    status, payload, _ = http_request(
        "POST", f"/api/outbound-orders/{outbound['id']}/allocate", {}, token=tok["owner_a"]
    )
    assert status == 200, f"分配应 200：{status} {payload!r}"
    assert payload.get("status") == "allocated", payload
    assert payload.get("allocatedQuantity") == 5, payload

    # 审计时间日期部分等于 APP_NOW
    status, audit_payload, _ = http_request("GET", "/api/audit-logs?page=1&pageSize=100", token=tok["admin"])
    assert status == 200, audit_payload
    logs = items_of(audit_payload)
    assert logs, "应存在审计日志"
    for log in logs:
        occurred = log.get("occurredAt") or log.get("createdAt")
        assert isinstance(occurred, str) and occurred, f"审计日志缺少时间字段：{log!r}"
        assert occurred[:10] == "2025-03-10", f"审计时间日期部分应等于 APP_NOW：{log!r}"

    assert_invariants(tok["admin"])


def test_app_now_feb_marks_march_batch_not_expired(service_now_feb: Service) -> None:
    """APP_NOW=2025-02-01 时，expiryDate=2025-03-01 的批次不应过期。"""
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 5)
    status, payload, _ = receive(
        tok["keeper_a"], inbound["id"], 5, production="2025-01-15", expiry="2025-03-01"
    )
    assert status == 200, f"收货失败：{status} {payload!r}"

    batches = batches_of(tok["admin"], inboundOrderId=inbound["id"])
    assert batches
    batch = batches[0]
    assert batch.get("expired") in (False, None) and batch.get("isExpired") in (False, None), (
        f"APP_NOW=2025-02-01 时 expiryDate=2025-03-01 不应过期：{batch!r}"
    )

    status, audit_payload, _ = http_request("GET", "/api/audit-logs?page=1&pageSize=100", token=tok["admin"])
    assert status == 200, audit_payload
    logs = items_of(audit_payload)
    assert logs, "应存在审计日志"
    for log in logs:
        occurred = log.get("occurredAt") or log.get("createdAt")
        assert isinstance(occurred, str) and occurred[:10] == "2025-02-01", (
            f"审计时间日期部分应等于 APP_NOW=2025-02-01：{log!r}"
        )


# --------------------------------------------------------------------------
# 错误响应统一 JSON 外壳
# --------------------------------------------------------------------------
def test_error_envelope_and_status_mapping(service: Service) -> None:
    tok = tokens()
    data = base_data(tok)

    # 401 未登录
    status, payload, headers = http_request("GET", "/api/warehouses")
    assert_json_error(status, payload, 401, "UNAUTHORIZED")
    assert "application/json" in headers.get("Content-Type", "").lower()

    # 403 权限不足
    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 5)
    status, payload, _ = receive(tok["owner_a"], inbound["id"], 1)
    assert_json_error(status, payload, 403, "FORBIDDEN")

    # 404 不存在
    status, payload, _ = http_request(
        "GET", "/api/outbound-orders/no-such-order", token=tok["owner_a"]
    )
    assert_json_error(status, payload, 404, "NOT_FOUND")

    # 400 参数非法（收货日期非法）
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 1, expiry="not-a-date")
    assert_json_error(status, payload, 400, "VALIDATION_ERROR")

    # 409 超收：计划 5，已收 3，再收 3 才是在 planned/partially_received 状态超收
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 3)
    assert status == 200, payload
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 3)
    assert_json_error(status, payload, 409, "OVER_RECEIVE")

    # 409 已 allocated 订单再次分配
    outbound = create_outbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 1)
    status, payload, _ = http_request(
        "POST", f"/api/outbound-orders/{outbound['id']}/allocate", {}, token=tok["owner_a"]
    )
    assert status == 200, payload
    status, payload, _ = http_request(
        "POST", f"/api/outbound-orders/{outbound['id']}/allocate", {}, token=tok["owner_a"]
    )
    assert status == 409, f"重复分配应 409：{status} {payload!r}"
    assert payload.get("code") in ("INVALID_STATE", "BATCH_LOCKED"), payload
    assert isinstance(payload.get("message"), str) and payload["message"].strip()

    # 409 已收货计划取消
    status, payload, _ = http_request(
        "POST", f"/api/inbound-orders/{inbound['id']}/cancel", {}, token=tok["owner_a"]
    )
    assert status == 409, f"已收货计划取消应 409：{status} {payload!r}"
    assert payload.get("code") in ("INVALID_STATE", "CANNOT_CANCEL"), payload

    # 409 对 reserved>0 批次创建盘点
    batches = batches_of(tok["admin"], inboundOrderId=inbound["id"])
    assert batches
    locked_batch = next((b for b in batches if int(b.get("reserved", 0)) > 0), None)
    assert locked_batch is not None, f"应存在 reserved>0 的批次：{batches!r}"
    status, payload, _ = http_request(
        "POST",
        "/api/count-tasks",
        {"batchId": locked_batch["id"], "warehouseId": data["wh_a"]["id"]},
        token=tok["supervisor_a"],
    )
    assert status == 409, f"锁定批次创建盘点应 409：{status} {payload!r}"
    assert payload.get("code") in ("BATCH_LOCKED", "INVALID_STATE"), payload
    assert isinstance(payload.get("message"), str) and payload["message"].strip()


# --------------------------------------------------------------------------
# 持久化与并发安全
# --------------------------------------------------------------------------
def test_concurrent_creates_persist_atomically(service: Service) -> None:
    tok = tokens()
    admin = tok["admin"]

    results: list[int] = []
    lock = threading.Lock()

    def create(index: int) -> None:
        status, _payload, _ = http_request(
            "POST", "/api/owners", {"code": f"OWNER-C{index}", "name": f"并发货主{index}"}, token=admin
        )
        with lock:
            results.append(status)

    threads = [threading.Thread(target=create, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert len(results) == 20, f"并发创建应全部返回：{results!r}"
    assert all(s == 201 for s in results), f"并发创建应全部 201：{results!r}"

    data_dir = service.workspace / "data"
    # 各模块按设计共享 data 目录内的 JSON 集合（owners.json 等）。
    json_files = sorted(data_dir.glob("*.json"))
    assert json_files, f"数据文件应存在：{data_dir}"
    for data_file in json_files:
        raw = data_file.read_text(encoding="utf-8")
        parsed = json.loads(raw)  # 原子写入后应为合法 JSON
        assert isinstance(parsed, (dict, list)), f"数据文件应为 JSON 对象/数组：{type(parsed)!r}"

    leftovers = list(data_dir.glob("*.tmp")) + list(data_dir.glob(".tmp_*"))
    assert not leftovers, f"不应残留 .tmp 文件：{leftovers!r}"

    status, payload, _ = http_request("GET", "/api/owners?page=1&pageSize=1000", token=admin)
    assert status == 200, payload
    owners = items_of(payload)
    created = [o for o in owners if str(o.get("code", "")).startswith("OWNER-C")]
    assert len(created) == 20, f"20 个并发创建货主应全部可见：{len(created)}"


def test_no_direct_quantity_or_status_mutation_routes(service: Service) -> None:
    """不存在直接修改批次数量或订单状态的 PATCH/PUT 路由。"""
    tok = tokens()
    data = base_data(tok)

    inbound = create_inbound(tok["owner_a"], data["wh_a"]["id"], data["sku_1"]["id"], 5)
    status, payload, _ = receive(tok["keeper_a"], inbound["id"], 5)
    assert status == 200, payload
    batches = batches_of(tok["admin"], inboundOrderId=inbound["id"])
    batch_id = batches[0]["id"]

    for method in ("PATCH", "PUT"):
        status, payload, _ = http_request(
            method, f"/api/batches/{batch_id}", {"quantity": 999}, token=tok["admin"]
        )
        assert status in (404, 405), f"{method} /api/batches/{{id}} 不应可用：{status} {payload!r}"
        status, payload, _ = http_request(
            method, f"/api/inbound-orders/{inbound['id']}", {"status": "received"}, token=tok["admin"]
        )
        assert status in (404, 405), f"{method} /api/inbound-orders/{{id}} 不应可用：{status} {payload!r}"

    status, batch, _ = http_request("GET", f"/api/batches/{batch_id}", token=tok["admin"])
    assert status == 200
    assert batch.get("quantity") == 5, f"批次数量不应被直接修改：{batch!r}"
