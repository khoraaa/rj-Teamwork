"""Data models, shared error type and storage helpers for module M7."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

STATUSES = ("new", "open", "pending", "resolved", "closed")

ROLE_TENANT_ADMIN = "tenant_admin"
ROLE_PLATFORM_ADMIN = "platform_admin"

DATA_DIR_ENV = "APP_DATA_DIR"


class ServiceError(Exception):
    """Uniform service error carrying HTTP status, frozen error code and message."""

    def __init__(self, status: int, code: str, message: str = ""):
        super().__init__(message or code)
        self.status = int(status)
        self.code = code
        self.message = message or code

    def to_payload(self) -> Dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return "ServiceError(status=%r, code=%r, message=%r)" % (
            self.status,
            self.code,
            self.message,
        )


def resolve_data_dir(data_dir: Optional[Any] = None) -> Path:
    """Resolve the local data/ directory used for JSON persistence."""
    if data_dir is not None:
        return Path(str(data_dir))
    env_dir = os.environ.get(DATA_DIR_ENV)
    if env_dir:
        return Path(env_dir)
    project_root = Path(__file__).resolve().parents[2]
    return project_root / "data"


def read_json_list(base: Path, filename: str) -> List[Any]:
    """Read a JSON array file; missing/empty/invalid files yield an empty list."""
    path = Path(base) / filename
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return []
    except OSError:
        return []
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("items"), list):
            return data["items"]
        return []
    return []


def read_json_object(base: Path, filename: str) -> Dict[str, Any]:
    path = Path(base) / filename
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def write_json_atomic(base: Path, filename: str, payload: Any) -> Path:
    """Atomically persist payload as JSON inside the data directory."""
    directory = Path(base)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / filename
    fd, tmp_name = tempfile.mkstemp(prefix=".%s." % filename, suffix=".tmp", dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def parse_time(value: Any) -> Optional[datetime]:
    """Parse an ISO8601 timestamp (with Z or offset) into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def utc_now() -> datetime:
    """Current business time: APP_NOW when present, otherwise UTC wall clock."""
    env_now = parse_time(os.environ.get("APP_NOW"))
    if env_now is not None:
        return env_now
    return datetime.now(timezone.utc)


def to_utc_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def actor_id(actor: Optional[Dict[str, Any]]) -> str:
    if not isinstance(actor, dict):
        return ""
    for key in ("id", "user_id"):
        value = actor.get(key)
        if value is not None and str(value) != "":
            return str(value)
    return ""


def actor_tenant(actor: Optional[Dict[str, Any]]) -> str:
    if not isinstance(actor, dict):
        return ""
    value = actor.get("tenant_id")
    return "" if value is None else str(value)


def actor_role(actor: Optional[Dict[str, Any]]) -> str:
    if not isinstance(actor, dict):
        return ""
    value = actor.get("role")
    return "" if value is None else str(value)


def require_actor(actor: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(actor, dict) or not actor_id(actor):
        raise ServiceError(401, "UNAUTHENTICATED", "authentication required")
    return actor


def require_role(actor: Optional[Dict[str, Any]], *roles: str) -> Dict[str, Any]:
    resolved = require_actor(actor)
    if actor_role(resolved) not in roles:
        raise ServiceError(403, "FORBIDDEN", "role not permitted for this operation")
    return resolved
