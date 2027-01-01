"""Independent regression checks for defects found during workflow review."""
import json
from pathlib import Path

import pytest

NOW = "2025-01-06T09:00:00Z"
EMP = {"id": "e1", "user_id": "e1", "tenant_id": "t1", "role": "employee"}
ADMIN = {"id": "a1", "user_id": "a1", "tenant_id": "t1", "role": "tenant_admin"}
PLATFORM = {"id": "p1", "user_id": "p1", "tenant_id": None, "role": "platform_admin"}


def error(call, status, code=None):
    with pytest.raises(Exception) as caught:
        call()
    exc = caught.value
    actual = getattr(exc, "status", getattr(exc, "status_code", getattr(exc, "http_status", None)))
    assert actual == status, repr(exc)
    if code:
        assert getattr(exc, "code", None) == code


def ticket(**extra):
    return {"id": "T1", "tenant_id": "t1", "created_by": "e1", "assignee_id": "agent1",
            "title": "private", "description": "d", "priority": "P1", "status": "open", "version": 1,
            "created_at": NOW, "updated_at": NOW, "first_response_due_at": "2025-01-06T09:30:00Z",
            "resolution_due_at": "2025-01-06T13:00:00Z", **extra}


@pytest.mark.parametrize("module", ["m2", "json"])
def test_corrupt_ticket_file_is_not_overwritten(tmp_path, module):
    import importlib
    service = importlib.import_module(f"src.{module}.service")
    path = tmp_path / "tickets.json"
    path.write_text("{broken", encoding="utf-8")
    if module == "m2":
        call = lambda: service.create_ticket("t", "d", "P1", EMP, data_dir=str(tmp_path), now=NOW)
    else:
        call = lambda: service.create_ticket({"title": "t", "description": "d", "priority": "P1", "tenant_id": "t1", "created_by": "e1"}, data_dir=str(tmp_path), now=NOW)
    error(call, 500)
    assert path.read_text(encoding="utf-8") == "{broken"


def test_m4_invisible_resolve_404_and_own_resolve_403(tmp_path):
    from src.m4 import service
    (tmp_path / "tickets.json").write_text(json.dumps([ticket(), ticket(id="T2", tenant_id="t2")]), encoding="utf-8")
    error(lambda: service.resolve_ticket(actor=EMP, ticket_id="T2", resolution_note="done", data_dir=str(tmp_path), now=NOW), 404, "NOT_FOUND")
    error(lambda: service.resolve_ticket(actor=EMP, ticket_id="T1", resolution_note="done", data_dir=str(tmp_path), now=NOW), 403, "FORBIDDEN")


def test_m7_rejects_missing_tenant_and_filters_unscoped_audit(tmp_path):
    from src.m7 import service
    (tmp_path / "tickets.json").write_text(json.dumps([ticket()]), encoding="utf-8")
    events = [{"action": "ASSIGN", "actor_id": "a1", "ticket_id": "T1", "created_at": NOW}]
    (tmp_path / "audit.json").write_text(json.dumps(events), encoding="utf-8")
    assert service.list_audit_logs(ADMIN, data_dir=str(tmp_path))["entries"] == []
    error(lambda: service.get_stats_overview({**ADMIN, "tenant_id": None}, data_dir=str(tmp_path), now=NOW), 403)


def test_m3_api_privileged_routes_and_uppercase_audit(tmp_path):
    from src.api.m3 import handle_request
    (tmp_path / "tickets.json").write_text(json.dumps([ticket(status="new", assignee_id=None)]), encoding="utf-8")
    for actor, path in [(EMP, "/api/audit-logs"), (PLATFORM, "/api/stats/overview"), (ADMIN, "/api/tenants")]:
        status, payload = handle_request("GET", path, actor, {}, str(tmp_path), NOW)
        assert status == 403, payload
        assert payload["error"]["code"] == "FORBIDDEN"
    status, payload = handle_request("POST", "/api/tickets/T1/assign", ADMIN, {"assignee_id": "agent1"}, str(tmp_path), NOW)
    assert status == 200, payload
    records = json.loads((tmp_path / "audit.json").read_text(encoding="utf-8"))
    assert records[-1]["action"] == "ASSIGN"


def test_sla_corrupt_configuration_preserved(tmp_path):
    from src.sla import service
    path = tmp_path / "sla.json"
    path.write_text("{broken", encoding="utf-8")
    error(lambda: service.update_work_hours(ADMIN, {"weekdays": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00", "timezone": "UTC"}, data_dir=str(tmp_path)), 500)
    assert path.read_text(encoding="utf-8") == "{broken"


def test_json_creation_protects_server_fields_and_app_clock(tmp_path, monkeypatch):
    from src.json import service
    monkeypatch.setenv("APP_NOW", NOW)
    payload = {"title": "t", "description": "d", "priority": "P1", "tenant_id": "t1", "created_by": "e1", "id": "injected", "created_at": "2000-01-01T00:00:00Z", "first_response_due_at": "2100-01-01T00:00:00Z"}
    result = service.create_ticket(payload, data_dir=str(tmp_path))
    assert result["id"] != "injected"
    assert result["created_at"] == NOW
    assert result["first_response_due_at"] == "2025-01-06T09:30:00Z"
    try:
        service.update_ticket(result["id"], {"tenant_id": "t2"}, expected_version=result["version"], data_dir=str(tmp_path), now=NOW)
    except Exception as exc:
        assert getattr(exc, "status", getattr(exc, "status_code", getattr(exc, "http_status", None))) == 400
    stored = service.get_ticket(result["id"], data_dir=str(tmp_path))
    assert stored["tenant_id"] == "t1"


def test_m3_strict_transitions_and_patch_fields(tmp_path):
    from src.m3 import service
    path = tmp_path / "tickets.json"
    path.write_text(json.dumps([ticket(status="new")]), encoding="utf-8")
    for operation in (service.resume_ticket, service.reopen_ticket):
        error(lambda: operation("T1", ADMIN, str(tmp_path), now=NOW), 409, "INVALID_TRANSITION")
    error(lambda: service.update_ticket("T1", {"title": "x"}, ADMIN, str(tmp_path), now=NOW), 400, "VALIDATION_ERROR")
    for patch in ({"status": "resolved"}, {"first_response_due_at": "2100-01-01T00:00:00Z"}, {"tenant_id": "t2"}):
        error(lambda: service.update_ticket("T1", {"version": 1, **patch}, ADMIN, str(tmp_path), now=NOW), 400, "VALIDATION_ERROR")
    assert json.loads(path.read_text(encoding="utf-8"))[0] == ticket(status="new")


def test_m6_corrupt_collection_and_unknown_assignee(tmp_path):
    from src.m6 import service
    path = tmp_path / "tenants.json"
    path.write_text("{broken", encoding="utf-8")
    error(lambda: service.create_tenant(PLATFORM, {"name": "New"}, data_dir=str(tmp_path), now=NOW), 500)
    assert path.read_text(encoding="utf-8") == "{broken"
    error(lambda: service._validate_assignee(str(tmp_path), "t1", "missing"), 400, "VALIDATION_ERROR")


def test_m1_service_accounts_scoped_by_tenant(tmp_path):
    from src.m1 import service
    data = str(tmp_path)
    login = service.login_user(None, "platform_admin", "Passw0rd!", data_dir=data, now=NOW)
    admin = service.resolve_actor(login["session_id"], data_dir=data, now=NOW)
    assert admin["role"] == "platform_admin"
    ids = []
    for tenant in ("tenant-a", "tenant-b"):
        created = service.create_tenant(admin, tenant, tenant_id=tenant, data_dir=data, now=NOW)
        assert created["id"] == tenant
        service.create_tenant_user(admin, tenant, "alice", "Passw0rd!", data_dir=data, now=NOW)
        user = service.login_user(tenant, "alice", "Passw0rd!", data_dir=data, now=NOW)
        actor = service.resolve_actor(user["session_id"], data_dir=data, now=NOW)
        assert actor["tenant_id"] == tenant
        assert actor["id"] == actor["user_id"]
        ids.append(actor["id"])
    assert ids[0] != ids[1]
    assert service.resolve_actor("invalid", data_dir=data, now=NOW) is None


def test_sla_rejects_non_utc_timezone(tmp_path):
    from src.sla import service
    error(lambda: service.update_work_hours(ADMIN, {"weekdays": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00", "timezone": "Asia/Shanghai"}, data_dir=str(tmp_path)), 400, "VALIDATION_ERROR")
