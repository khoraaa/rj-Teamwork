"""M5 统一业务时间与过期检查数据模型。

本模块定义 M5 服务层使用的错误类型与数据结构，供 src.m5.service 与接口层共享。
"""
from __future__ import annotations




from dataclasses import dataclass, field
from typing import Any, Optional


class ServiceError(Exception):
    """服务层统一错误。

    属性：
    - status_code: HTTP 状态码
    - code: 业务错误码
    - message: 错误描述
    """

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}

    def to_response(self) -> dict[str, Any]:
        return self.to_dict()


@dataclass
class ErrorResponse:
    """统一错误响应结构。"""

    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


@dataclass
class ExpireCheckRequest:
    """过期检查请求。"""

    warehouseId: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {"warehouseId": self.warehouseId}


@dataclass
class ExpireCheckResponse:
    """过期检查响应。"""

    expired: int
    scanned: int
    warehouseId: Optional[str]
    businessDate: str
    markedBatchIds: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "expired": self.expired,
            "scanned": self.scanned,
            "warehouseId": self.warehouseId,
            "businessDate": self.businessDate,
            "markedBatchIds": list(self.markedBatchIds),
        }


@dataclass
class LazyExpireResult:
    """查询时惰性过期检查结果。"""

    expired: int
    scanned: int
    businessDate: str
    markedBatchIds: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "expired": self.expired,
            "scanned": self.scanned,
            "businessDate": self.businessDate,
            "markedBatchIds": list(self.markedBatchIds),
        }


@dataclass
class PreShipExpireResult:
    """发货前惰性过期检查结果。"""

    expired: int
    businessDate: str
    batchIds: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "expired": self.expired,
            "businessDate": self.businessDate,
            "batchIds": list(self.batchIds),
        }


@dataclass
class M5Store:
    """M5 存储结构。"""

    batches: list[dict[str, Any]] = field(default_factory=list)
    warehouses: list[dict[str, Any]] = field(default_factory=list)
    auditLogs: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batches": list(self.batches),
            "warehouses": list(self.warehouses),
            "auditLogs": list(self.auditLogs),
        }