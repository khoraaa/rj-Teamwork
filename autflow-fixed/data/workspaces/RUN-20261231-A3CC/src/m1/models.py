"""平台基础数据、账号与对象级隔离的领域模型。

本模块定义 M1 的常量、错误类型与数据模型（仓库、货主、SKU、账号、会话、
分页与统一响应模型）。所有模型均为纯数据载体，不直接访问存储。
"""
from __future__ import annotations



from dataclasses import dataclass, field
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 角色常量
# ---------------------------------------------------------------------------

ROLE_ADMIN = "admin"
ROLE_SUPERVISOR = "supervisor"
ROLE_KEEPER = "keeper"
ROLE_OWNER = "owner"

ROLES = (ROLE_ADMIN, ROLE_SUPERVISOR, ROLE_KEEPER, ROLE_OWNER)

# ---------------------------------------------------------------------------
# 预置管理员种子账号
# ---------------------------------------------------------------------------

DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "admin123"

# ---------------------------------------------------------------------------
# 错误码
# ---------------------------------------------------------------------------

ERROR_CODE_VALIDATION = "VALIDATION_ERROR"
ERROR_CODE_UNAUTHORIZED = "UNAUTHORIZED"
ERROR_CODE_FORBIDDEN = "FORBIDDEN"
ERROR_CODE_NOT_FOUND = "NOT_FOUND"
ERROR_CODE_INVALID_STATE = "INVALID_STATE"

# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------


class M1Error(Exception):
    """M1 领域错误，携带 HTTP 状态码与统一错误码。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}

    def to_response(self) -> dict[str, Any]:
        return self.to_dict()


def validation_error(message: str) -> M1Error:
    return M1Error(ERROR_CODE_VALIDATION, message, 400)


def unauthorized_error(message: str = "未授权") -> M1Error:
    return M1Error(ERROR_CODE_UNAUTHORIZED, message, 401)


def forbidden_error(message: str = "无权限执行该操作") -> M1Error:
    return M1Error(ERROR_CODE_FORBIDDEN, message, 403)


def not_found_error(message: str = "资源不存在") -> M1Error:
    return M1Error(ERROR_CODE_NOT_FOUND, message, 404)


def invalid_state_error(message: str = "当前状态不允许该操作") -> M1Error:
    return M1Error(ERROR_CODE_INVALID_STATE, message, 409)


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class Warehouse:
    id: str
    code: str
    name: str
    address: Optional[str] = None
    createdAt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "address": self.address,
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Warehouse":
        return cls(
            id=str(data.get("id", "")),
            code=str(data.get("code", "")),
            name=str(data.get("name", "")),
            address=data.get("address"),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class Owner:
    id: str
    name: str
    contact: Optional[str] = None
    createdAt: str = ""
    code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "contact": self.contact,
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Owner":
        return cls(
            id=str(data.get("id", "")),
            name=str(data.get("name", "")),
            contact=data.get("contact"),
            createdAt=str(data.get("createdAt", "")),
            code=str(data.get("code") or ""),
        )


@dataclass
class Sku:
    id: str
    skuCode: str
    name: str
    unit: Optional[str] = None
    createdAt: str = ""
    expiryDate: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "skuCode": self.skuCode,
            "name": self.name,
            "unit": self.unit,
            "createdAt": self.createdAt,
            "expiryDate": self.expiryDate,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Sku":
        return cls(
            id=str(data.get("id", "")),
            skuCode=str(data.get("skuCode", "")),
            name=str(data.get("name", "")),
            unit=data.get("unit"),
            createdAt=str(data.get("createdAt", "")),
            expiryDate=data.get("expiryDate"),
        )


@dataclass
class Account:
    id: str
    username: str
    passwordHash: str
    role: str
    warehouseId: Optional[str] = None
    ownerId: Optional[str] = None
    createdAt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "passwordHash": self.passwordHash,
            "role": self.role,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "createdAt": self.createdAt,
        }

    def to_public(self) -> "AccountPublic":
        return AccountPublic(
            id=self.id,
            username=self.username,
            role=self.role,
            warehouseId=self.warehouseId,
            ownerId=self.ownerId,
            createdAt=self.createdAt,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Account":
        return cls(
            id=str(data.get("id", "")),
            username=str(data.get("username", "")),
            passwordHash=str(data.get("passwordHash", "")),
            role=str(data.get("role", "")),
            warehouseId=data.get("warehouseId"),
            ownerId=data.get("ownerId"),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class AccountPublic:
    id: str
    username: str
    role: str
    warehouseId: Optional[str] = None
    ownerId: Optional[str] = None
    createdAt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "role": self.role,
            "warehouseId": self.warehouseId,
            "ownerId": self.ownerId,
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AccountPublic":
        return cls(
            id=str(data.get("id", "")),
            username=str(data.get("username", "")),
            role=str(data.get("role", "")),
            warehouseId=data.get("warehouseId"),
            ownerId=data.get("ownerId"),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class Session:
    token: str
    userId: str
    createdAt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "userId": self.userId,
            "createdAt": self.createdAt,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Session":
        return cls(
            token=str(data.get("token", "")),
            userId=str(data.get("userId", "")),
            createdAt=str(data.get("createdAt", "")),
        )


@dataclass
class SessionResponse:
    token: str
    user: AccountPublic

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "user": self.user.to_dict(),
        }


@dataclass
class PageResult:
    items: list[Any] = field(default_factory=list)
    total: int = 0
    page: int = 1
    pageSize: int = 20

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": list(self.items),
            "total": self.total,
            "page": self.page,
            "pageSize": self.pageSize,
        }


@dataclass
class ErrorResponse:
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


@dataclass
class ShipResult:
    batchId: str
    quantity: int
    released: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "batchId": self.batchId,
            "quantity": self.quantity,
            "released": self.released,
        }


@dataclass
class HealthResponse:
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status}
