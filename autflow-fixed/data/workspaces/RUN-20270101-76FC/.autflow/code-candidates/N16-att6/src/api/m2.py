"""HTTP interface layer for M2 「工单创建与期限展示」.

Exposes a single entry point ``handle_request`` that maps HTTP method/path to
the M2 business layer (``src.m2.service``) and returns ``{status, headers, body}``.
All responses are JSON; errors carry a fixed ``error.code``.
"""
from __future__ import annotations

import importlib
import inspect
import logging
import os
from typing import Any, Callable

JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}

_LOGGER = logging.getLogger(__name__)


def _debug_reraise() -> bool:
    """Only re-raise unexpected errors when an explicit debug switch is on."""
    flag = os.environ.get("API_DEBUG_RERAISE") or os.environ.get("M2_DEBUG_RERAISE")
    return str(flag or "").strip().lower() in ("1", "true", "yes", "on")


def _has_error_envelope(exc: Any) -> bool:
    """True when ``exc`` carries the frozen {status, code} error contract."""
    return getattr(exc, "status", None) is not None and getattr(exc, "code", None) is not None


# --------------------------------------------------------------------------- #
# response helpers
# --------------------------------------------------------------------------- #
def _response(status: int, payload: Any) -> dict:
    body = payload if isinstance(payload, dict) else {"items": payload}
    return {"status": int(status), "headers": dict(JSON_HEADERS), "body": body}


def _error(status: int, code: str, message: str) -> dict:
    return _response(status, {"error": {"code": code, "message": message}})


def _error_from_service_error(exc: Any) -> dict:
    status = int(getattr(exc, "status", 400) or 400)
    code = getattr(exc, "code", None) or "VALIDATION_ERROR"
    message = getattr(exc, "message", "") or ""
    to_dict = getattr(exc, "to_dict", None)
    if callable(to_dict):
        try:
            raw = to_dict()
        except Exception:  # pragma: no cover - defensive
            raw = None
        if isinstance(raw, dict):
            if isinstance(raw.get("error"), dict) and raw["error"].get("code"):
                return {"status": status, "headers": dict(JSON_HEADERS), "body": raw}
            if raw.get("code"):
                return _error(status, str(raw.get("code")), str(raw.get("message", message)))
    return _error(status, str(code), str(message))


# --------------------------------------------------------------------------- #
# request parsing helpers
# --------------------------------------------------------------------------- #
def _clean_path(path: str) -> list[str]:
    raw = str(path or "")
    for sep in ("?", "#"):
        if sep in raw:
            raw = raw.split(sep, 1)[0]
    return [part for part in raw.split("/") if part]


def _cookies(headers: dict | None) -> dict:
    result: dict[str, str] = {}
    for key, value in (headers or {}).items():
        parts = str(value).split(";") if str(key).lower() == "cookie" else []
        for chunk in parts:
            if "=" in chunk:
                name, val = chunk.split("=", 1)
                result[name.strip()] = val.strip()
    return result


def _body_dict(body: Any) -> dict:
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            import json

            parsed = json.loads(body.decode("utf-8") or "{}")
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if isinstance(body, str):
        try:
            import json

            parsed = json.loads(body or "{}")
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _service_module():
    return importlib.import_module("src.m2.service")


def _service_error_class():
    try:
        return getattr(_service_module(), "ServiceError", None)
    except Exception:
        return None


def _invoke(fn: Callable, values: dict) -> Any:
    """Call ``fn`` picking keyword arguments that match its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):  # pragma: no cover - builtins
        return fn(**values)
    params = list(sig.parameters.values())
    accepts_kwargs = any(p.kind == p.VAR_KEYWORD for p in params)
    kwargs: dict[str, Any] = {}
    for param in params:
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        if param.name in values:
            kwargs[param.name] = values[param.name]
        elif param.default is param.empty:
            raise TypeError(f"missing required argument: {param.name}")
    if accepts_kwargs:
        for key, val in values.items():
            kwargs.setdefault(key, val)
    return fn(**kwargs)


def _find_callable(module_names: tuple[str, ...], names: tuple[str, ...]):
    for module_name in module_names:
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        for name in names:
            fn = getattr(module, name, None)
            if callable(fn):
                return fn
    return None


# --------------------------------------------------------------------------- #
# actor resolution (delegated to M1 auth, imported lazily)
# --------------------------------------------------------------------------- #
class _Unauthenticated(Exception):
    pass


class _AuthUnavailable(Exception):
    """Session backend failed (IO/data error) — must surface as 500, never 401."""


# Single stable M1 entry point. No module/function guessing across the codebase.
AUTH_MODULE = "src.m1.service"
AUTH_RESOLVER_NAMES = ("resolve_session_actor", "resolve_actor", "resolve_session")


def _import_session_resolver() -> Callable | None:
    """Import the M1 session resolver from its one canonical location."""
    try:
        module = importlib.import_module(AUTH_MODULE)
    except Exception:  # pragma: no cover - M1 not delivered in this workspace
        return None
    for name in AUTH_RESOLVER_NAMES:
        fn = getattr(module, name, None)
        if callable(fn):
            return fn
    return None


def _call_session_resolver(resolver: Callable, values: dict) -> Any:
    """Invoke the M1 resolver, keeping real backend failures distinct from 401."""
    try:
        return _invoke(resolver, values)
    except TypeError as exc:
        if "missing required argument" not in str(exc):
            _LOGGER.warning("session resolver raised TypeError: %s", exc)
            raise _AuthUnavailable("session resolver failed") from exc
    except Exception as exc:
        if _has_error_envelope(exc):
            raise
        _LOGGER.warning("session resolver backend error: %r", exc)
        raise _AuthUnavailable("session resolver failed") from exc
    try:
        return resolver(values.get("session_id"))
    except TypeError as exc:
        _LOGGER.warning("session resolver signature mismatch: %s", exc)
        raise _AuthUnavailable("session resolver misconfigured") from exc
    except Exception as exc:
        if _has_error_envelope(exc):
            raise
        _LOGGER.warning("session resolver backend error: %r", exc)
        raise _AuthUnavailable("session resolver failed") from exc


def _resolve_actor(headers: dict | None, data_dir: str | None, now: str | None) -> dict:
    session_id = _cookies(headers).get("session_id")
    if not session_id:
        raise _Unauthenticated("missing session cookie")
    resolver = _import_session_resolver()
    if resolver is None:
        raise _Unauthenticated("session resolver unavailable")
    values = {
        "session_id": session_id,
        "sid": session_id,
        "headers": headers or {},
        "cookie": f"session_id={session_id}",
        "cookies": {"session_id": session_id},
        "data_dir": data_dir,
        "now": now,
    }
    actor = _call_session_resolver(resolver, values)
    if isinstance(actor, dict) and actor.get("actor") and not actor.get("id"):
        actor = actor["actor"]
    if not isinstance(actor, dict) or not actor.get("id"):
        raise _Unauthenticated("invalid session")
    actor.setdefault("user_id", actor.get("id"))
    return actor


# --------------------------------------------------------------------------- #
# route handlers
# --------------------------------------------------------------------------- #
def _create_ticket(body: dict, actor: dict, data_dir: str | None, now: str | None) -> dict:
    service = _service_module()
    create_ticket = getattr(service, "create_ticket", None)
    if create_ticket is None:
        return _error(500, "INTERNAL_ERROR", "create_ticket unavailable")
    payload = {
        "title": body.get("title"),
        "description": body.get("description"),
        "priority": body.get("priority"),
        "actor": actor,
        "data_dir": data_dir,
        "now": now,
    }
    result = _invoke(create_ticket, payload)
    if isinstance(result, dict) and isinstance(result.get("ticket"), dict):
        return _response(201, result["ticket"])
    return _response(201, result)


def _list_sla_policies(actor: dict, data_dir: str | None, now: str | None) -> dict:
    service = _service_module()
    list_sla_policies = getattr(service, "list_sla_policies", None)
    if list_sla_policies is None:
        return _error(500, "INTERNAL_ERROR", "list_sla_policies unavailable")
    result = _invoke(
        list_sla_policies,
        {"actor": actor, "data_dir": data_dir, "now": now},
    )
    if isinstance(result, dict) and result.get("items") is not None:
        return _response(200, result)
    if isinstance(result, list):
        return _response(200, {"items": result})
    return _response(200, result)


def _create_tenant(body: dict, actor: dict, data_dir: str | None, now: str | None) -> dict:
    fn = _find_callable(
        ("src.m2.service", "src.m1.service", "src.json.service"),
        ("create_tenant",),
    )
    if fn is None:
        return _error(500, "INTERNAL_ERROR", "create_tenant unavailable")
    values = {
        "name": body.get("name") or body.get("tenant_name") or body.get("id"),
        "tenant_name": body.get("name") or body.get("tenant_name"),
        "tenant_id": body.get("id") or body.get("tenant_id"),
        "work_hours": body.get("work_hours"),
        "holidays": body.get("holidays"),
        "policies": body.get("policies"),
        "actor": actor,
        "data_dir": data_dir,
        "now": now,
        "payload": body,
        "body": body,
    }
    result = _invoke(fn, values)
    if isinstance(result, dict) and isinstance(result.get("tenant"), dict):
        return _response(201, result["tenant"])
    return _response(201, result)


def _ticket_action(action: str, ticket_id: str, body: dict, actor: dict,
                   data_dir: str | None, now: str | None) -> dict:
    fn_names = {
        "assign": ("assign_ticket", "assign"),
        "suspend": ("suspend_ticket", "suspend"),
        "resume": ("resume_ticket", "resume"),
        "resolve": ("resolve_ticket", "resolve"),
    }[action]
    service = _service_module()
    fn = None
    for name in fn_names:
        candidate = getattr(service, name, None)
        if callable(candidate):
            fn = candidate
            break
    if fn is None:
        return _error(500, "INTERNAL_ERROR", f"{fn_names[0]} unavailable")
    assignee = body.get("assignee_id") or body.get("agent_id") or body.get("user_id")
    values = {
        "ticket_id": ticket_id,
        "id": ticket_id,
        "actor": actor,
        "assignee_id": assignee,
        "agent_id": assignee,
        "user_id": assignee,
        "reason": body.get("reason") or body.get("note") or body.get("comment"),
        "note": body.get("note") or body.get("reason") or body.get("comment"),
        "comment": body.get("comment") or body.get("note"),
        "resolution": body.get("resolution"),
        "resolution_note": body.get("resolution_note") or body.get("resolution"),
        "message": body.get("message") or body.get("resolution"),
        "body": body,
        "payload": body,
        "data_dir": data_dir,
        "now": now,
    }
    result = _invoke(fn, values)
    if isinstance(result, dict) and isinstance(result.get("ticket"), dict):
        return _response(200, result["ticket"])
    return _response(200, result)


# --------------------------------------------------------------------------- #
# public entry point
# --------------------------------------------------------------------------- #
def handle_request(method: str, path: str, headers: dict | None = None,
                   body: dict | None = None, actor: dict | None = None,
                   data_dir: str | None = None, now: str | None = None) -> dict:
    """Dispatch an HTTP request for the M2 module and return {status, headers, body}."""
    verb = str(method or "GET").upper()
    segments = _clean_path(path)
    payload = _body_dict(body)
    service_error = _service_error_class()

    try:
        if actor is None:
            actor = _resolve_actor(headers, data_dir, now)
    except _Unauthenticated as exc:
        return _error(401, "UNAUTHENTICATED", str(exc) or "authentication required")
    except _AuthUnavailable as exc:
        _LOGGER.error("session resolver unavailable/failed: %s", exc)
        return _error(500, "INTERNAL_ERROR", "internal server error")
    except Exception as exc:  # ServiceError raised by M1 resolver
        if service_error is not None and isinstance(exc, service_error):
            return _error_from_service_error(exc)
        if _has_error_envelope(exc):
            return _error_from_service_error(exc)
        _LOGGER.exception("unexpected error while resolving the session actor")
        return _error(500, "INTERNAL_ERROR", "internal server error")

    try:
        # POST /api/tenants
        if segments == ["api", "tenants"]:
            if verb == "POST":
                return _create_tenant(payload, actor, data_dir, now)
            return _error(405, "METHOD_NOT_ALLOWED", "method not allowed")

        # POST /api/tickets
        if segments == ["api", "tickets"]:
            if verb == "POST":
                return _create_ticket(payload, actor, data_dir, now)
            return _error(405, "METHOD_NOT_ALLOWED", "method not allowed")

        # GET /api/sla-policies
        if segments == ["api", "sla-policies"]:
            if verb == "GET":
                return _list_sla_policies(actor, data_dir, now)
            return _error(405, "METHOD_NOT_ALLOWED", "method not allowed")

        # POST /api/tickets/{id}/{assign|suspend|resume|resolve}
        if (len(segments) == 4 and segments[0] == "api" and segments[1] == "tickets"
                and segments[3] in ("assign", "suspend", "resume", "resolve")):
            if verb != "POST":
                return _error(405, "METHOD_NOT_ALLOWED", "method not allowed")
            return _ticket_action(segments[3], segments[2], payload, actor, data_dir, now)

        return _error(404, "NOT_FOUND", "resource not found")
    except Exception as exc:  # noqa: BLE001 - uniform JSON error envelope
        if service_error is not None and isinstance(exc, service_error):
            return _error_from_service_error(exc)
        if _has_error_envelope(exc):
            return _error_from_service_error(exc)
        _LOGGER.exception("unhandled error for %s %s", verb, path)
        if _debug_reraise():
            raise
        return _error(500, "INTERNAL_ERROR", "internal server error")
