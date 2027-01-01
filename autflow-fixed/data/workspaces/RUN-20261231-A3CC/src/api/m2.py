"""M2 HTTP 分发入口：入库计划与多次收货上架接口。

仅作为 M2 的唯一 HTTP 分发入口，鉴权后由 src.app 通过 actor 注入
{userId, role, ownerId, warehouseId}；独立测试可直接向 service 函数或
handle_request 传 actor。
"""
from __future__ import annotations




from typing import Any, Optional

from src.m2.models import DomainError
from src.m2.service import (
    cancel_inbound_order,
    create_inbound_order,
    get_batch,
    get_inbound_order,
    list_batches,
    list_inbound_orders,
    list_stock_ledger,
    receive_inbound_order,
)


# ---------------------------------------------------------------------------
# 路径解析辅助
# ---------------------------------------------------------------------------

def _split_path(path: str) -> list[str]:
    """将路径拆分为非空段列表，忽略查询串与首尾斜杠。"""
    raw = str(path or "").split("?", 1)[0]
    return [seg for seg in raw.split("/") if seg]


def _error_response(status_code: int, code: str, message: str) -> tuple[int, dict]:
    return status_code, {"code": code, "message": message}


def _unauthorized() -> tuple[int, dict]:
    return _error_response(401, "UNAUTHORIZED", "未登录或缺少身份信息")


def _not_found() -> tuple[int, dict]:
    return _error_response(404, "NOT_FOUND", "资源不存在")


def _validation(message: str) -> tuple[int, dict]:
    return _error_response(400, "VALIDATION_ERROR", message)


def _body_dict(body: Optional[dict]) -> dict:
    if isinstance(body, dict):
        return body
    return {}


def _require_field(body: dict, name: str) -> Any:
    if name not in body or body.get(name) is None:
        raise DomainError(400, "VALIDATION_ERROR", f"{name} 必填")
    return body.get(name)


def _require_str(body: dict, name: str) -> str:
    value = _require_field(body, name)
    if not isinstance(value, str) or not value.strip():
        raise DomainError(400, "VALIDATION_ERROR", f"{name} 必填且为非空字符串")
    return value.strip()


def _require_int(body: dict, name: str) -> int:
    value = _require_field(body, name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DomainError(400, "VALIDATION_ERROR", f"{name} 必须为整数")
    return value


def _parse_page_param(query: dict[str, str], name: str, default: int) -> int:
    raw = query.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise DomainError(400, "VALIDATION_ERROR", f"{name} 必须为整数")


def _parse_query(path: str) -> dict[str, str]:
    raw = str(path or "")
    if "?" not in raw:
        return {}
    query_str = raw.split("?", 1)[1]
    result: dict[str, str] = {}
    for pair in query_str.split("&"):
        if not pair:
            continue
        if "=" in pair:
            key, value = pair.split("=", 1)
        else:
            key, value = pair, ""
        result[key] = value
    return result


# ---------------------------------------------------------------------------
# 路由处理
# ---------------------------------------------------------------------------

def _handle_create_inbound_order(
    actor: dict,
    body: dict,
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict]:
    warehouse_id = _require_str(body, "warehouseId")
    sku_id = _require_str(body, "skuId")
    planned_quantity = _require_int(body, "plannedQuantity")
    expected_arrival_date = _require_str(body, "expectedArrivalDate")
    result = create_inbound_order(
        actor,
        warehouse_id,
        sku_id,
        planned_quantity,
        expected_arrival_date,
        data_dir=data_dir,
        now=now,
    )
    return 201, result


def _handle_list_inbound_orders(
    actor: dict,
    query: dict[str, str],
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict]:
    page = _parse_page_param(query, "page", 1)
    page_size = _parse_page_param(query, "pageSize", 20)
    warehouse_id = query.get("warehouseId") or None
    sku_id = query.get("skuId") or None
    status = query.get("status") or None
    owner_id = query.get("ownerId") or None
    result = list_inbound_orders(
        actor,
        page=page,
        page_size=page_size,
        warehouse_id=warehouse_id,
        sku_id=sku_id,
        status=status,
        owner_id=owner_id,
        data_dir=data_dir,
        now=now,
    )
    return 200, result


def _handle_get_inbound_order(
    actor: dict,
    inbound_order_id: str,
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict]:
    result = get_inbound_order(
        actor,
        inbound_order_id,
        data_dir=data_dir,
        now=now,
    )
    return 200, result


def _handle_receive_inbound_order(
    actor: dict,
    inbound_order_id: str,
    body: dict,
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict]:
    received_quantity = _require_int(body, "receivedQuantity")
    production_date = _require_str(body, "productionDate")
    expiry_date = _require_str(body, "expiryDate")
    location = _require_str(body, "location")
    result = receive_inbound_order(
        actor,
        inbound_order_id,
        received_quantity,
        production_date,
        expiry_date,
        location,
        data_dir=data_dir,
        now=now,
    )
    return 200, result


def _handle_cancel_inbound_order(
    actor: dict,
    inbound_order_id: str,
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict]:
    result = cancel_inbound_order(
        actor,
        inbound_order_id,
        data_dir=data_dir,
        now=now,
    )
    return 200, result


def _handle_list_batches(
    actor: dict,
    query: dict[str, str],
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict]:
    page = _parse_page_param(query, "page", 1)
    page_size = _parse_page_param(query, "pageSize", 20)
    inbound_order_id = query.get("inboundOrderId") or None
    result = list_batches(
        actor,
        inbound_order_id=inbound_order_id,
        page=page,
        page_size=page_size,
        data_dir=data_dir,
        now=now,
    )
    return 200, result


def _handle_list_stock_ledger(
    actor: dict,
    query: dict[str, str],
    data_dir: Optional[str],
    now: Optional[str],
) -> tuple[int, dict]:
    page = _parse_page_param(query, "page", 1)
    page_size = _parse_page_param(query, "pageSize", 20)
    batch_id = query.get("batchId") or None
    result = list_stock_ledger(
        actor,
        batch_id=batch_id,
        page=page,
        page_size=page_size,
        data_dir=data_dir,
        now=now,
    )
    return 200, result


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def handle_request(
    method: str,
    path: str,
    headers: Optional[dict] = None,
    body: Optional[dict] = None,
    *,
    actor: Optional[dict] = None,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> tuple[int, dict]:
    """M2 HTTP 分发入口。

    返回 (status_code, response_body)。
    """
    if not isinstance(actor, dict) or not actor.get("userId"):
        return _unauthorized()

    verb = str(method or "").upper()
    segments = _split_path(path)
    query = _parse_query(path)
    payload = _body_dict(body)

    try:
        # /api/inbound-orders
        if len(segments) == 2 and segments[0] == "api" and segments[1] == "inbound-orders":
            if verb == "POST":
                return _handle_create_inbound_order(actor, payload, data_dir, now)
            if verb == "GET":
                return _handle_list_inbound_orders(actor, query, data_dir, now)
            return _error_response(405, "METHOD_NOT_ALLOWED", "不支持的请求方法")

        # /api/inbound-orders/{id}
        if (
            len(segments) == 3
            and segments[0] == "api"
            and segments[1] == "inbound-orders"
        ):
            inbound_order_id = segments[2]
            if verb == "GET":
                return _handle_get_inbound_order(actor, inbound_order_id, data_dir, now)
            return _error_response(405, "METHOD_NOT_ALLOWED", "不支持的请求方法")

        # /api/inbound-orders/{id}/receive
        if (
            len(segments) == 4
            and segments[0] == "api"
            and segments[1] == "inbound-orders"
            and segments[3] == "receive"
        ):
            inbound_order_id = segments[2]
            if verb == "POST":
                return _handle_receive_inbound_order(
                    actor, inbound_order_id, payload, data_dir, now
                )
            return _error_response(405, "METHOD_NOT_ALLOWED", "不支持的请求方法")

        # /api/inbound-orders/{id}/cancel
        if (
            len(segments) == 4
            and segments[0] == "api"
            and segments[1] == "inbound-orders"
            and segments[3] == "cancel"
        ):
            inbound_order_id = segments[2]
            if verb == "POST":
                return _handle_cancel_inbound_order(
                    actor, inbound_order_id, data_dir, now
                )
            return _error_response(405, "METHOD_NOT_ALLOWED", "不支持的请求方法")

        # /api/batches
        if len(segments) == 2 and segments[0] == "api" and segments[1] == "batches":
            if verb == "GET":
                return _handle_list_batches(actor, query, data_dir, now)
            return _error_response(405, "METHOD_NOT_ALLOWED", "不支持的请求方法")

        if len(segments) == 3 and segments[0] == "api" and segments[1] == "batches":
            batch_id = segments[2]
            if verb == "GET":
                try:
                    return 200, get_batch(actor, batch_id, data_dir=data_dir, now=now)
                except DomainError as exc:
                    return exc.status_code, exc.to_response()
            return _error_response(405, "METHOD_NOT_ALLOWED", "不支持的请求方法")

        # /api/stock-ledger
        if len(segments) == 2 and segments[0] == "api" and segments[1] == "stock-ledger":
            if verb == "GET":
                return _handle_list_stock_ledger(actor, query, data_dir, now)
            return _error_response(405, "METHOD_NOT_ALLOWED", "不支持的请求方法")

        return _not_found()

    except DomainError as exc:
        return exc.status_code, exc.to_response()
    except Exception as exc:  # pragma: no cover - 兜底
        return _error_response(500, "INTERNAL_ERROR", str(exc))
