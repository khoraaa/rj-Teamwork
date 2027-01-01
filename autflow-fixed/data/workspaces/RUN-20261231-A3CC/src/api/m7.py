from __future__ import annotations




from typing import Any

from src.m7.models import StockLedgerError
from src.m7.service import (
    get_batch,
    list_batches,
    list_stock_ledger,
    resolve_actor,
)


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


def _parse_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "1", "yes"):
            return True
        if text in ("false", "0", "no"):
            return False
    return None


def _parse_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    return None


def _normalize_path(path: str) -> str:
    if not isinstance(path, str):
        return ""
    raw = path.split("?", 1)[0].strip()
    if not raw:
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    while len(raw) > 1 and raw.endswith("/"):
        raw = raw[:-1]
    return raw


def _error_response(err: StockLedgerError) -> tuple[int, dict]:
    return err.status, {"code": err.code, "message": err.message}


def _resolve_actor_safe(
    headers: dict | None,
    actor: dict | None,
    data_dir: str | None,
) -> dict:
    if isinstance(actor, dict) and actor:
        return actor
    return resolve_actor(headers, data_dir=data_dir)


def handle_request(
    method: str,
    path: str,
    query: dict | None = None,
    body: dict | None = None,
    *,
    headers: dict | None = None,
    actor: dict | None = None,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    """M7 唯一 HTTP 分发入口。

    仅支持：
      GET /api/stock-ledger
      GET /api/batches
      GET /api/batches/{batchId}
    """
    try:
        verb = (method or "").strip().upper()
        normalized = _normalize_path(path)
        params: dict = query if isinstance(query, dict) else {}

        if verb != "GET":
            return 404, {"code": "NOT_FOUND", "message": "接口不存在"}

        if normalized == "/api/stock-ledger":
            resolved_actor = _resolve_actor_safe(headers, actor, data_dir)
            batch_id = _parse_int(params.get("batchId"))
            warehouse_id = _parse_int(params.get("warehouseId"))
            owner_id = _parse_int(params.get("ownerId"))
            ref_type = _parse_str(params.get("refType"))
            ref_id = _parse_str(params.get("refId"))
            page = _parse_int(params.get("page"), 1) or 1
            page_size = _parse_int(params.get("pageSize"), 20) or 20
            result = list_stock_ledger(
                resolved_actor,
                batch_id=batch_id,
                warehouse_id=warehouse_id,
                owner_id=owner_id,
                ref_type=ref_type,
                ref_id=ref_id,
                page=page,
                page_size=page_size,
                data_dir=data_dir,
                now=now,
            )
            return 200, result

        if normalized == "/api/batches":
            resolved_actor = _resolve_actor_safe(headers, actor, data_dir)
            warehouse_id = _parse_int(params.get("warehouseId"))
            owner_id = _parse_int(params.get("ownerId"))
            sku_id = _parse_int(params.get("skuId"))
            inbound_order_id = _parse_int(params.get("inboundOrderId"))
            frozen = _parse_bool(params.get("frozen"))
            expired = _parse_bool(params.get("expired"))
            page = _parse_int(params.get("page"), 1) or 1
            page_size = _parse_int(params.get("pageSize"), 20) or 20
            result = list_batches(
                resolved_actor,
                warehouse_id=warehouse_id,
                owner_id=owner_id,
                sku_id=sku_id,
                inbound_order_id=inbound_order_id,
                frozen=frozen,
                expired=expired,
                page=page,
                page_size=page_size,
                data_dir=data_dir,
                now=now,
            )
            return 200, result

        prefix = "/api/batches/"
        if normalized.startswith(prefix):
            tail = normalized[len(prefix):]
            if tail and "/" not in tail:
                batch_id = _parse_int(tail)
                if batch_id is None:
                    return 404, {"code": "NOT_FOUND", "message": "批次不存在"}
                resolved_actor = _resolve_actor_safe(headers, actor, data_dir)
                result = get_batch(
                    resolved_actor,
                    batch_id,
                    data_dir=data_dir,
                    now=now,
                )
                return 200, result

        return 404, {"code": "NOT_FOUND", "message": "接口不存在"}

    except StockLedgerError as err:
        return _error_response(err)
    except Exception:
        return 500, {"code": "INTERNAL_ERROR", "message": "内部错误"}