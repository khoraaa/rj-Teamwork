"""Module M7: statistics, audit log and platform tenancy management service."""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Dict, List, Optional

try:  # package import (src.m7.service)
    from .models import (
        ROLE_PLATFORM_ADMIN,
        ROLE_TENANT_ADMIN,
        STATUSES,
        ServiceError,
        actor_role,
        actor_tenant,
        parse_time,
        read_json_list,
        require_actor,
        require_role,
        resolve_data_dir,
        to_utc_iso,
        utc_now,
    )
except ImportError:  # standalone module import (file loaded without package context)
    import importlib.util as _importlib_util
    import sys as _sys
    from pathlib import Path as _Path

    _models_name = "m7_models_standalone"
    if _models_name in _sys.modules:
        _models = _sys.modules[_models_name]
    else:
        _models_spec = _importlib_util.spec_from_file_location(
            _models_name, _Path(__file__).with_name("models.py")
        )
        if _models_spec is None or _models_spec.loader is None:
            raise ImportError("cannot load m7 models module")
        _models = _importlib_util.module_from_spec(_models_spec)
        _sys.modules[_models_name] = _models
        _models_spec.loader.exec_module(_models)

    ROLE_PLATFORM_ADMIN = _models.ROLE_PLATFORM_ADMIN
    ROLE_TENANT_ADMIN = _models.ROLE_TENANT_ADMIN
    STATUSES = _models.STATUSES
    ServiceError = _models.ServiceError
    actor_role = _models.actor_role
    actor_tenant = _models.actor_tenant
    parse_time = _models.parse_time
    read_json_list = _models.read_json_list
    require_actor = _models.require_actor
    require_role = _models.require_role
    resolve_data_dir = _models.resolve_data_dir
    to_utc_iso = _models.to_utc_iso
    utc_now = _models.utc_now

TICKETS_FILE = "tickets.json"
TENANTS_FILE = "tenants.json"
AUDIT_FILE = "audit.json"
USERS_FILE = "users.json"

RESOLVED_STATUSES = ("resolved", "closed")
AUDIT_REQUIRED_FIELDS = ("action", "actor_id", "ticket_id", "created_at")

audit_logger = logging.getLogger("src.m7.service")


def _as_text(value: Any) -> str:
    return "" if value is None else str(value)


def _ticket_tenant(ticket: Dict[str, Any]) -> str:
    return _as_text(ticket.get("tenant_id"))


def _ticket_overdue(ticket: Dict[str, Any], now: datetime) -> bool:
    """A ticket is SLA-overdue when its first response or resolution deadline passed."""
    status = _as_text(ticket.get("status"))
    responded = ticket.get("first_responded_at") or ticket.get("first_response_at")
    if not responded:
        fr_due = parse_time(ticket.get("first_response_due_at"))
        if fr_due is not None and fr_due < now:
            return True
    if status not in RESOLVED_STATUSES:
        res_due = parse_time(ticket.get("resolution_due_at"))
        if res_due is not None and res_due < now:
            return True
    return False


def _tenant_tickets(tickets: List[Dict[str, Any]], tenant_id: str) -> List[Dict[str, Any]]:
    """Fail-closed tenant scoping: an empty tenant id never matches any ticket."""
    if not tenant_id:
        return []
    return [
        t
        for t in tickets
        if isinstance(t, dict) and _ticket_tenant(t) == tenant_id
    ]


def _require_tenant(actor: Dict[str, Any]) -> str:
    """Resolve the caller tenant id, refusing tenant-less tenant admins (fail-closed)."""
    tenant_id = actor_tenant(actor)
    if not tenant_id:
        raise ServiceError(403, "FORBIDDEN", "tenant context required")
    return tenant_id


def _normalize_audit_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    normalized = dict(entry)
    for field in AUDIT_REQUIRED_FIELDS:
        if field not in normalized or normalized[field] is None:
            normalized[field] = "" if field != "created_at" else ""
    created = normalized.get("created_at")
    parsed = parse_time(created)
    if parsed is not None:
        normalized["created_at"] = to_utc_iso(parsed)
    return normalized


def get_stats_overview(
    actor: Optional[Dict[str, Any]],
    data_dir: Optional[Any] = None,
    now: Optional[Any] = None,
) -> Dict[str, Any]:
    """Tenant-scoped ticket statistics: totals, per-status counts and SLA overdue count."""
    resolved_actor = require_role(actor, ROLE_TENANT_ADMIN)
    tenant_id = _require_tenant(resolved_actor)
    base = resolve_data_dir(data_dir)

    reference = parse_time(now) if now is not None else None
    if reference is None:
        reference = utc_now()

    tickets = read_json_list(base, TICKETS_FILE)
    scoped = _tenant_tickets(tickets, tenant_id)

    by_status: Dict[str, int] = {status: 0 for status in STATUSES}
    overdue_ids = set()
    for ticket in scoped:
        status = _as_text(ticket.get("status"))
        if status in by_status:
            by_status[status] += 1
        if _ticket_overdue(ticket, reference):
            identifier = ticket.get("id")
            overdue_ids.add(identifier if identifier is not None else id(ticket))

    return {
        "total": len(scoped),
        "by_status": by_status,
        "sla_overdue": max(0, len(overdue_ids)),
        "generated_at": to_utc_iso(reference),
    }


def list_audit_logs(
    actor: Optional[Dict[str, Any]],
    data_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """List audit entries of the caller tenant only."""
    resolved_actor = require_role(actor, ROLE_TENANT_ADMIN)
    tenant_id = _require_tenant(resolved_actor)
    base = resolve_data_dir(data_dir)

    raw_entries = read_json_list(base, AUDIT_FILE)
    entries: List[Dict[str, Any]] = []
    skipped = 0
    for entry in raw_entries:
        if not isinstance(entry, dict):
            skipped += 1
            continue
        # Fail-closed: entries without a matching tenant_id are dropped, never shown.
        if _as_text(entry.get("tenant_id")) != tenant_id:
            skipped += 1
            continue
        entries.append(_normalize_audit_entry(entry))

    if skipped:
        audit_logger.warning(
            "audit log tenant filter dropped %d entry(ies) for tenant %s", skipped, tenant_id
        )

    entries.sort(key=lambda item: _as_text(item.get("created_at")), reverse=True)
    return {"entries": entries}


def list_tenants(
    actor: Optional[Dict[str, Any]],
    data_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Platform-admin tenant list with aggregate ticket counts (no ticket bodies)."""
    require_role(actor, ROLE_PLATFORM_ADMIN)
    base = resolve_data_dir(data_dir)

    tenants = read_json_list(base, TENANTS_FILE)
    tickets = read_json_list(base, TICKETS_FILE)

    counts: Dict[str, int] = {}
    for ticket in tickets:
        if not isinstance(ticket, dict):
            continue
        key = _ticket_tenant(ticket)
        counts[key] = counts.get(key, 0) + 1

    items: List[Dict[str, Any]] = []
    for tenant in tenants:
        if not isinstance(tenant, dict):
            continue
        tenant_key = _as_text(tenant.get("id"))
        items.append(
            {
                "id": tenant_key,
                "name": _as_text(tenant.get("name")) or tenant_key,
                "ticket_count": counts.get(tenant_key, 0),
            }
        )

    return {"items": items, "total": len(items)}


def platform_summary(
    actor: Optional[Dict[str, Any]],
    data_dir: Optional[Any] = None,
) -> Dict[str, Any]:
    """Aggregate platform metrics without exposing any ticket content."""
    require_role(actor, ROLE_PLATFORM_ADMIN)
    base = resolve_data_dir(data_dir)
    tenants = list_tenants(actor, data_dir=base)["items"]
    tickets = read_json_list(base, TICKETS_FILE)
    by_status: Dict[str, int] = {status: 0 for status in STATUSES}
    for ticket in tickets:
        if isinstance(ticket, dict):
            status = _as_text(ticket.get("status"))
            if status in by_status:
                by_status[status] += 1
    return {
        "tenant_count": len(tenants),
        "ticket_count": sum(item["ticket_count"] for item in tenants),
        "by_status": by_status,
    }
