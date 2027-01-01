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
        return actor
    return None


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

    if method == "GET" and path in ("/", "/index.html", "/workbench"):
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

    if path.startswith("/api/fefo") or path.startswith("/api/maintenance"):
        request = {
            "method": method,
            "path": raw_path,
            "headers": headers or {},
            "body": body or {},
            "query": query,
            "actor": actor,
            "data_dir": data_dir,
            "now": now,
        }
        result = fefo_api.handle_request(request, data_dir=data_dir, now=now)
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
            data_dir=data_dir,
            now=now,
        )

    if path.startswith("/api/batches") or path.startswith("/api/stock-ledger") or path.startswith("/api/ledger"):
        return m7_api.handle_request(
            method,
            raw_path,
            query=query,
            body=body,
            headers=headers,
            actor=actor,
            data_dir=data_dir,
            now=now,
        )

    if path.startswith("/api/inbound-orders") or path.startswith("/api/stock"):
        return m2_api.handle_request(
            method,
            raw_path,
            headers=headers,
            body=body,
            actor=actor,
            data_dir=data_dir,
            now=now,
        )

    if path.startswith("/api/outbound") or path.startswith("/api/pick") or path.startswith("/api/pack") or path.startswith("/api/ship"):
        result = m4_api.handle_request(
            method,
            raw_path,
            body=body,
            headers=headers,
            actor=actor,
            data_dir=data_dir,
            now=now,
        )
        if isinstance(result, tuple) and len(result) == 2:
            return int(result[0]), result[1]
        if hasattr(result, "status") and hasattr(result, "body"):
            return int(result.status), result.body
        if isinstance(result, dict):
            status = int(result.get("status", 200))
            payload = result.get("body", result)
            return status, payload
        return 200, {"data": result}

    if path.startswith("/api/audit-logs"):
        return _handle_audit_logs(method, path, query, data_dir)

    if path.startswith("/api/maintenance"):
        return _handle_maintenance(method, path, body, data_dir, now)

    return error_response("NOT_FOUND", "接口不存在", 404)


def _handle_audit_logs(
    method: str,
    path: str,
    query: dict[str, str],
    data_dir: str,
) -> tuple[int, dict[str, Any]]:
    if method != "GET":
        return error_response("METHOD_NOT_ALLOWED", "不支持的请求方法", 405)
    audit_file = os.path.join(data_dir, "audit_logs.json")
    logs: list[dict[str, Any]] = []
    if os.path.exists(audit_file):
        try:
            with open(audit_file, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, list):
                logs = loaded
            elif isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                logs = loaded["items"]
        except Exception:
            logs = []
    object_type = query.get("objectType")
    object_id = query.get("objectId")
    action = query.get("action")
    filtered = []
    for item in logs:
        if not isinstance(item, dict):
            continue
        if object_type and item.get("objectType") != object_type:
            continue
        if object_id and item.get("objectId") != object_id:
            continue
        if action and item.get("action") != action:
            continue
        filtered.append(item)
    return success_response({"items": filtered, "total": len(filtered)})


def _handle_maintenance(
    method: str,
    path: str,
    body: Optional[dict[str, Any]],
    data_dir: str,
    now: str,
) -> tuple[int, dict[str, Any]]:
    if method != "POST" or not path.endswith("/expire-check"):
        return error_response("NOT_FOUND", "接口不存在", 404)
    batches_file = os.path.join(data_dir, "batches.json")
    batches: list[dict[str, Any]] = []
    if os.path.exists(batches_file):
        try:
            with open(batches_file, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, list):
                batches = loaded
            elif isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                batches = loaded["items"]
        except Exception:
            batches = []
    expired_ids: list[str] = []
    for batch in batches:
        if not isinstance(batch, dict):
            continue
        expiry = batch.get("expiryDate")
        if not expiry:
            continue
        if str(expiry) <= now and batch.get("status") != "expired":
            batch["status"] = "expired"
            expired_ids.append(str(batch.get("id", "")))
    if expired_ids:
        try:
            with open(batches_file, "w", encoding="utf-8") as fh:
                json.dump(batches, fh, ensure_ascii=False, indent=2)
        except Exception:
            pass
        audit_file = os.path.join(data_dir, "audit_logs.json")
        logs: list[dict[str, Any]] = []
        if os.path.exists(audit_file):
            try:
                with open(audit_file, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, list):
                    logs = loaded
                elif isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                    logs = loaded["items"]
            except Exception:
                logs = []
        for bid in expired_ids:
            logs.append(
                {
                    "id": f"audit-{bid}-{int(time.time() * 1000)}",
                    "objectType": "BATCH",
                    "objectId": bid,
                    "action": "EXPIRE_MARK",
                    "createdAt": now,
                }
            )
        try:
            with open(audit_file, "w", encoding="utf-8") as fh:
                json.dump(logs, fh, ensure_ascii=False, indent=2)
        except Exception:
            pass
    return success_response({"now": now, "expired": expired_ids, "count": len(expired_ids)})


class WmsRequestHandler(BaseHTTPRequestHandler):
    server_version = "WMS/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("WMS_QUIET", "").strip():
            return
        sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

    def _read_body(self) -> Optional[dict[str, Any]]:
        length = self.headers.get("Content-Length")
        if not length:
            return None
        try:
            raw = self.rfile.read(int(length))
        except Exception:
            return None
        if not raw:
            return None
        try:
            return parse_json_body(raw)
        except Exception:
            return None

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        if isinstance(payload, dict) and "__html__" in payload:
            data = str(payload["__html__"]).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method: str) -> None:
        try:
            body = self._read_body() if method in ("POST", "PUT", "PATCH") else None
            headers = {k: v for k, v in self.headers.items()}
            data_dir = resolve_data_dir()
            now = resolve_now()
            status, payload = _dispatch(method, self.path, headers, body, data_dir, now)
            self._send(status, payload)
        except Exception as exc:  # pragma: no cover - 兜底
            status, payload = error_response("INTERNAL_ERROR", str(exc), 500)
            try:
                self._send(status, payload)
            except Exception:
                pass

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
    """创建 HTTP 服务实例（不启动）。"""
    bind_host = host or os.environ.get("APP_HOST", "").strip() or DEFAULT_HOST
    if port is None:
        env_port = os.environ.get("APP_PORT", "").strip()
        bind_port = int(env_port) if env_port else DEFAULT_PORT
    else:
        bind_port = int(port)
    resolve_data_dir()
    server = ThreadingHTTPServer((bind_host, bind_port), WmsRequestHandler)
    server.daemon_threads = True
    return server


def create_app(host: Optional[str] = None, port: Optional[int] = None) -> ThreadingHTTPServer:
    """应用装配入口：返回可直接 serve_forever 的服务实例。"""
    return create_server(host=host, port=port)


def main(argv: Optional[list[str]] = None) -> int:
    """命令行启动入口。"""
    args = list(sys.argv[1:] if argv is None else argv)
    host: Optional[str] = None
    port: Optional[int] = None
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg in ("--host", "-H") and idx + 1 < len(args):
            host = args[idx + 1]
            idx += 2
            continue
        if arg in ("--port", "-p") and idx + 1 < len(args):
            try:
                port = int(args[idx + 1])
            except ValueError:
                port = None
            idx += 2
            continue
        if arg.startswith("--host="):
            host = arg.split("=", 1)[1]
            idx += 1
            continue
        if arg.startswith("--port="):
            try:
                port = int(arg.split("=", 1)[1])
            except ValueError:
                port = None
            idx += 1
            continue
        idx += 1
    server = create_app(host=host, port=port)
    bind_host, bind_port = server.server_address[:2]
    sys.stderr.write(f"WMS server listening on http://{bind_host}:{bind_port} (now={resolve_now()})\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
