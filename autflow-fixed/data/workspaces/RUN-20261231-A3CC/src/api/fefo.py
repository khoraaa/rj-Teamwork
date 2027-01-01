from __future__ import annotations




from typing import Any

from src.fefo.models import FefoError
from src.fefo.service import (
    allocate_outbound_order,
    create_outbound_order,
    get_outbound_order,
    list_outbound_orders,
)


def _error_response(exc: FefoError) -> dict[str, Any]:
    return {
        "status": int(exc.status),
        "body": exc.to_response(),
    }


def _ok_response(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {"status": int(status), "body": body}


def _extract_actor(request: dict[str, Any]) -> dict[str, Any]:
    actor = request.get("actor")
    if isinstance(actor, dict):
        return actor
    headers = request.get("headers")
    if isinstance(headers, dict):
        for key in ("Authorization", "authorization"):
            value = headers.get(key)
            if isinstance(value, str) and value.strip():
                token = value.strip()
                if token.lower().startswith("bearer "):
                    token = token[7:].strip()
                if token:
                    return {"id": token, "role": "owner", "ownerId": token}
    return {}


def _extract_body(request: dict[str, Any]) -> dict[str, Any]:
    body = request.get("body")
    if isinstance(body, dict):
        return body
    if isinstance(body, str) and body.strip():
        import json

        try:
            parsed = json.loads(body)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _extract_query(request: dict[str, Any]) -> dict[str, Any]:
    query = request.get("query")
    if isinstance(query, dict):
        return query
    return {}


def _extract_path_params(request: dict[str, Any]) -> dict[str, Any]:
    params = request.get("pathParams")
    if isinstance(params, dict):
        return params
    params = request.get("params")
    if isinstance(params, dict):
        return params
    return {}


def _parse_int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            return default
    return default


def _normalize_method(request: dict[str, Any]) -> str:
    method = request.get("method")
    if isinstance(method, str):
        return method.strip().upper()
    return ""


def _normalize_path(request: dict[str, Any]) -> str:
    path = request.get("path")
    if isinstance(path, str):
        text = path.strip()
        if "?" in text:
            text = text.split("?", 1)[0]
        if len(text) > 1 and text.endswith("/"):
            text = text.rstrip("/")
        return text
    return ""


def _split_segments(path: str) -> list[str]:
    return [seg for seg in path.split("/") if seg]


def _match_outbound_orders_collection(method: str, segments: list[str]) -> bool:
    return method == "POST" and segments == ["api", "outbound-orders"]


def _match_outbound_orders_list(method: str, segments: list[str]) -> bool:
    return method == "GET" and segments == ["api", "outbound-orders"]


def _match_outbound_order_detail(method: str, segments: list[str]) -> str | None:
    if method == "GET" and len(segments) == 3 and segments[:2] == ["api", "outbound-orders"]:
        return segments[2]
    return None


def _match_outbound_order_allocate(method: str, segments: list[str]) -> str | None:
    if (
        method == "POST"
        and len(segments) == 4
        and segments[:2] == ["api", "outbound-orders"]
        and segments[3] == "allocate"
    ):
        return segments[2]
    return None


def handle_request(
    request: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """FEFO 模块唯一分发入口，返回 {status, body}。"""
    if not isinstance(request, dict):
        return _error_response(FefoError("VALIDATION_ERROR", "请求格式错误", 400))

    method = _normalize_method(request)
    path = _normalize_path(request)
    segments = _split_segments(path)
    actor = _extract_actor(request)
    body = _extract_body(request)
    query = _extract_query(request)
    path_params = _extract_path_params(request)

    try:
        if _match_outbound_orders_collection(method, segments):
            warehouse_id = body.get("warehouseId")
            sku_id = body.get("skuId")
            quantity = body.get("quantity")
            if not isinstance(warehouse_id, str) or not warehouse_id.strip():
                raise FefoError("VALIDATION_ERROR", "warehouseId 必填", 400)
            if not isinstance(sku_id, str) or not sku_id.strip():
                raise FefoError("VALIDATION_ERROR", "skuId 必填", 400)
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
                raise FefoError("VALIDATION_ERROR", "quantity 必须为正整数", 400)
            result = create_outbound_order(
                actor,
                warehouse_id.strip(),
                sku_id.strip(),
                quantity,
                data_dir=data_dir,
                now=now,
            )
            return _ok_response(201, result)

        if _match_outbound_orders_list(method, segments):
            page = _parse_int(query.get("page"), 1) or 1
            page_size = _parse_int(query.get("pageSize"), 20) or 20
            status_filter = query.get("status")
            warehouse_filter = query.get("warehouseId")
            sku_filter = query.get("skuId")
            result = list_outbound_orders(
                actor,
                data_dir=data_dir,
                now=now,
                page=page,
                page_size=page_size,
                status=status_filter if isinstance(status_filter, str) and status_filter else None,
                warehouse_id=warehouse_filter if isinstance(warehouse_filter, str) and warehouse_filter else None,
                sku_id=sku_filter if isinstance(sku_filter, str) and sku_filter else None,
            )
            return _ok_response(200, result)

        detail_id = _match_outbound_order_detail(method, segments)
        if detail_id is not None:
            order_id = path_params.get("id") or detail_id
            result = get_outbound_order(str(order_id), actor, data_dir=data_dir, now=now)
            return _ok_response(200, result)

        allocate_id = _match_outbound_order_allocate(method, segments)
        if allocate_id is not None:
            order_id = path_params.get("id") or allocate_id
            result = allocate_outbound_order(str(order_id), actor, data_dir=data_dir, now=now)
            return _ok_response(200, result)

        return _error_response(FefoError("NOT_FOUND", "接口不存在", 404))
    except FefoError as exc:
        return _error_response(exc)
    except Exception as exc:  # pragma: no cover - 兜底
        return _error_response(FefoError("INTERNAL_ERROR", str(exc), 500))