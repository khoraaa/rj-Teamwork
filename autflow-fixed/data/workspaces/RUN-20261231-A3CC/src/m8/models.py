from __future__ import annotations




from dataclasses import dataclass, field
from typing import Any, Optional


ERROR_CODE_VALIDATION = "VALIDATION_ERROR"
ERROR_CODE_UNAUTHORIZED = "UNAUTHORIZED"
ERROR_CODE_FORBIDDEN = "FORBIDDEN"
ERROR_CODE_NOT_FOUND = "NOT_FOUND"
ERROR_CODE_INVALID_STATE = "INVALID_STATE"
ERROR_CODE_OVER_RECEIVE = "OVER_RECEIVE"
ERROR_CODE_CANNOT_CANCEL = "CANNOT_CANCEL"
ERROR_CODE_BATCH_LOCKED = "BATCH_LOCKED"
ERROR_CODE_CONFLICT = "CONFLICT"
ERROR_CODE_INTERNAL = "INTERNAL_ERROR"

ROLE_ADMIN = "admin"
ROLE_SUPERVISOR = "supervisor"
ROLE_CLERK = "clerk"
ROLE_OWNER = "owner"

AUDIT_ACTION_RECEIVE = "RECEIVE"
AUDIT_ACTION_CANCEL_INBOUND = "CANCEL_INBOUND"
AUDIT_ACTION_ALLOCATE = "ALLOCATE"
AUDIT_ACTION_CANCEL_OUTBOUND = "CANCEL_OUTBOUND"
AUDIT_ACTION_PICK = "PICK"
AUDIT_ACTION_PACK = "PACK"
AUDIT_ACTION_SHIP = "SHIP"
AUDIT_ACTION_COUNT_CREATE = "COUNT_CREATE"
AUDIT_ACTION_COUNT_SUBMIT = "COUNT_SUBMIT"
AUDIT_ACTION_COUNT_APPROVE = "COUNT_APPROVE"
AUDIT_ACTION_COUNT_REJECT = "COUNT_REJECT"
AUDIT_ACTION_EXPIRE_MARK = "EXPIRE_MARK"

OBJECT_TYPE_BATCH = "BATCH"
OBJECT_TYPE_INBOUND_ORDER = "INBOUND_ORDER"
OBJECT_TYPE_OUTBOUND_ORDER = "OUTBOUND_ORDER"
OBJECT_TYPE_COUNT_TASK = "COUNT_TASK"
OBJECT_TYPE_WAREHOUSE = "WAREHOUSE"


@dataclass
class ErrorResponse:
    code: str
    message: str
    status: int = 400
    detail: Optional[dict] = None

    def to_dict(self) -> dict:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
        }
        if self.detail:
            payload["detail"] = self.detail
        return payload

    @classmethod
    def from_dict(cls, data: dict) -> "ErrorResponse":
        data = data or {}
        return cls(
            code=str(data.get("code") or ERROR_CODE_INTERNAL),
            message=str(data.get("message") or "未知错误"),
            status=int(data.get("status") or 400),
            detail=data.get("detail"),
        )


class ServiceError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status: int = 400,
        detail: Optional[dict] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.detail = detail

    def to_dict(self) -> dict:
        return ErrorResponse(
            code=self.code,
            message=self.message,
            status=self.status,
            detail=self.detail,
        ).to_dict()

    def to_response(self) -> dict:
        return {
            "status": self.status,
            "body": self.to_dict(),
        }


def validation_error(message: str = "参数非法") -> ServiceError:
    return ServiceError(ERROR_CODE_VALIDATION, message, 400)


def unauthorized_error(message: str = "未授权") -> ServiceError:
    return ServiceError(ERROR_CODE_UNAUTHORIZED, message, 401)


def forbidden_error(message: str = "无权限执行该操作") -> ServiceError:
    return ServiceError(ERROR_CODE_FORBIDDEN, message, 403)


def not_found_error(message: str = "资源不存在") -> ServiceError:
    return ServiceError(ERROR_CODE_NOT_FOUND, message, 404)


def invalid_state_error(message: str = "当前状态不允许该操作") -> ServiceError:
    return ServiceError(ERROR_CODE_INVALID_STATE, message, 409)


def over_receive_error(message: str = "累计实收超过计划数量") -> ServiceError:
    return ServiceError(ERROR_CODE_OVER_RECEIVE, message, 409)


def cannot_cancel_error(message: str = "当前状态不允许取消") -> ServiceError:
    return ServiceError(ERROR_CODE_CANNOT_CANCEL, message, 409)


def batch_locked_error(message: str = "批次已被锁定，无法执行该操作") -> ServiceError:
    return ServiceError(ERROR_CODE_BATCH_LOCKED, message, 409)


def conflict_error(message: str = "操作冲突") -> ServiceError:
    return ServiceError(ERROR_CODE_CONFLICT, message, 409)


@dataclass
class AuditLogEntry:
    audit_id: str
    action: str
    object_type: str
    object_id: Optional[str]
    operator_id: Optional[str]
    operator_role: Optional[str]
    detail: dict = field(default_factory=dict)
    occurred_at: str = ""

    def to_dict(self) -> dict:
        return {
            "auditId": self.audit_id,
            "action": self.action,
            "objectType": self.object_type,
            "objectId": self.object_id,
            "operatorId": self.operator_id,
            "operatorRole": self.operator_role,
            "detail": self.detail,
            "occurredAt": self.occurred_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AuditLogEntry":
        data = data or {}
        return cls(
            audit_id=str(data.get("auditId") or data.get("audit_id") or ""),
            action=str(data.get("action") or ""),
            object_type=str(data.get("objectType") or data.get("object_type") or ""),
            object_id=data.get("objectId") or data.get("object_id"),
            operator_id=data.get("operatorId") or data.get("operator_id") or data.get("actor_id"),
            operator_role=data.get("operatorRole") or data.get("operator_role") or data.get("actor_role"),
            detail=data.get("detail") if isinstance(data.get("detail"), dict) else {},
            occurred_at=str(data.get("occurredAt") or data.get("occurred_at") or data.get("created_at") or ""),
        )


@dataclass
class DashboardSummary:
    warehouse_count: int = 0
    on_hand_quantity: int = 0
    reserved_quantity: int = 0
    available_quantity: int = 0
    expired_batch_count: int = 0
    pending_outbound_order_count: int = 0
    pending_count_task_count: int = 0

    def to_dict(self) -> dict:
        return {
            "warehouseCount": int(self.warehouse_count),
            "onHandQuantity": int(self.on_hand_quantity),
            "reservedQuantity": int(self.reserved_quantity),
            "availableQuantity": int(self.available_quantity),
            "expiredBatchCount": int(self.expired_batch_count),
            "pendingOutboundOrderCount": int(self.pending_outbound_order_count),
            "pendingCountTaskCount": int(self.pending_count_task_count),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DashboardSummary":
        data = data or {}
        return cls(
            warehouse_count=int(data.get("warehouseCount") or 0),
            on_hand_quantity=int(data.get("onHandQuantity") or 0),
            reserved_quantity=int(data.get("reservedQuantity") or 0),
            available_quantity=int(data.get("availableQuantity") or 0),
            expired_batch_count=int(data.get("expiredBatchCount") or 0),
            pending_outbound_order_count=int(data.get("pendingOutboundOrderCount") or 0),
            pending_count_task_count=int(data.get("pendingCountTaskCount") or 0),
        )


@dataclass
class PageResult:
    items: list = field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20

    def to_dict(self) -> dict:
        return {
            "items": list(self.items),
            "total": int(self.total),
            "page": int(self.page),
            "pageSize": int(self.page_size),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "PageResult":
        data = data or {}
        return cls(
            items=list(data.get("items") or []),
            total=int(data.get("total") or 0),
            page=int(data.get("page") or 1),
            page_size=int(data.get("pageSize") or data.get("page_size") or 20),
        )


@dataclass
class ApiResponse:
    status: int = 200
    body: Any = None

    def to_dict(self) -> dict:
        return {
            "status": int(self.status),
            "body": self.body,
        }


def error_response(error: Exception) -> dict:
    if isinstance(error, ServiceError):
        return error.to_response()
    if hasattr(error, "to_response"):
        try:
            return error.to_response()
        except Exception:
            pass
    return {
        "status": 500,
        "body": {
            "code": ERROR_CODE_INTERNAL,
            "message": str(error) or "内部错误",
        },
    }