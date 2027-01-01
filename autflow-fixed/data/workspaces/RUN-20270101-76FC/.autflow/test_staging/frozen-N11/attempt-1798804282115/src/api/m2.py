"""M2 JSON transport: ticket creation and SLA policy listing only."""
from http.cookies import SimpleCookie
import json
from src.m2.service import create_ticket, list_sla_policies

HEADERS = {"Content-Type": "application/json; charset=utf-8"}

def handle_request(method, path, headers=None, body=None, actor=None, data_dir=None, now=None):
    def response(status, payload):
        return {"status": status, "headers": dict(HEADERS), "body": payload}
    def error(status, code, message):
        return response(status, {"error": {"code": code, "message": message}})
    try:
        if actor is None:
            cookie = SimpleCookie()
            for key, value in (headers or {}).items():
                if key.lower() == "cookie":
                    cookie.load(str(value))
            sid = cookie["session_id"].value if "session_id" in cookie else None
            if not sid:
                return error(401, "UNAUTHENTICATED", "authentication required")
            from src.m1.service import resolve_actor
            actor = resolve_actor(sid, data_dir=data_dir, now=now)
            if not actor:
                return error(401, "UNAUTHENTICATED", "invalid session")
        if isinstance(body, (str, bytes, bytearray)):
            try:
                body = json.loads(body)
            except (ValueError, UnicodeError):
                return error(400, "VALIDATION_ERROR", "invalid JSON")
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return error(400, "VALIDATION_ERROR", "JSON body must be an object")
        route = path.split("?", 1)[0].rstrip("/")
        method = method.upper()
        if route == "/api/tickets" and method == "POST":
            return response(201, create_ticket(body.get("title"), body.get("description"), body.get("priority"), actor, data_dir=data_dir, now=now))
        if route == "/api/sla-policies" and method == "GET":
            return response(200, list_sla_policies(actor, data_dir=data_dir))
        return error(404, "NOT_FOUND", "route not found")
    except Exception as exc:
        status = getattr(exc, "status", getattr(exc, "status_code", 500))
        code = getattr(exc, "code", "INTERNAL_ERROR")
        message = getattr(exc, "message", "internal server error")
        return error(int(status), str(code), str(message))
