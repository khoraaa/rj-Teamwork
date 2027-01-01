"""m4 模块 HTTP 接口层：履约流转、取消与并发控制。"""
from __future__ import annotations




from typing import Any, Optional
from urllib.parse import unquote

from src.m4.models import ApiResponse, ServiceError
from src.m4.service import (
    allocate_outbound_order,
    cancel_outbound_order,
    get_batch_view,
    get_outbound_order,
    list_ledger_entries,
    pack_outbound_order,
    pick_outbound_order,
    ship_outbound_order,
)


def _error_response(status: int, code: str, message: str) -> ApiResponse:
    return ApiResponse(status=status, body={"code": code, "message": message})


def _normalize_path(path: str) -> str:
    if not isinstance(path, str):
        return ""
    p = path.split("?", 1)[0].strip()
    if not p.startswith("/"):
        p = "/" + p
    while "//" in p:
        p = p.replace("//", "/")
    if len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    return p


def _segments(path: str) -> list[str]:
    return [unquote(s) for s in path.split("/") if s]


def _ok(view: Any) -> ApiResponse:
    if hasattr(view, "to_dict"):
        return ApiResponse(status=200, body=view.to_dict())
    return ApiResponse(status=200, body=view)


def _query_param(path: str, name: str) -> Optional[str]:
    if "?" not in path:
        return None
    query = path.split("?", 1)[1]
    for pair in query.split("&"):
        if not pair:
            continue
        if "=" in pair:
            k, v = pair.split("=", 1)
        else:
            k, v = pair, ""
        if unquote(k) == name:
            return unquote(v)
    return None


def _dispatch(
    method: str,
    path: str,
    body: Optional[dict],
    headers: Optional[dict],
    actor: Optional[dict],
    data_dir: Optional[str],
    now: Optional[str],
) -> ApiResponse:
    segs = _segments(path)
    m = (method or "").upper()

    # /api/outbound-orders/{id}/{action}
    if len(segs) == 4 and segs[0] == "api" and segs[1] == "outbound-orders":
        order_id = segs[2]
        action = segs[3]
        if m == "POST":
            if action == "allocate":
                return _ok(
                    allocate_outbound_order(
                        order_id, actor, data_dir=data_dir, now=now
                    )
                )
            if action == "pick":
                return _ok(
                    pick_outbound_order(order_id, actor, data_dir=data_dir, now=now)
                )
            if action == "pack":
                return _ok(
                    pack_outbound_order(order_id, actor, data_dir=data_dir, now=now)
                )
            if action == "ship":
                return _ok(
                    ship_outbound_order(order_id, actor, data_dir=data_dir, now=now)
                )
            if action == "cancel":
                return _ok(
                    cancel_outbound_order(order_id, actor, data_dir=data_dir, now=now)
                )
        return _error_response(404, "NOT_FOUND", "接口不存在")

    # /api/outbound-orders/{id}
    if len(segs) == 3 and segs[0] == "api" and segs[1] == "outbound-orders":
        order_id = segs[2]
        if m == "GET":
            return _ok(get_outbound_order(order_id, actor, data_dir=data_dir, now=now))
        return _error_response(404, "NOT_FOUND", "接口不存在")

    # /api/batches/{id}
    if len(segs) == 3 and segs[0] == "api" and segs[1] == "batches":
        batch_id = segs[2]
        if m == "GET":
            return _ok(get_batch_view(batch_id, actor, data_dir=data_dir, now=now))
        return _error_response(404, "NOT_FOUND", "接口不存在")

    # /api/stock-ledger?batchId=...
    if len(segs) == 2 and segs[0] == "api" and segs[1] == "stock-ledger":
        if m == "GET":
            batch_id = _query_param(path, "batchId")
            if batch_id is None:
                batch_id = _query_param(path, "batch_id")
            if batch_id is None:
                return _error_response(404, "NOT_FOUND", "缺少 batchId 参数")
            entries = list_ledger_entries(
                batch_id, actor, data_dir=data_dir, now=now
            )
            return ApiResponse(
                status=200,
                body=[e.to_dict() if hasattr(e, "to_dict") else e for e in entries],
            )
        return _error_response(404, "NOT_FOUND", "接口不存在")

    return _error_response(404, "NOT_FOUND", "接口不存在")


def handle_request(
    method: str,
    path: str,
    body: Optional[dict] = None,
    headers: Optional[dict] = None,
    actor: Optional[dict] = None,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> ApiResponse:
    """分发 m4 模块 HTTP 请求，返回 ApiResponse。"""
    normalized = _normalize_path(path)
    try:
        return _dispatch(
            method, normalized, body, headers, actor, data_dir, now
        )
    except ServiceError as exc:
        return _error_response(exc.status, exc.code, exc.message)
    except Exception as exc:  # pragma: no cover - 兜底
        return _error_response(500, "INTERNAL_ERROR", str(exc))