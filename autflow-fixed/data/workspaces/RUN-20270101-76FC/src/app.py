"""Single WSGI application assembling every module of the platform.

Entry point: ``python -m src.app`` (or ``create_app()`` for WSGI servers).
Environment: HOST/APP_HOST, PORT/APP_PORT, APP_DATA_DIR, APP_NOW.
"""

from __future__ import annotations

import inspect
import html
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

from src.api import m1, m2, m3
from src.m4 import service as m4_service
from src.sla import service as sla_service

try:
    from src.m7 import service as m7_service
except Exception:  # pragma: no cover
    m7_service = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "static"
M8_DIR = PROJECT_ROOT / "src" / "m8"

JSON_CT = "application/json; charset=utf-8"
HTML_CT = "text/html; charset=utf-8"

# One outer lock covers the whole read-modify-write transaction of a request so
# modules with independent file locks can never lose each other's writes.
_LOCK = threading.RLock()

ROLE_HOMES = {
    "employee": "/app/employee",
    "agent": "/app/agent",
    "tenant_admin": "/app/tenant-admin",
    "platform_admin": "/app/platform-admin",
}

STATUS_CODES = {
    400: "VALIDATION_ERROR",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "VERSION_CONFLICT",
    500: "INTERNAL_ERROR",
}

REASONS = {
    200: "OK", 201: "Created", 204: "No Content", 302: "Found", 400: "Bad Request",
    401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
    409: "Conflict", 500: "Internal Server Error",
}


def _now() -> datetime:
    raw = os.environ.get("APP_NOW")
    if raw:
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError("APP_NOW must be a UTC ISO8601 timestamp") from exc
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def _iso(value) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _data_dir() -> Path:
    target = Path(os.environ.get("APP_DATA_DIR") or (PROJECT_ROOT / "data"))
    if not target.is_absolute():
        target = PROJECT_ROOT / target
    target.mkdir(parents=True, exist_ok=True)
    return target


def _read_json_file(path: Path, default):
    if not path.exists():
        return default
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        raise RuntimeError("stored JSON cannot be read") from exc


def _json_response(status: int, payload):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return int(status), {"Content-Type": JSON_CT}, body


def _error(status: int, code: str, message: str = ""):
    if not message:
        message = {
            400: "validation failed", 401: "authentication required", 403: "forbidden",
            404: "resource not found", 409: "conflict", 500: "internal error",
        }.get(int(status), "request failed")
    return _json_response(status, {"error": {"code": code, "message": message}})


def _html(status: int, markup: str, extra: dict | None = None):
    headers = {"Content-Type": HTML_CT}
    if extra:
        headers.update(extra)
    return int(status), headers, markup.encode("utf-8")


def _with_ct(headers: dict, content_type: str) -> dict:
    result = dict(headers or {})
    if not any(str(k).lower() == "content-type" for k in result):
        result["Content-Type"] = content_type
    return result


def _looks_json(headers: dict) -> bool:
    for key, value in (headers or {}).items():
        if str(key).lower() == "content-type" and "json" in str(value).lower():
            return True
    return False


def _invoke(fn, bag: dict):
    """Call ``fn`` passing only the keyword arguments it declares."""
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn()
    positional, keyword = [], {}
    for name, param in signature.parameters.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        if name not in bag:
            continue
        value = bag[name]
        if name == "now" and param.annotation in (str, "str") and isinstance(value, datetime):
            value = _iso(value)
        if param.kind is param.POSITIONAL_ONLY:
            positional.append(value)
        else:
            keyword[name] = value
    return fn(*positional, **keyword)


def _first_attr(module, names):
    for name in names:
        target = getattr(module, name, None) if module is not None else None
        if callable(target):
            return target
    return None


def _coerce(result):
    """Normalise a module handler result into (status, headers, body_bytes, data)."""
    status, headers, body = 200, {}, result
    if isinstance(result, tuple):
        if len(result) >= 3:
            status, headers, body = result[0], result[1], result[2]
        elif len(result) == 2:
            status, body = result
        elif len(result) == 1:
            body = result[0]
    elif isinstance(result, dict) and "body" in result and (
        isinstance(result.get("status"), int) or "headers" in result
    ):
        status = result.get("status", 200)
        headers = result.get("headers") or {}
        body = result.get("body")
    headers = dict(headers or {})
    data = None
    if isinstance(body, (dict, list)):
        data = body
        body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = _with_ct(headers, JSON_CT)
    elif isinstance(body, str):
        body_bytes = body.encode("utf-8")
        try:
            data = json.loads(body)
        except ValueError:
            data = None
    elif body is None:
        body_bytes = b""
    else:
        body_bytes = bytes(body)
        if _looks_json(headers):
            try:
                data = json.loads(body_bytes.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                data = None
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 200
    if status >= 400:
        if isinstance(data, dict) and ("error" in data or "code" in data):
            return status, headers, body_bytes, data
        return _error(status, STATUS_CODES.get(status, "INTERNAL_ERROR"))
    return status, headers, body_bytes, data


def _from_exception(exc: Exception):
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None) or getattr(exc, "http_status", None)
    code = getattr(exc, "code", None) or getattr(exc, "error_code", None)
    name = type(exc).__name__
    if not isinstance(status, int):
        if "NotFound" in name:
            status = 404
        elif "Forbidden" in name or "Permission" in name:
            status = 403
        elif "Unauthenticated" in name or "Unauthorized" in name or "Session" in name:
            status = 401
        elif "Conflict" in name or "Version" in name:
            status = 409
        elif "Invalid" in name or "Validation" in name or isinstance(exc, (KeyError, ValueError)):
            status = 400
        else:
            status = 500
    if not isinstance(code, str) or not code:
        code = STATUS_CODES.get(status, "INTERNAL_ERROR")
    return _error(status, code, "")


def _bag(ctx, **extra) -> dict:
    bag = {
        "method": ctx.method, "path": ctx.path, "query": ctx.query,
        "query_string": ctx.query_string, "headers": ctx.headers, "body": ctx.body,
        "payload": ctx.body, "raw_body": ctx.raw_body, "actor": ctx.actor,
        "data_dir": ctx.data_dir, "now": ctx.now,
    }
    bag.update(extra)
    return bag


def _session_id(headers: dict):
    raw = headers.get("Cookie") or headers.get("cookie") or ""
    for chunk in str(raw).split(";"):
        name, sep, value = chunk.strip().partition("=")
        if sep and name.strip() == "session_id":
            return value.strip().strip('"')
    return None


def _resolve_actor(ctx):
    session_id = _session_id(ctx.headers)
    if not session_id:
        return None
    from src.m1.service import resolve_actor
    resolver = resolve_actor
    if not callable(resolver):
        return None
    try:
        actor = _invoke(resolver, {"session_id": session_id, "data_dir": ctx.data_dir, "now": ctx.now})
    except Exception:
        return None
    if isinstance(actor, dict) and isinstance(actor.get("actor"), dict):
        actor = actor["actor"]
    if isinstance(actor, dict):
        if actor.get("id") is None and actor.get("user_id") is not None:
            actor["id"] = actor["user_id"]
        if actor.get("id") is None:
            return None
        actor.setdefault("user_id", actor["id"])
        return actor
    ident = getattr(actor, "id", None)
    if ident is not None:
        return {
            "id": ident, "user_id": getattr(actor, "user_id", ident),
            "tenant_id": getattr(actor, "tenant_id", None),
            "role": getattr(actor, "role", None),
            "username": getattr(actor, "username", None),
        }
    return None


def _read_tickets(data_dir: Path) -> list:
    payload = _read_json_file(data_dir / "tickets.json", [])
    if isinstance(payload, dict):
        payload = payload.get("items") or payload.get("tickets") or []
    return payload if isinstance(payload, list) else []


def _strip_internal(ticket, actor: dict):
    if not isinstance(ticket, dict) or actor.get("role") in ("agent", "tenant_admin"):
        return ticket
    copy = dict(ticket)
    comments = copy.get("comments")
    if isinstance(comments, list):
        copy["comments"] = [
            c for c in comments
            if not (isinstance(c, dict) and str(c.get("visibility") or "public").lower() == "internal")
        ]
    for key in ("internal_notes", "internal_comments"):
        copy.pop(key, None)
    return copy


def _int_param(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _delegate_m1(ctx):
    return _coerce(_invoke(m1.handle_request, _bag(ctx, session_id=_session_id(ctx.headers))))


def _delegate_m3(ctx, **extra):
    return _coerce(_invoke(m3.handle_request, _bag(ctx, **extra)))


def _auth_login(ctx):
    return _delegate_m1(ctx)


def _tenants_list(ctx):
    status, headers, body_bytes, data = _delegate_m1(ctx)
    if status == 200 and isinstance(data, dict) and isinstance(data.get("items"), list):
        counts: dict = {}
        for ticket in _read_tickets(ctx.data_dir):
            if isinstance(ticket, dict):
                key = ticket.get("tenant_id")
                counts[key] = counts.get(key, 0) + 1
        for item in data["items"]:
            if isinstance(item, dict):
                item["ticket_count"] = counts.get(item.get("id"), 0)
        return _json_response(200, data)
    return status, headers, body_bytes


def _tickets_collection(ctx):
    if ctx.method == "GET":
        return _ticket_list(ctx)
    return _coerce(_invoke(m2.handle_request, _bag(ctx)))


def _ticket_list(ctx):
    actor = ctx.actor
    role = actor.get("role")
    if role == "platform_admin":
        return _error(403, "FORBIDDEN", "platform administrators cannot read tickets")
    items = [
        t for t in _read_tickets(ctx.data_dir)
        if isinstance(t, dict) and t.get("tenant_id") == actor.get("tenant_id")
    ]
    if role == "employee":
        items = [t for t in items if t.get("created_by") == actor.get("id")]
    query = ctx.query
    if query.get("status"):
        wanted = {p.strip() for p in str(query["status"]).split(",") if p.strip()}
        items = [t for t in items if t.get("status") in wanted]
    if query.get("priority"):
        items = [t for t in items if t.get("priority") == query["priority"]]
    if query.get("assignee_id"):
        items = [t for t in items if t.get("assignee_id") == query["assignee_id"]]
    if query.get("q"):
        needle = str(query["q"]).lower()
        items = [
            t for t in items
            if needle in str(t.get("title") or "").lower()
            or needle in str(t.get("description") or "").lower()
        ]
    items.sort(key=lambda t: (str(t.get("created_at") or ""), str(t.get("id") or "")), reverse=True)
    total = len(items)
    page = max(1, _int_param(query.get("page"), 1))
    page_size = _int_param(query.get("page_size"), 20)
    if page_size < 1:
        page_size = 20
    page_size = min(page_size, 500)
    start = (page - 1) * page_size
    page_items = [_strip_internal(t, actor) for t in items[start:start + page_size]]
    return _json_response(200, {"items": page_items, "meta": {"page": page, "page_size": page_size, "total": total}})


def _ticket_item(ctx):
    ticket_id = ctx.params.get("ticket_id")
    if ctx.method == "GET":
        return _ticket_detail(ctx, ticket_id)
    return _delegate_m3(ctx, ticket_id=ticket_id)


def _ticket_detail(ctx, ticket_id):
    actor = ctx.actor
    if actor.get("role") == "platform_admin":
        return _error(403, "FORBIDDEN", "platform administrators cannot read ticket content")
    getter = _first_attr(m4_service, ("get_ticket_detail", "get_detail", "ticket_detail"))
    if getter is None:
        return _error(500, "INTERNAL_ERROR", "ticket detail service unavailable")
    try:
        result = _invoke(getter, _bag(ctx, ticket_id=ticket_id, ticketId=ticket_id, id=ticket_id))
    except Exception as exc:  # noqa: BLE001
        return _from_exception(exc)
    status, headers, body_bytes, data = _coerce(result)
    if isinstance(data, dict) and status < 400:
        return _json_response(status, _strip_internal(data, actor))
    return status, headers, body_bytes


def _ticket_comments(ctx):
    ticket_id = ctx.params.get("ticket_id")
    actor = ctx.actor
    if ctx.method == "GET":
        status, headers, body_bytes = _ticket_detail(ctx, ticket_id)
        if status >= 400:
            return status, headers, body_bytes
        data = json.loads(body_bytes.decode("utf-8"))
        comments = data.get("comments") if isinstance(data, dict) else data
        comments = comments if isinstance(comments, list) else []
        if actor.get("role") not in ("agent", "tenant_admin"):
            comments = [
                c for c in comments
                if not (isinstance(c, dict) and str(c.get("visibility") or "public").lower() == "internal")
            ]
        return _json_response(200, {"items": comments})
    adder = _first_attr(m4_service, ("add_comment",))
    if adder is None:
        return _delegate_m3(ctx, ticket_id=ticket_id)
    payload = ctx.body if isinstance(ctx.body, dict) else {}
    visibility = str(payload.get("visibility") or "public")
    try:
        result = _invoke(adder, _bag(
            ctx, ticket_id=ticket_id, ticketId=ticket_id, comment=payload,
            text=payload.get("body"), content=payload.get("body"),
            message=payload.get("body"), visibility=visibility,
        ))
    except Exception as exc:  # noqa: BLE001
        return _from_exception(exc)
    return _coerce(result)


def _ticket_action(ctx):
    return _delegate_m3(ctx, ticket_id=ctx.params.get("ticket_id"))


def _sla_policies(ctx):
    if ctx.method == "GET":
        return _coerce(_invoke(m2.handle_request, _bag(ctx)))
    updater = _first_attr(
        sla_service,
        ("update_policy", "upsert_policy", "set_policy", "update_policies", "update_sla_policy"),
    )
    if updater is None:
        return _error(500, "INTERNAL_ERROR", "sla policy service unavailable")
    try:
        result = _invoke(updater, _bag(ctx, policy=ctx.body))
    except Exception as exc:  # noqa: BLE001
        return _from_exception(exc)
    return _coerce(result)


def _work_hours(ctx):
    fn = _first_attr(
        sla_service,
        ("get_work_hours",) if ctx.method == "GET" else ("update_work_hours", "set_work_hours"),
    )
    if fn is None:
        return _error(500, "INTERNAL_ERROR", "sla service unavailable")
    try:
        result = _invoke(fn, _bag(ctx, work_hours=ctx.body))
    except Exception as exc:  # noqa: BLE001
        return _from_exception(exc)
    return _coerce(result)


def _holidays(ctx):
    fn = _first_attr(
        sla_service,
        ("list_holidays", "get_holidays") if ctx.method == "GET" else ("add_holiday", "create_holiday"),
    )
    if fn is None:
        return _error(500, "INTERNAL_ERROR", "sla service unavailable")
    try:
        result = _invoke(fn, _bag(ctx, holiday=ctx.body))
    except Exception as exc:  # noqa: BLE001
        return _from_exception(exc)
    return _coerce(result)


def _sla_scan(ctx):
    scanner = _first_attr(sla_service, ("scan_sla", "scan", "run_scan"))
    if scanner is None:
        return _error(500, "INTERNAL_ERROR", "sla service unavailable")
    try:
        result = _invoke(scanner, _bag(ctx))
    except Exception as exc:  # noqa: BLE001
        return _from_exception(exc)
    return _coerce(result)


def _alerts(ctx):
    lister = _first_attr(sla_service, ("list_alerts", "get_alerts"))
    if lister is None:
        return _error(500, "INTERNAL_ERROR", "sla service unavailable")
    try:
        result = _invoke(lister, _bag(ctx))
    except Exception as exc:  # noqa: BLE001
        return _from_exception(exc)
    status, headers, body_bytes, data = _coerce(result)
    if isinstance(data, dict) and "alerts" not in data and isinstance(data.get("items"), list):
        return _json_response(status, {"alerts": data["items"]})
    return status, headers, body_bytes


def _stats_overview(ctx):
    status, headers, body_bytes, data = _delegate_m3(ctx)
    if status == 404:
        lister = _first_attr(m7_service, ("overview", "stats_overview", "get_overview", "tenant_overview"))
        if lister is None:
            return status, headers, body_bytes
        try:
            status, headers, body_bytes, data = _coerce(_invoke(lister, _bag(ctx)))
        except Exception as exc:  # noqa: BLE001
            return _from_exception(exc)
    if isinstance(data, dict) and status < 400:
        by_status = data.get("by_status")
        if isinstance(by_status, dict):
            for key in ("new", "open", "pending", "resolved", "closed"):
                by_status.setdefault(key, 0)
        if "total" not in data and isinstance(by_status, dict):
            data["total"] = sum(v for v in by_status.values() if isinstance(v, int))
        data.setdefault("sla_overdue", 0)
        return _json_response(status, data)
    return status, headers, body_bytes


def _audit_logs(ctx):
    status, headers, body_bytes, data = _delegate_m3(ctx)
    if status == 404:
        lister = _first_attr(
            m7_service,
            ("list_audit_entries", "audit_log", "list_audit", "get_audit_entries", "list_entries"),
        )
        if lister is None:
            return status, headers, body_bytes
        try:
            status, headers, body_bytes, data = _coerce(_invoke(lister, _bag(ctx)))
        except Exception as exc:  # noqa: BLE001
            return _from_exception(exc)
    if isinstance(data, dict) and status < 400 and "entries" not in data:
        if isinstance(data.get("items"), list):
            return _json_response(status, {"entries": data["items"]})
    return status, headers, body_bytes


def _passthrough_m3(ctx):
    return _delegate_m3(ctx)


def _build_routes():
    routes = [
        ("GET", r"^/api/auth/me$", _delegate_m1),
        ("POST", r"^/api/auth/logout$", _delegate_m1),
        ("GET", r"^/api/tenants$", _tenants_list),
        ("POST", r"^/api/tenants$", _delegate_m1),
        ("GET", r"^/api/tenants/(?P<tenant_id>[^/]+)$", _delegate_m1),
        ("GET", r"^/api/tenants/(?P<tenant_id>[^/]+)/users$", _delegate_m1),
        ("POST", r"^/api/tenants/(?P<tenant_id>[^/]+)/users$", _delegate_m1),
        ("GET", r"^/api/tenants/(?P<tenant_id>[^/]+)/users/(?P<user_id>[^/]+)$", _delegate_m1),
        ("PATCH", r"^/api/tenants/(?P<tenant_id>[^/]+)/users/(?P<user_id>[^/]+)$", _delegate_m1),
        ("GET", r"^/api/platform/users$", _delegate_m1),
        ("POST", r"^/api/platform/users$", _delegate_m1),
        ("GET", r"^/api/platform/users/(?P<user_id>[^/]+)$", _delegate_m1),
        ("PATCH", r"^/api/platform/users/(?P<user_id>[^/]+)$", _delegate_m1),
        ("GET", r"^/api/platform/overview$", _passthrough_m3),
        ("GET", r"^/api/tickets$", _tickets_collection),
        ("POST", r"^/api/tickets$", _tickets_collection),
        ("GET", r"^/api/tickets/(?P<ticket_id>[^/]+)$", _ticket_item),
        ("PATCH", r"^/api/tickets/(?P<ticket_id>[^/]+)$", _ticket_item),
        ("GET", r"^/api/tickets/(?P<ticket_id>[^/]+)/comments$", _ticket_comments),
        ("POST", r"^/api/tickets/(?P<ticket_id>[^/]+)/comments$", _ticket_comments),
        ("POST", r"^/api/tickets/(?P<ticket_id>[^/]+)/(?P<action>[a-z_]+)$", _ticket_action),
        ("GET", r"^/api/sla-policies$", _sla_policies),
        ("PUT", r"^/api/sla-policies$", _sla_policies),
        ("PATCH", r"^/api/sla-policies$", _sla_policies),
        ("GET", r"^/api/work-hours$", _work_hours),
        ("PUT", r"^/api/work-hours$", _work_hours),
        ("PATCH", r"^/api/work-hours$", _work_hours),
        ("GET", r"^/api/holidays$", _holidays),
        ("POST", r"^/api/holidays$", _holidays),
        ("POST", r"^/api/sla/scan$", _sla_scan),
        ("POST", r"^/api/sla-scan$", _sla_scan),
        ("GET", r"^/api/alerts$", _alerts),
        ("GET", r"^/api/stats/overview$", _stats_overview),
        ("GET", r"^/api/audit-logs$", _audit_logs),
        ("GET", r"^/api/audit$", _audit_logs),
        ("GET", r"^/api/audit/entries$", _audit_logs),
        ("GET", r"^/api/tenants/(?P<tenant_id>[^/]+)/stats$", _passthrough_m3),
    ]
    return [(method, re.compile(pattern), handler) for method, pattern, handler in routes]


_ROUTES = _build_routes()


def _normalise_path(path: str) -> str:
    path = path or "/"
    if "//" in path or ".." in path or "\\" in path:
        return "/invalid-path"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"
    return path


def _parse_body(raw_body: bytes):
    if not raw_body:
        return {}
    text = raw_body.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        return {k: v[0] for k, v in parse_qs(text, keep_blank_values=True).items()}
    except ValueError:
        return {}


def _dispatch_api(method, path, query_string, headers, raw_body, data_dir):
    from src.m1 import service as auth
    from src.m3 import service as lifecycle
    from src.m6 import service as permissions
    from src.m7 import service as reporting
    from src.sla.models import SlaPolicy
    now = _iso(_now())
    data_dir = str(data_dir)
    try:
        body = json.loads(raw_body) if raw_body else {}
    except (ValueError, UnicodeError):
        return _error(400, "VALIDATION_ERROR", "invalid JSON")
    if not isinstance(body, dict):
        return _error(400, "VALIDATION_ERROR", "JSON body must be an object")
    if path == "/api/auth/login" and method == "POST":
        status, response_headers, payload = m1.handle_request(method, path, headers, body, data_dir=data_dir, now=now)
        return status, response_headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")
    actor = auth.resolve_actor(_session_id(headers), data_dir=data_dir, now=now)
    if not actor:
        return _error(401, "UNAUTHENTICATED")
    if path == "/api/auth/login" or path == "/api/auth/me" or path == "/api/tenants" or path.startswith("/api/tenants/") or path.startswith("/api/platform/users"):
        status, response_headers, payload = m1.handle_request(method, path, headers, body, data_dir=data_dir, now=now)
        return status, response_headers, json.dumps(payload, ensure_ascii=False).encode("utf-8")
    role = actor["role"]
    if path == "/api/auth/logout" and method == "POST":
        sessions = auth._load(auth.SESSIONS_FILE, data_dir)
        auth._save(auth.SESSIONS_FILE, [s for s in sessions if s.get("session_id") != _session_id(headers)], data_dir)
        return 200, {"Content-Type": JSON_CT, "Set-Cookie": "session_id=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"}, b'{"ok":true}'
    if role == "platform_admin" and path == "/api/platform/overview" and method == "GET":
        items = reporting.list_tenants(actor, data_dir=data_dir)["items"]
        return _json_response(200, {"tenant_count": len(items), "ticket_count": sum(t["ticket_count"] for t in items)})
    if role == "platform_admin":
        return _error(403, "FORBIDDEN")
    if not actor.get("tenant_id"):
        return _error(403, "FORBIDDEN")
    query = {k: v[0] for k, v in parse_qs(query_string).items()}
    root = Path(data_dir)
    if path == "/api/tickets":
        if method == "POST":
            result = m2.handle_request(method, path, headers, body, actor=actor, data_dir=data_dir, now=now)
            return result["status"], result["headers"], json.dumps(result["body"], ensure_ascii=False).encode("utf-8")
        if method == "GET":
            rows = lifecycle.load_tickets(data_dir)
            rows = [r for r in rows if r.get("tenant_id") == actor["tenant_id"]]
            if role == "employee":
                rows = [r for r in rows if r.get("created_by") == actor["id"]]
            for key in ("status", "priority", "assignee_id", "created_by"):
                if query.get(key):
                    rows = [r for r in rows if str(r.get(key)) == query[key]]
            try:
                page, size = int(query.get("page", 1)), int(query.get("page_size", 20))
            except (ValueError, TypeError):
                return _error(400, "VALIDATION_ERROR", "invalid pagination")
            if page < 1 or not 1 <= size <= 1000:
                return _error(400, "VALIDATION_ERROR", "invalid pagination")
            total = len(rows)
            items = [_strip_internal(row, actor) for row in rows[(page-1)*size:page*size]]
            return _json_response(200, {"items": items, "meta": {"page": page, "page_size": size, "total": total}})
    match = re.fullmatch(r"/api/tickets/([^/]+)(?:/([^/]+))?", path)
    if match:
        ticket_id, action = match.groups()
        if action is None and method == "GET":
            return _json_response(200, m4_service.get_ticket_detail(actor=actor, ticket_id=ticket_id, data_dir=data_dir))
        if action is None and method == "PATCH":
            return _json_response(200, lifecycle.update_ticket(ticket_id, body, actor, data_dir, now=now))
        if action == "comments":
            if method == "GET":
                detail = m4_service.get_ticket_detail(actor=actor, ticket_id=ticket_id, data_dir=data_dir)
                return _json_response(200, {"items": detail.get("comments", [])})
            if method == "POST":
                result = m4_service.add_comment(actor=actor, ticket_id=ticket_id, body=body.get("body"), visibility=body.get("visibility", "public"), data_dir=data_dir, now=now)
                return _json_response(201, result)
        if method == "POST" and action in ("assign", "suspend", "resume", "resolve", "close", "reopen"):
            current = lifecycle.get_ticket(ticket_id, actor, data_dir, now=now)
            if "version" in body:
                try:
                    if int(body["version"]) != current["version"]:
                        return _error(409, "VERSION_CONFLICT")
                except (ValueError, TypeError):
                    return _error(400, "VALIDATION_ERROR", "version must be an integer")
            if action == "assign":
                target = body.get("assignee_id")
                permissions._validate_assignee(data_dir, actor["tenant_id"], target)
                if role == "agent":
                    if current["status"] != "new" or current.get("assignee_id") or target != actor["id"]:
                        return _error(403, "FORBIDDEN")
                    effective = {**actor, "role": "tenant_admin"}
                    result = lifecycle.assign_ticket(ticket_id, effective, data_dir, assignee_id=target, now=now)
                    # Audit records always use the actual authenticated actor.
                    audit = {"action": "ASSIGN", "actor_id": actor["id"], "ticket_id": ticket_id, "tenant_id": actor["tenant_id"], "created_at": now}
                    m3._append_audit_entry(root, audit)
                    return _json_response(200, result)
            status, result = m3.handle_request(method, path, actor, body, data_dir, now=now)
            return _json_response(status, result)
    if path == "/api/sla-policies" and method == "GET":
        from src.m2.service import list_sla_policies
        return _json_response(200, list_sla_policies(actor, data_dir=data_dir))
    policy_match = re.fullmatch(r"/api/sla-policies/(P[1-4])", path)
    if policy_match and method == "PUT":
        if role != "tenant_admin":
            return _error(403, "FORBIDDEN")
        priority = policy_match[1]
        for key in ("first_response_minutes", "resolution_minutes"):
            if not isinstance(body.get(key), int) or isinstance(body[key], bool) or body[key] <= 0:
                return _error(400, "VALIDATION_ERROR", "SLA minutes must be positive integers")
        state = sla_service._load_state(root, actor["tenant_id"])
        state.policies[priority] = SlaPolicy.from_dict({**body, "priority": priority})
        sla_service._save_state(root, state)
        return _json_response(200, state.policies[priority].to_dict())
    if path == "/api/work-hours":
        if method == "GET":
            return _json_response(200, sla_service.get_work_hours(actor, data_dir=data_dir))
        if method == "PUT":
            return _json_response(200, sla_service.update_work_hours(actor, body, data_dir=data_dir))
    if path == "/api/holidays":
        if method == "GET":
            return _json_response(200, sla_service.list_holidays(actor, data_dir=data_dir))
        if method == "POST":
            return _json_response(201, sla_service.add_holiday(actor, body, data_dir=data_dir))
    if path == "/api/sla/scan" and method == "POST":
        return _json_response(200, sla_service.scan_sla(actor, now=now, data_dir=data_dir))
    if path in ("/api/sla/alerts", "/api/alerts") and method == "GET":
        return _json_response(200, sla_service.list_alerts(actor, data_dir=data_dir))
    if path == "/api/stats/overview" and method == "GET":
        return _json_response(200, reporting.get_stats_overview(actor, data_dir=data_dir, now=now))
    if path == "/api/audit-logs" and method == "GET":
        return _json_response(200, reporting.list_audit_logs(actor, data_dir=data_dir))
    return _error(404, "NOT_FOUND")


def _dispatch(method, raw_path, query_string, headers, raw_body, data_dir):
    path = _normalise_path(raw_path)
    if path.startswith("/static/"):
        return _serve_static(path[len("/static/"):])
    if path in ("/", "/index.html") and method == "GET":
        return _serve_static("index.html")
    if path == "/app/login" and method == "GET":
        return _serve_static("index.html")
    if path.startswith("/app/"):
        return _serve_app_page(path, headers, data_dir)
    if path == "/health":
        return _json_response(200, {"status": "ok", "service": "ticket-sla-platform"})
    if path.startswith("/api/"):
        return _dispatch_api(method, path, query_string, headers, raw_body, data_dir)
    return _error(404, "NOT_FOUND", "resource not found")


def _serve_static(relative: str):
    name = relative.strip("/")
    candidates = [STATIC_DIR / name]
    if name == "style.css":
        candidates.append(M8_DIR / "style.css")
    for candidate in candidates:
        try:
            if candidate.is_file():
                blob = candidate.read_bytes()
                suffix = candidate.suffix.lower()
                content_type = {
                    ".html": HTML_CT, ".css": "text/css; charset=utf-8",
                    ".js": "application/javascript; charset=utf-8", ".json": JSON_CT,
                    ".svg": "image/svg+xml",
                }.get(suffix, "application/octet-stream")
                return 200, {"Content-Type": content_type, "Content-Length": str(len(blob))}, blob
        except OSError:
            continue
    return _error(404, "NOT_FOUND", "static asset not found")


def _serve_app_page(path: str, headers: dict, data_dir: Path):
    role_for_path = {v: k for k, v in ROLE_HOMES.items()}
    required_role = role_for_path.get(path)
    if required_role is None:
        return _error(404, "NOT_FOUND", "page not found")
    ctx = SimpleNamespace(headers=headers, data_dir=data_dir, now=_iso(_now()))
    actor = _resolve_actor(ctx)
    if not actor:
        return _html(302, "<html><body>redirecting</body></html>", {"Location": "/app/login"})
    if actor.get("role") != required_role:
        return _html(403, _forbidden_page(actor), None)
    return _html(200, _render_role_page(required_role, actor), None)


def _forbidden_page(actor) -> str:
    return (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<title>无访问权限</title></head><body><h1>无访问权限</h1>"
        "<p>当前账号无权访问该工作台。</p>"
        "<p><a href=\"/app/login\">返回登录</a></p></body></html>"
    )


_SHELL_STYLE = (
    "body{margin:0;font-family:system-ui,-apple-system,'Segoe UI',sans-serif;background:#f4f6f9;color:#1f2933}"
    "header{display:flex;align-items:center;gap:16px;padding:12px 24px;background:#1f3a5f;color:#fff;flex-wrap:wrap}"
    "header h1{font-size:17px;margin:0}nav{display:flex;gap:14px;flex:1}"
    "nav a{color:#cfe0f5;text-decoration:none;font-size:14px}header a.logout{color:#fff;font-size:13px}"
    "main{max-width:1100px;margin:0 auto;padding:24px}"
    "section{background:#fff;border-radius:8px;padding:16px 20px;margin-bottom:18px;box-shadow:0 1px 3px rgba(15,23,42,.08)}"
    "section h2{font-size:16px;margin:0 0 12px}table{width:100%;border-collapse:collapse;font-size:14px}"
    "th,td{text-align:left;padding:6px 8px;border-bottom:1px solid #e5e9f0}"
    "button{cursor:pointer;border:0;border-radius:6px;padding:6px 12px;background:#2563eb;color:#fff;font-size:13px}"
    "input,select,textarea{padding:6px 8px;border:1px solid #cbd2dd;border-radius:6px;font-size:14px}"
    "form{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:8px}"
    ".muted{color:#6b7280;font-size:13px}"
)

_SHARED_JS = """
function esc(v){return String(v==null?'':v).replace(/[&<>"]/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c];});}
async function api(path, options){
  const res = await fetch(path, Object.assign({credentials:'same-origin',headers:{'Content-Type':'application/json'}}, options||{}));
  let data=null; try{data=await res.json();}catch(e){data=null;}
  if(!res.ok){const code=(data&&data.error)?data.error.code:String(res.status);throw new Error(code+' (HTTP '+res.status+')');}
  return data;
}
async function allTickets(){
  let items=[], page=1, total=0;
  do {
    const data=await api('/api/tickets?page='+page+'&page_size=100');
    const rows=data.items||[]; items=items.concat(rows); total=data.meta.total; page++;
    if(!rows.length) break;
  } while(items.length<total);
  return {items:items};
}

function fillTable(id, items, cols){
  const box=document.getElementById(id);
  if(!box){return;}
  if(!items||!items.length){box.innerHTML='<p class="muted">暂无数据</p>';return;}
  if(ACTOR.role !== 'platform_admin' && items[0].created_by){ cols=cols.concat([{label:'详情',render:function(t){return '<button data-open-ticket="'+esc(t.id)+'">查看</button>';}}]); }
  const head='<tr>'+cols.map(function(c){return '<th>'+c.label+'</th>';}).join('')+'</tr>';
  const rows=items.map(function(it){
    return '<tr>'+cols.map(function(c){return '<td>'+(c.render?c.render(it):esc(it[c.key]))+'</td>';}).join('')+'</tr>';
  }).join('');
  box.innerHTML='<table>'+head+rows+'</table>';
}
"""

_SHARED_JS += r"""
async function ticketAction(id, action, payload){
  // A comment or another user's edit may have advanced the version shown in a list.
  const latest=await api('/api/tickets/'+encodeURIComponent(id));
  return api('/api/tickets/'+encodeURIComponent(id)+'/'+action,{
    method:'POST',body:JSON.stringify(Object.assign({},payload||{},{version:latest.version}))
  });
}
document.addEventListener('click', async function(event){
  const button=event.target.closest('[data-open-ticket]');
  if(button) { try{await openTicket(button.dataset.openTicket);}catch(e){alert(e.message);} }
});
async function openTicket(id){
  const ticket=await api('/api/tickets/'+encodeURIComponent(id));
  let dialog=document.getElementById('ticketDetail');
  if(!dialog){dialog=document.createElement('dialog');dialog.id='ticketDetail';dialog.style.cssText='width:min(780px,90vw);max-height:85vh;overflow:auto;border:1px solid #ccd;border-radius:10px';document.body.appendChild(dialog);}
  const staff=ACTOR.role==='agent'||ACTOR.role==='tenant_admin';
  const choices=staff?'<option value="public">public</option><option value="internal">internal</option>':'<option value="public">public</option>';
  dialog.innerHTML='<button id="closeDetail" style="float:right">关闭窗口</button><h2>'+esc(ticket.title)+'</h2><p>'+esc(ticket.description)+'</p><p>状态: '+esc(ticket.status)+' · 版本: '+esc(ticket.version)+'</p><p>首次响应期限: '+esc(ticket.first_response_due_at)+'<br>解决期限: '+esc(ticket.resolution_due_at)+'</p><div id="ticketActions"></div><h3>评论</h3><div id="commentList"></div><form id="commentForm"><textarea name="body" required placeholder="填写评论"></textarea><select name="visibility">'+choices+'</select><button>发送</button></form><p id="detailMessage"></p>';
  dialog.querySelector('#closeDetail').onclick=()=>dialog.close();
  const comments=dialog.querySelector('#commentList');
  (ticket.comments||[]).forEach(c=>{const row=document.createElement('p');row.textContent=(c.visibility||'public')+' · '+c.created_at+' · '+c.body;comments.appendChild(row);});
  const actions=dialog.querySelector('#ticketActions');
  async function mutate(action,payload){
    try{await ticketAction(id,action,payload);await openTicket(id); if(typeof load==='function')load();if(typeof loadTickets==='function')loadTickets();}
    catch(e){
      if(e.message.includes('VERSION_CONFLICT')){
        await openTicket(id);
        document.getElementById('detailMessage').textContent='工单已更新，详情已刷新，请重试。';
      }else{dialog.querySelector('#detailMessage').textContent=e.message;}
    }
  }
  function action(label,fn){const b=document.createElement('button');b.textContent=label;b.onclick=fn;actions.appendChild(b);}
  if(staff){
    if(ACTOR.role==='tenant_admin' && ['new','open'].includes(ticket.status)){
      const users=await api('/api/tenants/'+encodeURIComponent(ACTOR.tenant_id)+'/users');
      const select=document.createElement('select');
      (users.items||[]).filter(u=>u.role==='agent').forEach(u=>{const o=document.createElement('option');o.value=u.id;o.textContent=u.username;select.appendChild(o);});
      actions.appendChild(select);action('指派',()=>mutate('assign',{assignee_id:select.value}));
    }
    if(ticket.status==='open'){action('挂起',()=>mutate('suspend'));action('解决',()=>{const note=prompt('解决说明');if(note)mutate('resolve',{resolution_note:note});});}
    if(ticket.status==='pending')action('恢复',()=>mutate('resume'));
    if(ticket.status==='resolved')action('关闭',()=>mutate('close'));
    if(['resolved','closed'].includes(ticket.status))action('重新打开',()=>mutate('reopen'));
  }
  dialog.querySelector('#commentForm').onsubmit=async event=>{event.preventDefault();const form=event.currentTarget;try{await api('/api/tickets/'+encodeURIComponent(id)+'/comments',{method:'POST',body:JSON.stringify({body:form.elements.body.value,visibility:form.elements.visibility.value})});await openTicket(id);}catch(e){dialog.querySelector('#detailMessage').textContent=e.message;}};
  if(!dialog.open)dialog.showModal();
}
document.querySelector('.logout').onclick=async event=>{event.preventDefault();await api('/api/auth/logout',{method:'POST',body:'{}'});location.href='/app/login';};
"""


_TICKET_COLS = (
    "[{label:'ID',key:'id'},{label:'标题',key:'title'},{label:'状态',key:'status'},"
    "{label:'优先级',key:'priority'},{label:'负责人',key:'assignee_id'}]"
)


def _shell(title: str, nav_items, body: str, script: str, actor: dict) -> str:
    nav = "".join(f'<a href="#{anchor}">{label}</a>' for anchor, label in nav_items)
    who = html.escape(f"{actor.get('username') or actor.get('id')} / {actor.get('role')} / {actor.get('tenant_id')}")
    return (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{title}</title><style>{_SHELL_STYLE}</style></head><body>"
        f"<header><h1>{title}</h1><nav>{nav}</nav>"
        f"<span class=\"muted\" style=\"color:#cfe0f5\">{who}</span>"
        "<a class=\"logout\" href=\"/app/login\">切换账号</a></header>"
        f"<main>{body}</main>"
        "<script>"
        f"var ACTOR = {json.dumps({'id': actor.get('id'), 'tenant_id': actor.get('tenant_id'), 'role': actor.get('role')}, ensure_ascii=False)};\n"
        f"{_SHARED_JS}\n{script}</script></body></html>"
    )


def _employee_page(actor: dict) -> str:
    body = (
        '<section id="new"><h2>新建工单</h2>'
        '<form id="ticketForm">'
        '<input id="t_title" placeholder="标题 title" value="">'
        '<input id="t_desc" placeholder="描述 description" value="">'
        '<select id="t_priority"><option>P1</option><option>P2</option><option selected>P3</option><option>P4</option></select>'
        '<button type="submit">提交工单</button></form>'
        '<div class="muted" id="ticketMsg"></div></section>'
        '<section id="my"><h2>我的工单</h2><div id="myTickets"></div></section>'
    )
    script = f"""
document.getElementById('ticketForm').addEventListener('submit', async function(ev){{
  ev.preventDefault();
  const msg=document.getElementById('ticketMsg');
  try{{
    const t = await api('/api/tickets', {{method:'POST', body: JSON.stringify({{
      title: document.getElementById('t_title').value.trim() || '未命名工单',
      description: document.getElementById('t_desc').value.trim() || '无描述',
      priority: document.getElementById('t_priority').value
    }})}});
    msg.textContent = '已创建 ' + t.id + '，首次响应期限 ' + t.first_response_due_at + '，解决期限 ' + t.resolution_due_at;
    load();
  }}catch(e){{ msg.textContent = '失败: ' + e.message; }}
}});
async function load(){{
  try{{
    const data = await allTickets();
    fillTable('myTickets', (data && data.items) || [], {_TICKET_COLS});
  }}catch(e){{ document.getElementById('myTickets').textContent = '加载失败: ' + e.message; }}
}}
load();
"""
    return _shell("甲方员工工作台", [("my", "我的工单"), ("new", "新建工单")], body, script, actor)


def _agent_page(actor: dict) -> str:
    cols = (
        "[{label:'ID',key:'id'},{label:'标题',key:'title'},{label:'状态',key:'status'},"
        "{label:'优先级',key:'priority'},{label:'负责人',key:'assignee_id'},{label:'操作',render:function(t){"
        "return '<button data-act=\"assign\" data-id=\"'+esc(t.id)+'\" data-version=\"'+esc(t.version)+'\">指派给我</button>';}}]"
    )
    mine_cols = (
        "[{label:'ID',key:'id'},{label:'标题',key:'title'},{label:'状态',key:'status'},"
        "{label:'优先级',key:'priority'},{label:'操作',render:function(t){"
        "return '<button data-act=\"suspend\" data-id=\"'+esc(t.id)+'\" data-version=\"'+esc(t.version)+'\">挂起</button> '"
        "+'<button data-act=\"resolve\" data-id=\"'+esc(t.id)+'\" data-version=\"'+esc(t.version)+'\">解决</button>';}}]"
    )
    body = (
        '<section id="queue-section"><h2>待处理队列</h2><div id="queue"></div></section>'
        '<section id="mine"><h2>我负责的工单</h2><div id="mineTickets"></div></section>'
    )
    script = f"""
async function load(){{
  try{{
    const data = await allTickets();
    const all = (data && data.items) || [];
    fillTable('queue', all.filter(function(t){{ return t.status === 'new' && !t.assignee_id; }}), {cols});
    fillTable('mineTickets', all.filter(function(t){{ return t.assignee_id === ACTOR.id; }}), {mine_cols});
  }}catch(e){{ document.getElementById('queue').textContent = '加载失败: ' + e.message; }}
}}
document.addEventListener('click', async function(ev){{
  const btn = ev.target.closest ? ev.target.closest('button[data-act]') : null;
  if(!btn){{ return; }}
  const id = btn.getAttribute('data-id');
  const act = btn.getAttribute('data-act');
  try{{
    if(act === 'assign'){{
      await ticketAction(id, 'assign', {{assignee_id: ACTOR.id}});
    }} else if(act === 'suspend'){{
      await ticketAction(id, 'suspend');
    }} else if(act === 'resolve'){{
      const note = window.prompt('请输入解决说明');
      if(!note){{ return; }}
      await ticketAction(id, 'resolve', {{resolution_note: note}});
    }}
    load();
  }}catch(e){{
    if(e.message.includes('VERSION_CONFLICT')){{
      load();
      window.alert('工单已更新，列表已刷新，请重试。');
    }}else{{ window.alert('操作失败: ' + e.message); }}
  }}
}});
load();
"""
    return _shell("租户坐席工作台", [("queue", "待处理队列"), ("mine", "我负责的工单")], body, script, actor)


def _tenant_admin_page(actor: dict) -> str:
    body = (
        '<section id="tickets"><h2>本租户工单</h2><div id="allTickets"></div></section>'
        '<section id="members"><h2>成员</h2>'
        '<form id="userForm">'
        '<input id="u_username" placeholder="username">'
        '<input id="u_password" type="password" placeholder="password" value="Passw0rd!">'
        '<select id="u_role"><option value="employee">employee</option>'
        '<option value="agent">agent</option><option value="tenant_admin">tenant_admin</option></select>'
        '<button type="submit">创建成员</button></form>'
        '<div id="membersList"></div></section>'
        '<section id="sla"><h2>SLA 策略</h2>'
        '<form id="slaForm">'
        '<select id="s_priority"><option>P1</option><option>P2</option><option selected>P3</option><option>P4</option></select>'
        '<input id="s_fr" type="number" value="30" placeholder="first_response_minutes">'
        '<input id="s_res" type="number" value="240" placeholder="resolution_minutes">'
        '<button type="submit">保存策略</button></form>'
        '<div id="slaList"></div></section>'
        '<section id="calendar"><h2>工作时间与节假日</h2><form id="calendarForm"><input name="weekdays" value="1,2,3,4,5" aria-label="工作日"><input name="start" type="time" value="09:00"><input name="end" type="time" value="18:00"><button>保存工作时间</button></form><form id="holidayForm"><input name="date" type="date" required><button>新增节假日</button></form><p id="calendarStatus"></p><button id="scanSla">扫描告警</button><div id="alertList"></div></section>'
        '<section id="stats"><h2>统计</h2><div id="statsBox"></div></section>'
        '<section id="audit"><h2>审计</h2><div id="auditBox"></div></section>'
    )
    script = f"""
async function loadTickets(){{
  try{{
    const data = await allTickets();
    fillTable('allTickets', (data && data.items) || [], {_TICKET_COLS});
  }}catch(e){{ document.getElementById('allTickets').textContent = '加载失败: ' + e.message; }}
}}
async function loadMembers(){{
  const box = document.getElementById('membersList');
  try{{
    const data = await api('/api/tenants/' + ACTOR.tenant_id + '/users');
    fillTable('membersList', (data && data.items) || [], [{{label:'ID',key:'id'}},{{label:'用户名',key:'username'}},{{label:'角色',key:'role'}}]);
  }}catch(e){{ box.textContent = '加载失败: ' + e.message; }}
}}
async function loadSla(){{
  const box = document.getElementById('slaList');
  try{{
    const data = await api('/api/sla-policies');
    const items = (data && data.items) || [];
    fillTable('slaList', items, [{{label:'优先级',key:'priority'}},{{label:'首次响应(分钟)',key:'first_response_minutes'}},{{label:'解决(分钟)',key:'resolution_minutes'}}]);
  }}catch(e){{ box.textContent = '加载失败: ' + e.message; }}
}}
async function loadStats(){{
  const box = document.getElementById('statsBox');
  try{{
    const data = await api('/api/stats/overview');
    const by = (data && data.by_status) || {{}};
    box.innerHTML = '<p>工单总数: ' + esc(data.total) + '，超时工单: ' + esc(data.sla_overdue) + '</p>' +
      '<p>new: ' + esc(by.new) + ' / open: ' + esc(by.open) + ' / pending: ' + esc(by.pending) +
      ' / resolved: ' + esc(by.resolved) + ' / closed: ' + esc(by.closed) + '</p>';
  }}catch(e){{ box.textContent = '加载失败: ' + e.message; }}
}}
async function loadAudit(){{
  try{{
    const data = await api('/api/audit-logs');
    fillTable('auditBox', (data && data.entries) || [], [{{label:'时间',key:'created_at'}},{{label:'动作',key:'action'}},{{label:'操作者',key:'actor_id'}},{{label:'工单',key:'ticket_id'}}]);
  }}catch(e){{ document.getElementById('auditBox').textContent = '加载失败: ' + e.message; }}
}}
document.getElementById('userForm').addEventListener('submit', async function(ev){{
  ev.preventDefault();
  try{{
    await api('/api/tenants/' + ACTOR.tenant_id + '/users', {{method:'POST', body: JSON.stringify({{
      username: document.getElementById('u_username').value.trim(),
      password: document.getElementById('u_password').value,
      role: document.getElementById('u_role').value
    }})}});
    document.getElementById('u_username').value = '';
    loadMembers();
  }}catch(e){{ window.alert('创建成员失败: ' + e.message); }}
}});
document.getElementById('slaForm').addEventListener('submit', async function(ev){{
  ev.preventDefault();
  try{{
    await api('/api/sla-policies/' + document.getElementById('s_priority').value, {{method:'PUT', body: JSON.stringify({{
      priority: document.getElementById('s_priority').value,
      first_response_minutes: Number(document.getElementById('s_fr').value),
      resolution_minutes: Number(document.getElementById('s_res').value)
    }})}});
    loadSla();
  }}catch(e){{ window.alert('保存策略失败: ' + e.message); }}
}});

async function loadCalendar(){{
  const hours=await api('/api/work-hours');const form=document.getElementById('calendarForm');
  form.elements.weekdays.value=hours.weekdays.join(',');form.elements.start.value=hours.start;form.elements.end.value=hours.end;
  const holidays=await api('/api/holidays');document.getElementById('calendarStatus').textContent='UTC · '+(holidays.holidays||[]).join(', ');
  const alerts=await api('/api/sla/alerts');fillTable('alertList',alerts.alerts||[],[{{label:'工单',key:'ticket_id'}},{{label:'类型',key:'alert_type'}},{{label:'期限',key:'due_at'}}]);
}}
document.getElementById('calendarForm').onsubmit=async event=>{{event.preventDefault();const f=event.currentTarget;try{{await api('/api/work-hours',{{method:'PUT',body:JSON.stringify({{weekdays:f.elements.weekdays.value.split(',').map(Number),start:f.elements.start.value,end:f.elements.end.value,timezone:'UTC'}})}});await loadCalendar();}}catch(e){{alert(e.message);}}}};
document.getElementById('holidayForm').onsubmit=async event=>{{event.preventDefault();try{{await api('/api/holidays',{{method:'POST',body:JSON.stringify({{date:event.currentTarget.elements.date.value}})}});await loadCalendar();}}catch(e){{alert(e.message);}}}};
document.getElementById('scanSla').onclick=async()=>{{try{{await api('/api/sla/scan',{{method:'POST',body:'{{}}'}});await loadCalendar();await loadStats();}}catch(e){{alert(e.message);}}}};
loadTickets(); loadMembers(); loadSla(); loadStats(); loadAudit();loadCalendar().catch(e=>alert(e.message));
"""
    return _shell(
        "租户管理员工作台",
        [("tickets", "本租户工单"), ("members", "成员"), ("sla", "SLA 策略"), ("stats", "统计"), ("audit", "审计")],
        body,
        script,
        actor,
    )


def _platform_admin_page(actor: dict) -> str:
    body = (
        '<section id="tenants"><h2>租户管理</h2>'
        '<form id="tenantForm">'
        '<input id="t_id" placeholder="租户 ID (例如 tenant-a)">'
        '<input id="t_name" placeholder="租户名称">'
        '<button type="submit">创建租户</button></form>'
        '<div id="tenantList"></div></section>'
        '<section id="accounts"><h2>平台账号</h2>'
        '<form id="platformUserForm">'
        '<input id="p_username" placeholder="username">'
        '<input id="p_password" type="password" placeholder="password" value="Passw0rd!">'
        '<select id="p_role"><option value="platform_admin">platform_admin</option></select>'
        '<button type="submit">创建平台账号</button></form>'
        '<div id="platformUserList"></div></section>'
        '<section id="global"><h2>全局配置</h2>'
        '<p class="muted">全平台 SLA 工作日历：weekdays 1-5，09:00-18:00，时区 UTC；节假日按租户独立配置。</p>'
        '<div id="globalBox"></div></section>'
    )
    script = """
async function loadTenants(){
  const box = document.getElementById('tenantList');
  try{
    const data = await api('/api/tenants');
    fillTable('tenantList', (data && data.items) || [], [{label:'ID',key:'id'},{label:'名称',key:'name'},{label:'工单数',key:'ticket_count'}]);
  }catch(e){ box.textContent = '加载失败: ' + e.message; }
}
async function loadPlatformUsers(){
  const box = document.getElementById('platformUserList');
  try{
    const data = await api('/api/platform/users');
    fillTable('platformUserList', (data && data.items) || [], [{label:'ID',key:'id'},{label:'用户名',key:'username'},{label:'角色',key:'role'}]);
  }catch(e){ box.textContent = '加载失败: ' + e.message; }
}
async function loadGlobal(){
  const box = document.getElementById('globalBox');
  try{
    const data = await api('/api/platform/overview');
    box.innerHTML = '<p>租户总数: ' + esc(data.tenant_count) + '，工单总数: ' + esc(data.ticket_count) + '</p>';
  }catch(e){ box.textContent = '暂无可展示的汇总指标'; }
}
document.getElementById('tenantForm').addEventListener('submit', async function(ev){
  ev.preventDefault();
  const id = document.getElementById('t_id').value.trim();
  const name = document.getElementById('t_name').value.trim() || id;
  const payload = { name: name };
  if(id){ payload.tenant_id = id; }
  try{
    await api('/api/tenants', {method:'POST', body: JSON.stringify(payload)});
    document.getElementById('t_id').value = '';
    document.getElementById('t_name').value = '';
    loadTenants(); loadGlobal();
  }catch(e){ window.alert('创建租户失败: ' + e.message); }
});
document.getElementById('platformUserForm').addEventListener('submit', async function(ev){
  ev.preventDefault();
  try{
    await api('/api/platform/users', {method:'POST', body: JSON.stringify({
      username: document.getElementById('p_username').value.trim(),
      password: document.getElementById('p_password').value,
      role: document.getElementById('p_role').value
    })});
    document.getElementById('p_username').value = '';
    loadPlatformUsers();
  }catch(e){ window.alert('创建平台账号失败: ' + e.message); }
});
loadTenants(); loadPlatformUsers(); loadGlobal();
"""
    return _shell(
        "平台管理员工作台",
        [("tenants", "租户管理"), ("accounts", "平台账号"), ("global", "全局配置")],
        body,
        script,
        actor,
    )


_PAGE_RENDERERS = {
    "employee": _employee_page,
    "agent": _agent_page,
    "tenant_admin": _tenant_admin_page,
    "platform_admin": _platform_admin_page,
}


def _render_role_page(role: str, actor: dict) -> str:
    renderer = _PAGE_RENDERERS.get(role)
    if renderer is None:
        return _forbidden_page(actor)
    return renderer(actor)


def create_app():
    def application(environ, start_response):
        method = (environ.get("REQUEST_METHOD") or "GET").upper()
        raw_path = environ.get("PATH_INFO") or "/"
        query_string = environ.get("QUERY_STRING") or ""
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        raw_body = environ["wsgi.input"].read(length) if length > 0 else b""
        headers = {}
        for key, value in environ.items():
            if key.startswith("HTTP_"):
                name = key[5:].replace("_", "-").title()
                headers[name] = value
                headers[name.lower()] = value
        if environ.get("CONTENT_TYPE"):
            headers["Content-Type"] = environ["CONTENT_TYPE"]
            headers["content-type"] = environ["CONTENT_TYPE"]
        data_dir = _data_dir()
        with _LOCK:
            try:
                status, resp_headers, body = _dispatch(
                    method, raw_path, query_string, headers, raw_body, data_dir
                )
            except Exception as exc:  # noqa: BLE001
                status, resp_headers, body = _from_exception(exc)
        start_response(f"{status} {REASONS.get(status, 'OK')}", [(k, str(v)) for k, v in resp_headers.items()])
        return [body]

    return application


def main():
    from src.server import run_server

    run_server()


if __name__ == "__main__":
    main()
