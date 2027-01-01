"""Data models, validation helpers and error types for M1 (tenants, accounts, auth).

Only the Python standard library is used. Storage is plain JSON under ``data/``.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from typing import Any

# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

ROLE_PLATFORM_ADMIN = "platform_admin"
ROLE_PLATFORM_OPERATOR = "platform_operator"
ROLE_TENANT_ADMIN = "tenant_admin"
ROLE_AGENT = "agent"
ROLE_EMPLOYEE = "employee"

TENANT_ROLES = (ROLE_TENANT_ADMIN, ROLE_AGENT, ROLE_EMPLOYEE)
PLATFORM_ROLES = (ROLE_PLATFORM_ADMIN, ROLE_PLATFORM_OPERATOR)
ALL_ROLES = (
    ROLE_PLATFORM_ADMIN,
    ROLE_PLATFORM_OPERATOR,
    ROLE_TENANT_ADMIN,
    ROLE_AGENT,
    ROLE_EMPLOYEE,
)

#: Roles that may log into a tenant workspace.
PLATFORM_ADMIN_ROLES = (ROLE_PLATFORM_ADMIN,)

# ---------------------------------------------------------------------------
# Bootstrap defaults
# ---------------------------------------------------------------------------

DEFAULT_PLATFORM_USERNAME = "platform_admin"
DEFAULT_PLATFORM_PASSWORD = "Passw0rd!"

# ---------------------------------------------------------------------------
# Password hashing parameters
# ---------------------------------------------------------------------------

PBKDF2_ITERATIONS = 120_000
PBKDF2_ALGORITHM = "sha256"
SALT_BYTES = 16
PASSWORD_MIN_LENGTH = 6
PASSWORD_MAX_LENGTH = 256

DEFAULT_SESSION_TTL_MINUTES = 720

# ---------------------------------------------------------------------------
# Validation patterns
# ---------------------------------------------------------------------------

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{1,63}$")
TENANT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SLUG_PATTERN = re.compile(r"[^a-z0-9]+")

TENANT_NAME_MAX_LENGTH = 128

#: Default error codes per HTTP status, kept in sync with the frozen contract.
STATUS_ERROR_CODES = {
    400: "VALIDATION_ERROR",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "VERSION_CONFLICT",
}


class ApiError(Exception):
    """Error carrying the frozen ``error.code`` protocol.

    ``to_dict()`` renders the exact JSON body expected by all ``/api/*`` routes:
    ``{"error": {"code": "...", "message": "..."}}``.
    """

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.status = int(status)
        self.code = str(code)
        self.message = str(message or "")

    # Convenience aliases used by different call sites.
    @property
    def status_code(self) -> int:
        return self.status

    @property
    def error_code(self) -> str:
        return self.code

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}

    # Alias kept so callers can use either name.
    def payload(self) -> dict[str, Any]:
        return self.to_dict()

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return f"ApiError(status={self.status!r}, code={self.code!r}, message={self.message!r})"


# ---------------------------------------------------------------------------
# Normalisation helpers
# ---------------------------------------------------------------------------

def normalize_tenant_id(tenant_id: Any) -> str | None:
    """Empty / ``None`` / ``platform`` mean "the platform scope" -> ``None``."""
    if tenant_id is None:
        return None
    text = str(tenant_id).strip()
    if not text:
        return None
    if text.lower() in ("platform", "null", "none"):
        return None
    return text


def normalize_username(username: Any) -> str:
    if username is None:
        return ""
    return str(username).strip()


def normalize_role(role: Any) -> str:
    if role is None:
        return ""
    return str(role).strip()


def slugify_tenant_name(name: str) -> str:
    slug = SLUG_PATTERN.sub("-", (name or "").strip().lower()).strip("-")
    return slug[:56]


# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------

def validate_username(username: Any) -> str:
    uname = normalize_username(username)
    if not uname:
        raise ApiError(400, "VALIDATION_ERROR", "username is required")
    if not USERNAME_PATTERN.match(uname):
        raise ApiError(
            400,
            "VALIDATION_ERROR",
            "username must be 2-64 characters of letters, digits, '.', '_', '@' or '-'",
        )
    return uname


def validate_password(password: Any) -> str:
    if password is None or not isinstance(password, str) or not password:
        raise ApiError(400, "VALIDATION_ERROR", "password is required")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ApiError(
            400,
            "VALIDATION_ERROR",
            f"password must be at least {PASSWORD_MIN_LENGTH} characters",
        )
    if len(password) > PASSWORD_MAX_LENGTH:
        raise ApiError(400, "VALIDATION_ERROR", "password is too long")
    return password


def validate_tenant_name(name: Any) -> str:
    text = "" if name is None else str(name).strip()
    if not text:
        raise ApiError(400, "VALIDATION_ERROR", "name is required")
    if len(text) > TENANT_NAME_MAX_LENGTH:
        raise ApiError(400, "VALIDATION_ERROR", "name is too long")
    return text


def validate_tenant_id(tenant_id: Any) -> str:
    text = "" if tenant_id is None else str(tenant_id).strip()
    if not text:
        raise ApiError(400, "VALIDATION_ERROR", "tenant id is required")
    if not TENANT_ID_PATTERN.match(text):
        raise ApiError(
            400,
            "VALIDATION_ERROR",
            "tenant id must be 1-64 characters of letters, digits, '_' or '-'",
        )
    return text


def validate_role(role: Any, allowed: tuple[str, ...] = TENANT_ROLES) -> str:
    value = normalize_role(role) or ROLE_EMPLOYEE
    if value not in allowed:
        raise ApiError(
            400,
            "VALIDATION_ERROR",
            "role must be one of: " + ", ".join(allowed),
        )
    return value


# ---------------------------------------------------------------------------
# Password hashing (PBKDF2-HMAC-SHA256 with a random salt)
# ---------------------------------------------------------------------------

def generate_salt() -> str:
    return secrets.token_hex(SALT_BYTES)


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    """Return ``(salt, password_hash)`` for the given plain text password."""
    if salt is None:
        salt = generate_salt()
    digest = hashlib.pbkdf2_hmac(
        PBKDF2_ALGORITHM,
        str(password).encode("utf-8"),
        str(salt).encode("utf-8"),
        PBKDF2_ITERATIONS,
    )
    return salt, digest.hex()


def verify_password(password: Any, salt: str | None, password_hash: str | None) -> bool:
    if not isinstance(password, str) or not password:
        return False
    if not salt or not password_hash:
        return False
    try:
        _salt, candidate = hash_password(password, str(salt))
    except Exception:  # pragma: no cover - defensive
        return False
    return hmac.compare_digest(candidate, str(password_hash))


# ---------------------------------------------------------------------------
# Model constructors (plain dicts, JSON serialisable)
# ---------------------------------------------------------------------------

def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def new_tenant(tenant_id: str, name: str, created_by: str, now: str) -> dict[str, Any]:
    return {
        "id": tenant_id,
        "tenant_id": tenant_id,
        "name": name,
        "created_by": created_by,
        "created_at": now,
        "updated_at": now,
        "version": 1,
    }


def new_user(
    *,
    tenant_id: str | None,
    username: str,
    password: str,
    role: str,
    now: str,
    created_by: str | None = None,
) -> dict[str, Any]:
    user_id = new_id("usr")
    salt, password_hash = hash_password(password)
    return {
        "id": user_id,
        "user_id": user_id,
        "tenant_id": tenant_id,
        "username": username,
        "role": role,
        "salt": salt,
        "password_hash": password_hash,
        "hash_algorithm": f"pbkdf2_{PBKDF2_ALGORITHM}",
        "iterations": PBKDF2_ITERATIONS,
        "created_by": created_by,
        "created_at": now,
        "updated_at": now,
        "version": 1,
    }


def new_session(*, user: dict[str, Any], now: str, expires_at: str) -> dict[str, Any]:
    return {
        "session_id": new_id("ses"),
        "user_id": user.get("id"),
        "tenant_id": user.get("tenant_id"),
        "role": user.get("role"),
        "created_at": now,
        "updated_at": now,
        "expires_at": expires_at,
    }


# ---------------------------------------------------------------------------
# Public projections
# ---------------------------------------------------------------------------

def public_user(user: dict[str, Any]) -> dict[str, Any]:
    """Strip credential material before returning a user to callers."""
    return {
        "id": user.get("id"),
        "user_id": user.get("user_id") or user.get("id"),
        "tenant_id": user.get("tenant_id"),
        "username": user.get("username"),
        "role": user.get("role"),
        "created_at": user.get("created_at"),
        "updated_at": user.get("updated_at"),
    }


def actor_from_user(user: dict[str, Any]) -> dict[str, Any]:
    """Frozen shared actor shape: ``{id, user_id, tenant_id, role}`` (+username)."""
    user_id = user.get("id")
    return {
        "id": user_id,
        "user_id": user_id,
        "tenant_id": user.get("tenant_id"),
        "role": user.get("role"),
        "username": user.get("username"),
    }


def public_tenant(tenant: dict[str, Any], ticket_count: int = 0, user_count: int = 0) -> dict[str, Any]:
    return {
        "id": tenant.get("id") or tenant.get("tenant_id"),
        "name": tenant.get("name"),
        "ticket_count": int(ticket_count),
        "user_count": int(user_count),
        "created_at": tenant.get("created_at"),
        "updated_at": tenant.get("updated_at"),
    }
