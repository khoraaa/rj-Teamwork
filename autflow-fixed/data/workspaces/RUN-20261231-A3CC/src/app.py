"""应用装配与运行入口。

提供 HTTP 服务装配、路由分发、业务时钟注入与持久化数据文件配置。
"""
from __future__ import annotations



import json
import os
import re
import sys
import threading
import time
import urllib.parse
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

from src.api import fefo as fefo_api
from src.api import m1 as m1_api
from src.api import m2 as m2_api
from src.api import m4 as m4_api
from src.api import m6 as m6_api
from src.api import m7 as m7_api
from src.api import m9 as m9_api
from src.api.json import error_response, parse_json_body, success_response
from src import outbound_flow

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8000
DEFAULT_DATA_FILE = "data/wms.json"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def resolve_now(now: Optional[str] = None) -> str:
    """解析业务时钟：显式参数 > 环境变量 APP_NOW > 系统当前日期。"""
    if now:
        return now
    env_now = os.environ.get("APP_NOW", "").strip()
    if env_now:
        return env_now
    return date.today().isoformat()


def resolve_data_dir(data_file: Optional[str] = None) -> str:
    """解析数据目录：显式参数 > 环境变量 DATA_FILE > 默认值。"""
    path = data_file or os.environ.get("DATA_FILE", "").strip() or DEFAULT_DATA_FILE
    directory = os.path.dirname(os.path.abspath(path))
    if directory:
        os.makedirs(directory, exist_ok=True)
    return directory


def _normalize_path(path: str) -> str:
    parsed = urllib.parse.urlsplit(path)
    raw = parsed.path or "/"
    if len(raw) > 1 and raw.endswith("/"):
        raw = raw.rstrip("/")
    return raw


def _query_params(path: str) -> dict[str, str]:
    parsed = urllib.parse.urlsplit(path)
    result: dict[str, str] = {}
    for key, values in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items():
        if values:
            result[key] = values[0]
    return result


def _extract_actor(
    headers: Optional[dict[str, str]],
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> Optional[dict]:
    """从请求头中解析当前操作者信息（由 m1 会话令牌解析）。"""
    if not headers:
        return None
    lowered = {str(k).lower(): v for k, v in headers.items()}
    token = lowered.get("authorization") or lowered.get("x-auth-token") or lowered.get("token")
    if not token:
        return None
    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        return None
    try:
        actor = m1_api.authenticate(token, data_dir=data_dir, now=now)
    except Exception:
        return None
    if isinstance(actor, dict):
        # M1 的公开身份用 id；盘点等模块沿用 userId 字段名，这里兼容两种调用约定。
        actor = dict(actor)
        actor.setdefault("userId", actor.get("id"))
        return actor
    return None


def _actor_for(actor: Optional[dict], aliases: Optional[dict[str, str]] = None) -> Optional[dict]:
    """Adapter for modules whose role vocabulary differs from M1's four roles."""
    if not isinstance(actor, dict):
        return actor
    adapted = dict(actor)
    adapted["userId"] = adapted.get("userId") or adapted.get("id")
    role = str(adapted.get("role") or "")
    adapted["role"] = (aliases or {}).get(role, role)
    return adapted


def _is_m1_path(path: str) -> bool:
    """M1 只拥有基础数据与会话资源，不能吞掉后续业务模块的 /api 路径。"""
    if path == "/api/health":
        return True
    parts = path.strip("/").split("/")
    return len(parts) >= 2 and parts[0] == "api" and parts[1] in {
        "session",
        "warehouses",
        "owners",
        "skus",
        "accounts",
    }


def _json_list(data_dir: str, filename: str) -> list[dict[str, Any]]:
    """Read a persisted collection for the read-only dashboard counters."""
    try:
        with open(os.path.join(data_dir, filename), "r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError):
        return []
    if isinstance(value, dict):
        value = value.get("items", value.get("data", []))
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _dashboard_summary(actor: dict, data_dir: str, now: str) -> tuple[int, dict[str, Any]]:
    """Return the numeric cards consumed by the M9 dashboard page.

    Counters are scoped to the caller's warehouse / owner just like the list
    endpoints, so a supervisor cannot infer another warehouse's inventory.
    """
    role = str(actor.get("role") or "")
    warehouse_id = str(actor.get("warehouseId") or "")
    owner_id = str(actor.get("ownerId") or "")

    warehouses = _json_list(data_dir, "warehouses.json")
    owners = _json_list(data_dir, "owners.json")
    skus = _json_list(data_dir, "skus.json")
    accounts = _json_list(data_dir, "accounts.json")
    inbound = _json_list(data_dir, "inbound_orders.json")
    outbound = _json_list(data_dir, "outbound_orders.json")
    batches = _json_list(data_dir, "batches.json")
    ledger = _json_list(data_dir, "stock_ledger.json")
    audit = _json_list(data_dir, "audit_logs.json")
    try:
        with open(os.path.join(data_dir, "store.json"), "r", encoding="utf-8") as handle:
            store = json.load(handle)
    except (OSError, ValueError):
        store = {}
    count_tasks = store.get("countTasks", []) if isinstance(store, dict) else []
    if not isinstance(count_tasks, list):
        count_tasks = []
    count_tasks = [item for item in count_tasks if isinstance(item, dict)]

    if role in ("supervisor", "keeper"):
        inbound = [item for item in inbound if str(item.get("warehouseId") or "") == warehouse_id]
        outbound = [item for item in outbound if str(item.get("warehouseId") or "") == warehouse_id]
        batches = [item for item in batches if str(item.get("warehouseId") or "") == warehouse_id]
        ledger = [item for item in ledger if str(item.get("warehouseId") or "") == warehouse_id]
        audit = [item for item in audit if str(item.get("warehouseId") or "") == warehouse_id]
        count_tasks = [
            item for item in count_tasks
            if str(item.get("warehouseId") or "") == warehouse_id
        ]
    elif role == "owner":
        inbound = [item for item in inbound if str(item.get("ownerId") or "") == owner_id]
        outbound = [item for item in outbound if str(item.get("ownerId") or "") == owner_id]
        batches = [item for item in batches if str(item.get("ownerId") or "") == owner_id]
        ledger = [item for item in ledger if str(item.get("ownerId") or "") == owner_id]
        audit = []
        count_tasks = [
            item for item in count_tasks
            if str(item.get("warehouseId") or "") in {
                str(batch.get("warehouseId") or "") for batch in batches
            }
        ]
    elif role == "admin":
        pass
    else:
        return 403, {"code": "FORBIDDEN", "message": "无权查看工作台汇总"}

    today = str(now or "")[:10]

    def _available(batch: dict[str, Any]) -> int:
        if batch.get("availableQuantity") is not None:
            try:
                return int(batch["availableQuantity"])
            except (TypeError, ValueError):
                return 0
        try:
            return max(0, int(batch.get("quantity") or 0) - int(batch.get("reserved") or 0))
        except (TypeError, ValueError):
            return 0

    def _is_expired(batch: dict[str, Any]) -> bool:
        if str(batch.get("status") or "").lower() == "expired":
            return True
        expiry = str(batch.get("expiryDate") or "")[:10]
        return bool(expiry and today and expiry < today)

    result: dict[str, int] = {
        "warehouseCount": len(warehouses),
        "ownerCount": len(owners),
        "skuCount": len(skus),
        "accountCount": len(accounts),
        "inboundOrderCount": len(inbound),
        "outboundOrderCount": len(outbound),
        "batchCount": len(batches),
        "availableQuantity": sum(_available(batch) for batch in batches),
        "expiredBatchCount": sum(1 for batch in batches if _is_expired(batch)),
        "countTaskCount": len(count_tasks),
        "stockLedgerCount": len(ledger),
        "auditLogCount": len(audit),
    }
    return 200, result


def _dispatch(
    method: str,
    raw_path: str,
    headers: Optional[dict[str, str]],
    body: Optional[dict[str, Any]],
    data_dir: str,
    now: str,
) -> tuple[int, dict[str, Any]]:
    path = _normalize_path(raw_path)
    query = _query_params(raw_path)

    if method == "GET" and (
        path in ("/", "/index.html", "/workbench", "/login")
        or path.startswith(("/admin/", "/supervisor/", "/operator/", "/owner/"))
    ):
        html = m9_api.render_workbench_html()
        return 200, {"__html__": html}

    if method == "GET" and path == "/health":
        return 200, {"status": "ok", "now": now}

    if _is_m1_path(path):
        return m1_api.handle_request(
            method,
            raw_path,
            headers=headers,
            body=body,
            data_dir=data_dir,
            now=now,
        )

    actor = _extract_actor(headers, data_dir, now)

    if method == "GET" and path == "/api/dashboard/summary":
        if not isinstance(actor, dict):
            return 401, {"code": "UNAUTHORIZED", "message": "请先登录"}
        return _dashboard_summary(actor, data_dir, now)

    if path.startswith("/api/fefo") or path.startswith("/api/maintenance"):
        request = {
            "method": method,
            "path": raw_path,
            "headers": headers or {},
            "body": body or {},
            "query": query,
            "actor": _actor_for(actor, {"keeper": "clerk"}),
            "data_dir": data_dir,
            "now": now,
        }
        result = fefo_api.handle_request(request, data_dir=data_dir, now=now)
        # (fefo 的 actor 也单独适配，见上方 request 构造)
        if isinstance(result, tuple) and len(result) == 2:
            return int(result[0]), result[1]
        if isinstance(result, dict):
            status = int(result.get("status", 200))
            payload = result.get("body", result)
            return status, payload
        return 200, {"data": result}

    if path.startswith("/api/count-tasks") or path.startswith("/api/counts"):
        return m6_api.handle_request(
            method,
            raw_path,
            headers=headers,
            body=body,
            actor=actor,
            data_dir=data_dir,
            now=now,
        )

    if path.startswith("/api/batches") or path.startswith("/api/stock-ledger") or path.startswith("/api/ledger"):
        # The M2 stock model uses M1 string ids and is the source of truth for
        # batches and the stock ledger; M7's generated model still assumes int ids.
        return m2_api.handle_request(
            method,
            raw_path,
            headers=headers,
            body=body,
            actor=_actor_for(actor, {"keeper": "warehouse_clerk"}),
            data_dir=data_dir,
            now=now,
        )

    if path.startswith("/api/inbound-orders") or path.startswith("/api/stock"):
        return m2_api.handle_request(
            method,
            raw_path,
            headers=headers,
            body=body,
            actor=_actor_for(actor, {"keeper": "warehouse_clerk"}),
            data_dir=data_dir,
            now=now,
        )

    if path.startswith("/api/outbound") or path.startswith("/api/pick") or path.startswith("/api/pack") or path.startswith("/api/ship"):
        return outbound_flow.handle(method, path, query, body, actor, data_dir, now)

    if path.startswith("/api/audit-logs"):
        try:
            return outbound_flow.list_audit_logs(data_dir, query, actor)
        except outbound_flow.FlowError as exc:
            return exc.status, {"code": exc.code, "message": exc.message}

    return error_response("NOT_FOUND", f"未找到路由: {method} {path}", 404)


class WmsRequestHandler(BaseHTTPRequestHandler):
    server_version = "WMS/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("WMS_QUIET"):
            return
        sys.stderr.write("%s - - [%s] %s\n" % (self.address_string(), self.log_date_time_string(), format % args))

    def _read_body(self) -> Optional[dict[str, Any]]:
        length_header = self.headers.get("Content-Length")
        if not length_header:
            return None
        try:
            length = int(length_header)
        except ValueError:
            return None
        if length <= 0:
            return None
        raw = self.rfile.read(length)
        if not raw:
            return None
        try:
            return parse_json_body(raw)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(str(exc)) from exc

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        if isinstance(payload, dict) and "__html__" in payload:
            data = str(payload["__html__"]).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method: str) -> None:
        data_dir = resolve_data_dir()
        now = resolve_now()
        headers = {k: v for k, v in self.headers.items()}
        try:
            body = self._read_body()
        except ValueError as exc:
            status, payload = error_response("VALIDATION_ERROR", str(exc), 400)
            self._send(status, payload)
            return
        try:
            status, payload = _dispatch(method, self.path, headers, body, data_dir, now)
        except Exception as exc:  # noqa: BLE001
            status, payload = error_response("INTERNAL_ERROR", str(exc), 500)
        self._send(status, payload)

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Allow", "GET, POST, PUT, PATCH, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()


def create_server(host: Optional[str] = None, port: Optional[int] = None) -> ThreadingHTTPServer:
    """创建 HTTP 服务实例。"""
    bind_host = host or os.environ.get("APP_HOST", DEFAULT_HOST)
    bind_port = port if port is not None else int(os.environ.get("APP_PORT", DEFAULT_PORT))
    resolve_data_dir()
    server = ThreadingHTTPServer((bind_host, bind_port), WmsRequestHandler)
    server.daemon_threads = True
    return server


def create_app(host: Optional[str] = None, port: Optional[int] = None) -> ThreadingHTTPServer:
    """应用装配入口：返回可直接 serve_forever 的 HTTP 服务实例。"""
    return create_server(host, port)


def main(argv: Optional[list[str]] = None) -> int:
    """启动服务入口。"""
    args = list(argv if argv is not None else sys.argv[1:])
    host: Optional[str] = None
    port: Optional[int] = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("--host", "-H") and index + 1 < len(args):
            host = args[index + 1]
            index += 2
            continue
        if arg in ("--port", "-p") and index + 1 < len(args):
            port = int(args[index + 1])
            index += 2
            continue
        if arg.startswith("--host="):
            host = arg.split("=", 1)[1]
            index += 1
            continue
        if arg.startswith("--port="):
            port = int(arg.split("=", 1)[1])
            index += 1
            continue
        index += 1

    server = create_app(host, port)
    bind_host, bind_port = server.server_address[:2]
    sys.stderr.write(f"WMS 服务已启动: http://{bind_host}:{bind_port} (now={resolve_now()})\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
