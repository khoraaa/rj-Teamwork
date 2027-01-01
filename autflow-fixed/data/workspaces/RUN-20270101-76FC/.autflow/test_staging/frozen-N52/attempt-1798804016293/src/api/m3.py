"""HTTP interface layer for M3 「工单流转、版本冲突与并发解决」.

Single entry point ``handle_request(method, path, actor, body, data_dir, now=None)``
returning ``tuple[int, dict]`` (HTTP status + JSON body).  All ticket mutations
are delegated to ``src.m3.service`` and keep its ``error.code`` / HTTP status.

Routes:
  GET   /api/tickets/{id}
  PATCH /api/tickets/{id}
  POST  /api/tickets/{id}/assign
  POST  /api/tickets/{id}/suspend
  POST  /api/tickets/{id}/resume
  POST  /api/tickets/{id}/resolve
  POST  /api/tickets/{id}/close
  POST  /api/tickets/{id}/reopen
  GET   /api/sla-policies
  GET   /api/stats/overview
  GET   /api/audit-logs
  GET   /api/tenants
  GET   /api/holidays
"""
from __future__ import annotations

import inspect
import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.m3 import service as m3_service

JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}

STATUSES = ("new", "open", "pending", "resolved", "closed")
PRIORITIES = ("P1", "P2", "P3", "P4")
DEFAULT_POLICIES = {
    "P1": (30, 240),
    "P2": (60, 480),
    "P3": (120, 1440),
    "P4": (240, 2880),
}
ERROR_STATUS = {
    "UNAUTHENTICATED": 401,
    "FORBIDDEN": 403,
    "NOT_FOUND": 404,
    "INVALID_TRANSITION": 409,
    "VERSION_CONFLICT": 409,
    "VALIDATION_ERROR": 400,
}
_STATUS_CODE = {
    400: "VALIDATION_ERROR",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "VERSION_CONFLICT",
}
STATUS_BY_CODE = {
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    400: "VALIDATION_ERROR",
}

TICKETS_FILE = "tickets.json"
SLA_FILE = "sla.json"
TENANTS_FILE = "tenants.json"
AUDIT_FILE = "audit.json"
AUDIT_FILES = (AUDIT_FILE,)
TENANT_ROLES = ("tenant_admin", "agent", "employee")

_TRANSITIONS = ("assign", "suspend", "resume", "resolve", "close", "reopen")
_AUDIT_LOCK = threading.RLock()


class ApiError(Exception):
    """Transport-level error carrying a frozen ``error.code`` and HTTP status."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        self.status = int(status)
        self.code = str(code)
        self.message = message or str(code)
        super().__init__(f"{self.code}: {self.message}")


# --------------------------------------------------------------------------- #
# response helpers
# --------------------------------------------------------------------------- #
def _ok(payload: Any, status: int = 200) -> tuple[int, dict]:
    body = payload if isinstance(payload, dict) else {"items": payload}
    return int(status), body


def _error(status: int, code: str, message: str) -> tuple[int, dict]:
    return int(status), {"error": {"code": str(code), "message": str(message)}}


# --------------------------------------------------------------------------- #
# generic helpers
# --------------------------------------------------------------------------- #
def _to_dict(value: Any) -> dict:
    if isinstance(value, dict):
        return dict(value)
    for name in ("to_dict", "model_dump", "as_dict"):
        fn = getattr(value, name, None)
        if callable(fn):
            try:
                data = fn()
            except Exception:  # pragma: no cover - defensive
                data = None
            if isinstance(data, dict):
                return dict(data)
    return {}


def _resolve_now(now: str | None = None) -> str:
    for candidate in (now, os.environ.get("APP_NOW")):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_json(path: Path, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            text = handle.read()
    except OSError:
        return default
    if not text.strip():
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return default


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _require_actor(actor: Any) -> dict:
    if not isinstance(actor, dict):
        raise ApiError(401, "UNAUTHENTICATED", "缺少登录会话")
    role = str(actor.get("role") or "").strip().lower()
    actor_id = str(actor.get("id") or actor.get("user_id") or "").strip()
    raw_tenant = actor.get("tenant_id")
    tenant = raw_tenant.strip() if isinstance(raw_tenant, str) and raw_tenant.strip() else None
    if not role or not actor_id:
        raise ApiError(401, "UNAUTHENTICATED", "缺少登录会话")
    if role != "platform_admin" and not tenant:
        raise ApiError(401, "UNAUTHENTICATED", "缺少租户上下文")
    return {"id": actor_id, "user_id": actor_id, "tenant_id": tenant, "role": role}


def _call(fn: Any, values: dict, fallbacks: list[str]) -> Any:
    """Invoke a service function, matching its signature tolerantly."""
    if fn is None:
        raise ApiError(404, "NOT_FOUND", "unsupported operation")
    try:
        signature = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*[values[name] for name in fallbacks if name in values])
    params = [
        p
        for p in signature.parameters.values()
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
    ]
    args: list[Any] = []
    kwargs: dict[str, Any] = {}
    used: set[str] = set()
    for param in params:
        name = param.name
        if name in values:
            used.add(name)
            if param.kind == param.KEYWORD_ONLY:
                kwargs[name] = values[name]
            else:
                args.append(values[name])
        elif param.default is param.empty and param.kind != param.KEYWORD_ONLY:
            extra = next((n for n in fallbacks if n not in used), None)
            if extra is None:
                continue
            used.add(extra)
            args.append(values[extra])
    return fn(*args, **kwargs)


def _extract_error(exc: BaseException) -> tuple[int, str, str]:
    status: int | None = None
    code: str | None = None
    message = ""

    raw = None
    to_dict = getattr(exc, "to_dict", None)
    if callable(to_dict):
        try:
            raw = to_dict()
        except Exception:  # pragma: no cover - defensive
            raw = None
    if isinstance(raw, dict):
        inner = raw.get("error") if isinstance(raw.get("error"), dict) else None
        if inner is not None:
            if isinstance(inner.get("code"), str):
                code = inner["code"].strip()
            if isinstance(inner.get("message"), str):
                message = inner["message"]
        elif isinstance(raw.get("code"), str):
            code = raw["code"].strip()
            message = str(raw.get("message") or "")
        for key in ("status", "status_code", "http_status"):
            if isinstance(raw.get(key), int) and status is None:
                status = raw[key]

    for attr in ("http_status", "status", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int) and status is None:
            status = value
    if code is None:
        for attr in ("code", "error_code"):
            value = getattr(exc, attr, None)
            if isinstance(value, str) and value.strip():
                code = value.strip()
                break
    if code is None or code.isdigit():
        code = None
        for arg in getattr(exc, "args", ()) or ():
            if isinstance(arg, str) and arg.strip() and arg.strip().isupper() and not arg.strip().isdigit():
                code = arg.strip()
                break
    if status is None:
        for arg in getattr(exc, "args", ()) or ():
            if isinstance(arg, int):
                status = int(arg)
                break
    if not message:
        message = str(getattr(exc, "message", "") or "")
    if code is None and status is not None:
        code = STATUS_BY_CODE.get(status)
    if status is None and code is not None:
        status = ERROR_STATUS.get(code)
    if status is None:
        status = 500
    if code is None:
        code = _STATUS_CODE.get(status, "INTERNAL_ERROR")
    if not message:
        message = str(exc) or code
    return int(status), str(code), message


def _exception_response(exc: BaseException) -> tuple[int, dict] | None:
    has_code = any(isinstance(getattr(exc, a, None), str) for a in ("code", "error_code"))
    has_status = any(isinstance(getattr(exc, a, None), int) for a in ("status", "http_status", "status_code"))
    if isinstance(exc, ApiError):
        return _error(exc.status, exc.code, exc.message)
    if has_code or has_status:
        status, code, message = _extract_error(exc)
        return _error(status, code, message)
    if isinstance(exc, (ValueError, KeyError)):
        return _error(400, "VALIDATION_ERROR", str(exc) or "invalid request")
    return None


# --------------------------------------------------------------------------- #
# ticket / storage helpers
# --------------------------------------------------------------------------- #
def _ticket_payload(result: Any) -> dict:
    data = _to_dict(result)
    if isinstance(data.get("ticket"), dict) and "id" not in data:
        return dict(data["ticket"])
    if "id" not in data and isinstance(data.get("items"), list) and data["items"]:
        first = data["items"][0]
        if isinstance(first, dict):
            return dict(first)
    return data


def _read_tickets(data_root: Path) -> list[dict]:
    raw = _read_json(data_root / TICKETS_FILE, [])
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _load_sla_entry(data_root: Path, tenant_id: str | None) -> dict:
    document = _read_json(data_root / SLA_FILE, {})
    if not isinstance(document, dict):
        document = {}
    entry = document.get(tenant_id) if tenant_id else None
    if not isinstance(entry, dict):
        fallback = document.get("_default")
        entry = fallback if isinstance(fallback, dict) else {}
    return entry


def _policy_items(data_root: Path, tenant_id: str | None) -> list[dict]:
    entry = _load_sla_entry(data_root, tenant_id)
    raw = entry.get("policies") if isinstance(entry.get("policies"), dict) else {}
    items: list[dict] = []
    for priority in PRIORITIES:
        conf = raw.get(priority) if isinstance(raw.get(priority), dict) else {}
        default_fr, default_res = DEFAULT_POLICIES[priority]
        first = conf.get("first_response_minutes")
        resolution = conf.get("resolution_minutes")
        items.append(
            {
                "priority": priority,
                "first_response_minutes": int(first) if isinstance(first, (int, float)) and not isinstance(first, bool) else default_fr,
                "resolution_minutes": int(resolution) if isinstance(resolution, (int, float)) and not isinstance(resolution, bool) else default_res,
            }
        )
    for priority, conf in raw.items():
        if priority in PRIORITIES or not isinstance(conf, dict):
            continue
        first = conf.get("first_response_minutes")
        resolution = conf.get("resolution_minutes")
        items.append(
            {
                "priority": str(priority),
                "first_response_minutes": int(first) if isinstance(first, (int, float)) and not isinstance(first, bool) else 0,
                "resolution_minutes": int(resolution) if isinstance(resolution, (int, float)) and not isinstance(resolution, bool) else 0,
            }
        )
    return items


def _in_tenant(ticket: dict, tenant_id: str | None) -> bool:
    if not tenant_id:
        return True
    return str(ticket.get("tenant_id") or "").strip() == tenant_id


def _is_overdue(ticket: dict, now_dt: datetime) -> bool:
    status = str(ticket.get("status") or "").strip().lower()
    if status in ("resolved", "closed"):
        return False
    due = _parse_instant(ticket.get("resolution_due_at"))
    if due is None:
        return False
    return due < now_dt


def _normalize_audit_entries(raw: Any) -> list[dict]:
    entries: list[dict] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                entries.append(dict(item))
        return entries
    if isinstance(raw, dict):
        if isinstance(raw.get("entries"), list):
            for item in raw["entries"]:
                if isinstance(item, dict):
                    entries.append(dict(item))
            return entries
        for key, value in raw.items():
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        entry = dict(item)
                        entry.setdefault("tenant_id", key)
                        entries.append(entry)
    return entries


def _audit_path(data_root: Path) -> Path:
    """All modules share a single audit document: data/audit.json."""
    return data_root / AUDIT_FILE


def _read_audit_entries(data_root: Path) -> list[dict]:
    path = _audit_path(data_root)
    with _AUDIT_LOCK:
        return _normalize_audit_entries(_read_json(path, []))


def _append_audit_entry(data_root: Path, entry: dict) -> None:
    path = _audit_path(data_root)
    record = dict(entry)
    record.setdefault("id", f"AL-{uuid.uuid4().hex[:12]}")
    record.setdefault("created_at", _resolve_now())
    try:
        with _AUDIT_LOCK:
            entries = _normalize_audit_entries(_read_json(path, []))
            entries.append(record)
            _atomic_write_json(path, entries)
    except Exception:  # pragma: no cover - audit must never break flow
        pass


def _audit_payload(data_root: Path, tenant: str | None) -> dict:
    entries = _read_audit_entries(data_root)
    if tenant:
        entries = [e for e in entries if str(e.get("tenant_id") or "").strip() == tenant]
    normalized: list[dict] = []
    for entry in entries:
        normalized.append(
            {
                **entry,
                "action": entry.get("action") or entry.get("event") or "",
                "actor_id": entry.get("actor_id") or entry.get("user_id") or entry.get("id") or "",
                "ticket_id": entry.get("ticket_id"),
                "created_at": entry.get("created_at") or entry.get("timestamp") or "",
            }
        )
    return {"entries": normalized}


def _tenant_names(data_root: Path) -> dict[str, str]:
    names: dict[str, str] = {}
    raw = _read_json(data_root / TENANTS_FILE, None)
    records: list[tuple[str, dict]] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                tid = str(item.get("id") or item.get("tenant_id") or "").strip()
                if tid:
                    records.append((tid, item))
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        tid = str(item.get("id") or item.get("tenant_id") or "").strip()
                        if tid:
                            records.append((tid, item))
                        elif isinstance(key, str) and key:
                            records.append((key, item))
            elif isinstance(value, dict):
                tid = str(value.get("id") or value.get("tenant_id") or key or "").strip()
                if tid:
                    records.append((tid, value))
    for tid, item in records:
        name = item.get("name") or item.get("title") or tid
        names[tid] = str(name)
    return names


def _tenants_payload(data_root: Path, actor: dict) -> dict:
    names = _tenant_names(data_root)
    tickets = _read_tickets(data_root)
    counts: dict[str, int] = {}
    for ticket in tickets:
        tid = str(ticket.get("tenant_id") or "").strip()
        if tid:
            counts[tid] = counts.get(tid, 0) + 1
    for tid in counts:
        names.setdefault(tid, tid)
    document = _read_json(data_root / SLA_FILE, {})
    if isinstance(document, dict):
        for key in document:
            if isinstance(key, str) and key and key != "_default":
                names.setdefault(key, key)

    if actor["role"] == "tenant_admin":
        allowed = {actor["tenant_id"]} if actor.get("tenant_id") else set()
    else:
        allowed = None

    items: list[dict] = []
    for tid, name in names.items():
        if allowed is not None and tid not in allowed:
            continue
        items.append({"id": tid, "name": name or tid, "ticket_count": int(counts.get(tid, 0))})
    items.sort(key=lambda item: item["id"])
    return {"items": items}


# --------------------------------------------------------------------------- #
# M7 delegation (statistics / audit / platform tenancy are owned by M7)
# --------------------------------------------------------------------------- #
def _m7_service() -> Any:
    """Lazily import ``src.m7.service``; ``None`` when the module is absent."""
    try:
        from src.m7 import service as m7_service  # local import: optional dependency
    except Exception:  # pragma: no cover - defensive
        return None
    return m7_service


def _m7_delegate(name: str, args: tuple, fallback: Any) -> Any:
    svc = _m7_service()
    fn = getattr(svc, name, None) if svc is not None else None
    if not callable(fn):
        return fallback()
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 - remapping into frozen envelope
        converted = _exception_response(exc)
        if converted is not None:
            status, payload = converted
            inner = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            raise ApiError(status, str(inner.get("code") or "INTERNAL_ERROR"), str(inner.get("message") or "")) from exc
        raise


def _stats_overview(data_root: Path, ctx: dict, now: str | None) -> dict:
    result = _m7_delegate(
        "get_stats_overview",
        (ctx, str(data_root), now),
        lambda: _local_stats_overview(data_root, ctx, now),
    )
    data = _to_dict(result)
    by_status = data.get("by_status") if isinstance(data.get("by_status"), dict) else {}
    normalized = {status: int(by_status.get(status, 0) or 0) for status in STATUSES}
    for key, value in by_status.items():
        if key not in normalized and isinstance(value, int) and not isinstance(value, bool):
            normalized[str(key)] = value
    return {
        "tenant_id": ctx["tenant_id"],
        "total": int(data.get("total") or 0),
        "by_status": normalized,
        "sla_overdue": int(data.get("sla_overdue") or 0),
        "generated_at": data.get("generated_at") or _resolve_now(now),
    }


def _local_stats_overview(data_root: Path, ctx: dict, now: str | None) -> dict:
    """Fallback used only when ``src.m7.service`` is unavailable."""
    tenant = ctx["tenant_id"]
    now_dt = _parse_instant(_resolve_now(now)) or datetime.now(timezone.utc)
    tickets = [t for t in _read_tickets(data_root) if _in_tenant(t, tenant)]
    by_status = {status: 0 for status in STATUSES}
    overdue_ids: set[str] = set()
    for ticket in tickets:
        status = str(ticket.get("status") or "").strip() or "new"
        by_status[status] = by_status.get(status, 0) + 1
        if _is_overdue(ticket, now_dt):
            overdue_ids.add(str(ticket.get("id") or ""))
    entry = _load_sla_entry(data_root, tenant)
    alerts = entry.get("alerts") if isinstance(entry.get("alerts"), list) else []
    for alert in alerts:
        if isinstance(alert, dict) and str(alert.get("alert_type") or "").upper() == "OVERDUE":
            if alert.get("ticket_id"):
                overdue_ids.add(str(alert.get("ticket_id")))
    overdue_ids.discard("")
    return {
        "tenant_id": tenant,
        "total": len(tickets),
        "by_status": by_status,
        "sla_overdue": len(overdue_ids),
        "generated_at": _resolve_now(now),
    }


def _audit_logs(data_root: Path, ctx: dict) -> dict:
    result = _m7_delegate(
        "list_audit_logs",
        (ctx, str(data_root)),
        lambda: _audit_payload(data_root, ctx["tenant_id"]),
    )
    data = _to_dict(result)
    raw_entries = data.get("entries") if isinstance(data.get("entries"), list) else []
    tenant = ctx["tenant_id"]
    entries: list[dict] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        # strict tenant isolation: never surface entries without an owning tenant
        if str(entry.get("tenant_id") or "").strip() != tenant:
            continue
        entries.append(
            {
                **entry,
                "action": entry.get("action") or entry.get("event") or "",
                "actor_id": entry.get("actor_id") or entry.get("user_id") or "",
                "ticket_id": entry.get("ticket_id"),
                "created_at": entry.get("created_at") or entry.get("timestamp") or "",
            }
        )
    entries.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return {"entries": entries}


def _tenants_list(data_root: Path, ctx: dict) -> dict:
    result = _m7_delegate(
        "list_tenants",
        (ctx, str(data_root)),
        lambda: _tenants_payload(data_root, ctx),
    )
    data = _to_dict(result)
    raw_items = data.get("items") if isinstance(data.get("items"), list) else []
    items: list[dict] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        tenant_id = str(item.get("id") or item.get("tenant_id") or "").strip()
        if not tenant_id:
            continue
        items.append(
            {
                "id": tenant_id,
                "name": str(item.get("name") or tenant_id),
                "ticket_count": int(item.get("ticket_count") or 0),
            }
        )
    items.sort(key=lambda entry: entry["id"])
    return {"items": items, "total": len(items)}


# --------------------------------------------------------------------------- #
# route handlers
# --------------------------------------------------------------------------- #
def _ticket_detail(method: str, ticket_id: str, actor: Any, body: dict, data_root: Path, now: str | None) -> tuple[int, dict]:
    ctx = _require_actor(actor)
    if method == "GET":
        result = _call(
            getattr(m3_service, "get_ticket", None),
            {"ticket_id": ticket_id, "actor": ctx, "data_dir": str(data_root), "now": now},
            ["ticket_id", "actor", "data_dir", "now"],
        )
        return _ok(_ticket_payload(result))
    if method in ("PATCH", "PUT"):
        patch = dict(body) if isinstance(body, dict) else {}
        result = _call(
            getattr(m3_service, "update_ticket", None),
            {
                "ticket_id": ticket_id,
                "patch": patch,
                "actor": ctx,
                "data_dir": str(data_root),
                "now": now,
            },
            ["ticket_id", "patch", "actor", "data_dir", "now"],
        )
        payload = _ticket_payload(result)
        _append_audit_entry(
            data_root,
            {
                "action": "UPDATE",
                "actor_id": ctx["id"],
                "ticket_id": ticket_id,
                "tenant_id": payload.get("tenant_id") or ctx["tenant_id"],
                "created_at": _resolve_now(now),
            },
        )
        return _ok(payload)
    raise ApiError(405, "METHOD_NOT_ALLOWED", f"method {method} not allowed")


def _ticket_transition(
    action: str, ticket_id: str, actor: Any, body: dict, data_root: Path, now: str | None
) -> tuple[int, dict]:
    ctx = _require_actor(actor)
    payload_body = body if isinstance(body, dict) else {}
    values: dict[str, Any] = {
        "ticket_id": ticket_id,
        "actor": ctx,
        "data_dir": str(data_root),
        "now": now,
    }
    fallbacks = ["ticket_id", "actor", "data_dir", "now"]

    if action == "assign":
        assignee = payload_body.get("assignee_id")
        if assignee is None:
            assignee = payload_body.get("assignee")
        values["assignee_id"] = assignee
        fn = getattr(m3_service, "assign_ticket", None)
    elif action == "resolve":
        note = payload_body.get("resolution_note")
        if note is None:
            note = payload_body.get("note")
        version = payload_body.get("version")
        if version is None:
            version = payload_body.get("expected_version")
        values["resolution_note"] = note
        values["version"] = version
        fn = getattr(m3_service, "resolve_ticket", None)
    else:
        fn = getattr(m3_service, f"{action}_ticket", None)

    result = _call(fn, values, fallbacks)
    payload = _ticket_payload(result)
    _append_audit_entry(
        data_root,
        {
            "action": action.upper(),
            "actor_id": ctx["id"],
            "ticket_id": ticket_id,
            "tenant_id": payload.get("tenant_id") or ctx["tenant_id"],
            "created_at": _resolve_now(now),
        },
    )
    return _ok(payload)


def _dispatch(
    method: str, segments: list[str], actor: Any, body: dict, data_root: Path, now: str | None
) -> tuple[int, dict]:
    if segments and segments[0] == "api":
        segments = segments[1:]
    if not segments:
        raise ApiError(404, "NOT_FOUND", "route not found")

    resource = segments[0]
    tail = segments[1:]

    if resource == "tickets":
        if len(tail) == 1:
            return _ticket_detail(method, tail[0], actor, body, data_root, now)
        if len(tail) == 2 and tail[1] in _TRANSITIONS:
            action = tail[1]
            if method != "POST":
                raise ApiError(405, "METHOD_NOT_ALLOWED", f"method {method} not allowed")
            return _ticket_transition(action, tail[0], actor, body, data_root, now)
        raise ApiError(404, "NOT_FOUND", "route not found")

    if resource == "sla-policies" and not tail:
        if method != "GET":
            raise ApiError(405, "METHOD_NOT_ALLOWED", f"method {method} not allowed")
        ctx = _require_actor(actor)
        if ctx["role"] not in TENANT_ROLES:
            raise ApiError(403, "FORBIDDEN", "平台管理员不能访问租户 SLA 配置")
        return _ok({"items": _policy_items(data_root, ctx["tenant_id"])})

    if resource == "holidays" and not tail:
        if method != "GET":
            raise ApiError(405, "METHOD_NOT_ALLOWED", f"method {method} not allowed")
        ctx = _require_actor(actor)
        if ctx["role"] not in TENANT_ROLES:
            raise ApiError(403, "FORBIDDEN", "平台管理员不能访问租户工作日历")
        entry = _load_sla_entry(data_root, ctx["tenant_id"])
        holidays = entry.get("holidays") if isinstance(entry.get("holidays"), list) else []
        dates = []
        for item in holidays:
            if isinstance(item, str):
                dates.append(item)
            elif isinstance(item, dict) and isinstance(item.get("date"), str):
                dates.append(item["date"])
        return _ok(
            {
                "tenant_id": ctx["tenant_id"],
                "items": holidays,
                "holidays": holidays,
                "dates": sorted({d for d in dates if d}),
            }
        )

    if resource == "stats" and tail == ["overview"]:
        if method != "GET":
            raise ApiError(405, "METHOD_NOT_ALLOWED", f"method {method} not allowed")
        ctx = _require_actor(actor)
        if ctx["role"] != "tenant_admin" or not ctx["tenant_id"]:
            raise ApiError(403, "FORBIDDEN", "仅租户管理员可查看本租户统计")
        return _ok(_stats_overview(data_root, ctx, now))

    if resource == "audit-logs" and not tail:
        if method != "GET":
            raise ApiError(405, "METHOD_NOT_ALLOWED", f"method {method} not allowed")
        ctx = _require_actor(actor)
        if ctx["role"] != "tenant_admin" or not ctx["tenant_id"]:
            raise ApiError(403, "FORBIDDEN", "仅租户管理员可查看本租户审计日志")
        return _ok(_audit_logs(data_root, ctx))

    if resource == "tenants" and not tail:
        if method != "GET":
            raise ApiError(405, "METHOD_NOT_ALLOWED", f"method {method} not allowed")
        ctx = _require_actor(actor)
        if ctx["role"] != "platform_admin":
            raise ApiError(403, "FORBIDDEN", "仅平台管理员可查看租户列表")
        return _ok(_tenants_list(data_root, ctx))

    raise ApiError(404, "NOT_FOUND", "route not found")


def handle_request(
    method: str,
    path: str,
    actor: dict | None,
    body: dict | None,
    data_dir: str,
    now: str | None = None,
) -> tuple[int, dict]:
    """Entry point: dispatch one HTTP request to the M3 business layer."""
    verb = str(method or "").strip().upper()
    raw_path = str(path or "").split("?", 1)[0].split("#", 1)[0]
    segments = [seg for seg in raw_path.split("/") if seg]
    payload = dict(body) if isinstance(body, dict) else {}
    root = Path(data_dir) if isinstance(data_dir, (str, os.PathLike)) and str(data_dir).strip() else Path("data")
    try:
        return _dispatch(verb, segments, actor, payload, root, now)
    except ApiError as exc:
        return _error(exc.status, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - mapped to frozen error envelope
        converted = _exception_response(exc)
        if converted is not None:
            return converted
        return _error(500, "INTERNAL_ERROR", str(exc) or "internal error")


__all__ = ["handle_request", "JSON_HEADERS"]
