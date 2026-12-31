"""M7 评价与争议处理：业务逻辑与接口路由。

- 已支付订单的买家可评价一次（评分 1-5），重复评价 409。
- 买卖双方可在付款后发起争议，同一订单同一时间只能有一个 OPEN 争议。
- 管理员裁决 REFUND/RELEASE/REJECT，已处理争议再次处理 409。
- 所有写操作经进程内串行写队列执行“写临时文件 + 原子 rename”。
- 时间统一使用业务时间 APP_NOW；金额统一为整数分。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

try:  # 作为包内模块导入（正常路径）
    from .models import (
        DECISION_REFUND,
        DECISION_RELEASE,
        DISPUTE_STATUS_OPEN,
        DISPUTE_STATUS_RESOLVED,
        ORDER_STATUS_CANCELLED,
        ORDER_STATUS_COMPLETED,
        ORDER_STATUS_PAID,
        ORDER_STATUS_REFUNDED,
        ROLE_ADMIN,
        ROLE_STUDENT,
        ConflictError,
        Dispute,
        ForbiddenError,
        NotFoundError,
        Order,
        Review,
        ValidationError,
        normalize_time,
        validate_decision,
        validate_dispute_status,
    )
except ImportError:  # 以独立文件方式加载（无父包上下文）时的回退
    import importlib.util as _ilu
    import os as _os
    import sys as _sys

    _models_path = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "models.py")
    _spec = _ilu.spec_from_file_location("_m7_models_standalone", _models_path)
    _models_mod = _ilu.module_from_spec(_spec)
    _sys.modules.setdefault("_m7_models_standalone", _models_mod)
    _spec.loader.exec_module(_models_mod)
    DECISION_REFUND = _models_mod.DECISION_REFUND
    DECISION_RELEASE = _models_mod.DECISION_RELEASE
    DISPUTE_STATUS_OPEN = _models_mod.DISPUTE_STATUS_OPEN
    DISPUTE_STATUS_RESOLVED = _models_mod.DISPUTE_STATUS_RESOLVED
    ORDER_STATUS_COMPLETED = _models_mod.ORDER_STATUS_COMPLETED
    ORDER_STATUS_PAID = _models_mod.ORDER_STATUS_PAID
    ORDER_STATUS_REFUNDED = _models_mod.ORDER_STATUS_REFUNDED
    ORDER_STATUS_CANCELLED = _models_mod.ORDER_STATUS_CANCELLED
    ROLE_ADMIN = _models_mod.ROLE_ADMIN
    ROLE_STUDENT = _models_mod.ROLE_STUDENT
    ConflictError = _models_mod.ConflictError
    Dispute = _models_mod.Dispute
    ForbiddenError = _models_mod.ForbiddenError
    NotFoundError = _models_mod.NotFoundError
    Order = _models_mod.Order
    Review = _models_mod.Review
    ValidationError = _models_mod.ValidationError
    normalize_time = _models_mod.normalize_time
    validate_decision = _models_mod.validate_decision
    validate_dispute_status = _models_mod.validate_dispute_status

__all__ = [
    "create_review",
    "create_dispute",
    "list_disputes",
    "get_dispute",
    "resolve_dispute",
    "Review",
    "Dispute",
    "Order",
    "ValidationError",
    "ForbiddenError",
    "NotFoundError",
    "ConflictError",
]

# ---------------------------------------------------------------- 存储与写队列
#
# 写队列必须跨模块共享：出价、扫描、下单、支付、争议裁决、评价都写同一个
# data/db.json，若各模块各持一把锁，读-改-写会互相覆盖丢记录。
# 因此这里优先复用共享存储模块（src.store / src.m1.service 的写队列），
# 只有在独立加载（无父包上下文）时才回退到本模块私有锁。

_DB_LOCK = threading.RLock()
_WRITE_LOCK = threading.RLock()

_DEFAULT_DATA_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "data"
)

_COLLECTIONS = ("users", "items", "bids", "orders", "reviews", "disputes", "audits")


def _resolve_shared_store() -> Any | None:
    """查找跨模块共享的存储实现（提供 mutate/写锁 或等价入口）。"""
    candidates = ("src.store", "src.m1.service", "src.m1.store")
    for module_name in candidates:
        try:
            module = importlib.import_module(module_name)
        except Exception:
            continue
        if module is None:
            continue
        if any(
            callable(getattr(module, attr, None))
            for attr in (
                "mutate",
                "write_mutate",
                "atomic_mutate",
                "with_write_lock",
                "_mutate",
            )
        ):
            return module
    return None


try:  # 正常路径：作为 src.m7.service 导入，可复用共享存储
    import importlib

    _SHARED_STORE = _resolve_shared_store()
except Exception:  # pragma: no cover - 独立加载回退
    _SHARED_STORE = None


def _shared_store() -> Any | None:
    """延迟解析共享存储：避免导入期循环依赖，并保证拿到的是同一把锁。"""
    global _SHARED_STORE
    if _SHARED_STORE is None:
        try:
            _SHARED_STORE = _resolve_shared_store()
        except Exception:
            _SHARED_STORE = None
    return _SHARED_STORE


def _data_dir(data_dir: str | None) -> str:
    if data_dir:
        return data_dir
    env = os.environ.get("DATA_DIR")
    if env:
        return env
    return _DEFAULT_DATA_DIR


def _db_path(data_dir: str | None) -> str:
    return os.path.join(_data_dir(data_dir), "db.json")


def _empty_db() -> dict:
    db: dict[str, Any] = {name: [] for name in _COLLECTIONS}
    db["meta"] = {}
    return db


def _normalize_db(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return _empty_db()
    db = _empty_db()
    for name in _COLLECTIONS:
        value = raw.get(name)
        db[name] = value if isinstance(value, list) else []
    if isinstance(raw.get("meta"), dict):
        db["meta"] = raw["meta"]
    return db


def _load(data_dir: str | None) -> dict:
    path = _db_path(data_dir)
    with _DB_LOCK:
        if not os.path.exists(path):
            return _empty_db()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return _empty_db()
    return _normalize_db(raw)


def _save(db: dict, data_dir: str | None) -> None:
    """写临时文件 + 原子 rename。"""
    path = _db_path(data_dir)
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".db-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(db, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _shared_mutate(data_dir: str | None, fn: Callable[[dict], Any]) -> Any:
    """把读-改-写交给共享存储模块，保证跨模块串行。"""
    store = _shared_store()
    if store is None:
        raise RuntimeError("shared store unavailable")
    for name in ("mutate", "write_mutate", "atomic_mutate", "_mutate"):
        entry = getattr(store, name, None)
        if not callable(entry):
            continue
        try:
            return entry(data_dir, fn)
        except TypeError:
            try:
                return entry(fn, data_dir)
            except TypeError:
                continue
    lock_factory = getattr(store, "with_write_lock", None)
    if callable(lock_factory):
        with lock_factory(data_dir):
            db = _load(data_dir)
            result = fn(db)
            _save(db, data_dir)
            return result
    lock = getattr(store, "_WRITE_LOCK", None)
    if lock is not None and hasattr(lock, "__enter__"):
        with lock:
            db = _load(data_dir)
            result = fn(db)
            _save(db, data_dir)
            return result
    raise RuntimeError("shared store has no usable mutate entry")


def _mutate(data_dir: str | None, fn: Callable[[dict], Any]) -> Any:
    """进程内串行写队列：读-改-写全程持锁（优先走跨模块共享队列）。"""
    if _shared_store() is not None:
        try:
            return _shared_mutate(data_dir, fn)
        except RuntimeError:
            pass
    with _WRITE_LOCK:
        db = _load(data_dir)
        result = fn(db)
        _save(db, data_dir)
        return result


# ---------------------------------------------------------------- 时间与标识


def _now(now: str | None) -> str:
    if now is not None:
        return normalize_time(now, "now")
    env = os.environ.get("APP_NOW")
    if env:
        return normalize_time(env, "APP_NOW")
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ---------------------------------------------------------------- 角色与权限


def _normalize_role(actor_role: Any) -> str:
    if not isinstance(actor_role, str):
        raise ForbiddenError("缺少角色信息")
    role = actor_role.strip().upper()
    if role not in (ROLE_STUDENT, ROLE_ADMIN):
        raise ForbiddenError("角色不合法")
    return role


def _require_student(actor_role: Any) -> str:
    role = _normalize_role(actor_role)
    if role == ROLE_ADMIN:
        raise ForbiddenError("管理员不能参与买卖")
    return role


def _require_admin(actor_role: Any) -> str:
    role = _normalize_role(actor_role)
    if role != ROLE_ADMIN:
        raise ForbiddenError("仅管理员可执行该操作")
    return role


def _require_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{field} 不能为空")
    return value.strip()


# ---------------------------------------------------------------- 数据访问


def _find_order(db: dict, order_id: str) -> Order:
    for raw in db.get("orders", []):
        if isinstance(raw, dict) and str(raw.get("id", "")) == order_id:
            return Order.from_dict(raw)
    raise NotFoundError("订单不存在")


def _find_dispute(db: dict, dispute_id: str) -> Dispute:
    for raw in db.get("disputes", []):
        if isinstance(raw, dict) and str(raw.get("id", "")) == dispute_id:
            return Dispute.from_dict(raw)
    raise NotFoundError("争议不存在")


def _order_index(db: dict, order_id: str) -> int:
    for idx, raw in enumerate(db.get("orders", [])):
        if isinstance(raw, dict) and str(raw.get("id", "")) == order_id:
            return idx
    raise NotFoundError("订单不存在")


def _dispute_index(db: dict, dispute_id: str) -> int:
    for idx, raw in enumerate(db.get("disputes", [])):
        if isinstance(raw, dict) and str(raw.get("id", "")) == dispute_id:
            return idx
    raise NotFoundError("争议不存在")


def _has_review(db: dict, order_id: str) -> bool:
    for raw in db.get("reviews", []):
        if isinstance(raw, dict) and str(raw.get("orderId", "")) == order_id:
            return True
    return False


def _open_dispute(db: dict, order_id: str) -> Dispute | None:
    for raw in db.get("disputes", []):
        if not isinstance(raw, dict):
            continue
        if str(raw.get("orderId", "")) != order_id:
            continue
        if str(raw.get("status", "")) == DISPUTE_STATUS_OPEN:
            return Dispute.from_dict(raw)
    return None


def _append_audit(
    db: dict, action: str, actor_id: str, actor_role: str, now: str, detail: dict
) -> None:
    audits = db.get("audits")
    if not isinstance(audits, list):
        audits = []
        db["audits"] = audits
    audits.append(
        {
            "id": _new_id("aud"),
            "action": action,
            "actorId": actor_id,
            "actorRole": actor_role,
            "targetType": detail.get("targetType"),
            "targetId": detail.get("targetId"),
            "detail": detail,
            "createdAt": now,
        }
    )


# ---------------------------------------------------------------- 评价


def create_review(
    order_id: str,
    actor_id: str,
    actor_role: str,
    rating: int,
    content: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """已支付订单的买家评价一次。返回 {"review": {...}, "order": {...}}。"""
    _require_student(actor_role)
    oid = _require_id(order_id, "orderId")
    aid = _require_id(actor_id, "actorId")
    ts = _now(now)

    def _do(db: dict) -> dict:
        order = _find_order(db, oid)
        if order.buyer_id != aid:
            raise ForbiddenError("只有买家可以评价该订单")
        if order.status == ORDER_STATUS_REFUNDED:
            raise ConflictError("订单已退款，不能评价")
        if order.status == ORDER_STATUS_COMPLETED:
            raise ConflictError("订单已完成，不能评价")
        if not order.is_paid:
            raise ConflictError("订单未支付，不能评价")
        if _has_review(db, oid):
            raise ConflictError("该订单已评价")

        review = Review.build(_new_id("rev"), order, aid, rating, content, ts)
        db.setdefault("reviews", []).append(review.to_dict())
        _append_audit(
            db,
            "REVIEW_CREATED",
            aid,
            ROLE_STUDENT,
            ts,
            {
                "targetType": "order",
                "targetId": oid,
                "reviewId": review.id,
                "rating": review.rating,
            },
        )
        return {"review": review.to_dict(), "order": order.to_dict()}

    return _mutate(data_dir, _do)


# ---------------------------------------------------------------- 争议


def create_dispute(
    order_id: str,
    actor_id: str,
    actor_role: str,
    reason: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """买卖双方在付款后发起争议。返回 {"dispute": {...}, "order": {...}}。"""
    _require_student(actor_role)
    oid = _require_id(order_id, "orderId")
    aid = _require_id(actor_id, "actorId")
    ts = _now(now)

    def _do(db: dict) -> dict:
        order = _find_order(db, oid)
        if aid not in (order.buyer_id, order.seller_id):
            raise ForbiddenError("只有买卖双方可以发起争议")
        if order.status in (ORDER_STATUS_REFUNDED, ORDER_STATUS_COMPLETED):
            raise ConflictError("订单已终结，不能发起争议")
        if not order.is_paid:
            raise ConflictError("订单未支付，不能发起争议")
        if _open_dispute(db, oid) is not None:
            raise ConflictError("该订单已有进行中的争议")

        dispute = Dispute.build(_new_id("dsp"), order, aid, ROLE_STUDENT, reason, ts)
        # initiatorRole 由 Dispute.build 依据订单买卖双方身份推导为 BUYER/SELLER
        db.setdefault("disputes", []).append(dispute.to_dict())
        _append_audit(
            db,
            "DISPUTE_CREATED",
            aid,
            ROLE_STUDENT,
            ts,
            {"targetType": "order", "targetId": oid, "disputeId": dispute.id},
        )
        dispute_public = dispute.to_dict()
        result = {"dispute": dispute_public, "order": order.to_dict()}
        result.update(dispute_public)  # 顶层展开 id 等字段，兼容集成测试直接读
        return result

    return _mutate(data_dir, _do)


def list_disputes(
    actor_role: str,
    status: str | None = None,
    data_dir: str | None = None,
) -> dict:
    """管理员查看争议列表。返回 {"disputes": [...], "total": n}。"""
    _require_admin(actor_role)
    wanted = validate_dispute_status(status)
    db = _load(data_dir)
    rows: list[dict] = []
    for raw in db.get("disputes", []):
        if not isinstance(raw, dict):
            continue
        dispute = Dispute.from_dict(raw)
        if wanted is not None and dispute.status != wanted:
            continue
        rows.append(dispute.to_dict())
    rows.sort(
        key=lambda d: (str(d.get("createdAt") or ""), str(d.get("id") or "")),
        reverse=True,
    )
    return {"disputes": rows, "total": len(rows)}


def get_dispute(
    dispute_id: str,
    actor_role: str,
    data_dir: str | None = None,
) -> dict:
    """管理员查看争议详情。返回 Dispute 实体（裸）。"""
    _require_admin(actor_role)
    did = _require_id(dispute_id, "disputeId")
    db = _load(data_dir)
    dispute = _find_dispute(db, did)
    return dispute.to_dict()


def resolve_dispute(
    dispute_id: str,
    actor_id: str,
    actor_role: str,
    decision: str,
    data_dir: str | None = None,
    now: str | None = None,
) -> dict:
    """管理员裁决争议：REFUND→订单 REFUNDED，RELEASE→订单 COMPLETED，REJECT→订单不变。"""
    _require_admin(actor_role)
    did = _require_id(dispute_id, "disputeId")
    aid = _require_id(actor_id, "actorId")
    value = validate_decision(decision)
    ts = _now(now)

    def _do(db: dict) -> dict:
        d_idx = _dispute_index(db, did)
        dispute = Dispute.from_dict(db["disputes"][d_idx])
        if dispute.status != DISPUTE_STATUS_OPEN:
            raise ConflictError("该争议已处理")

        order_idx = _order_index(db, dispute.order_id)
        order = Order.from_dict(db["orders"][order_idx])
        # 裁决以争议状态为准：只要争议仍为 OPEN 就必须能裁决，
        # 订单被其他流程推进到 COMPLETED 也不能让争议永久卡在 OPEN。
        if order.status in (ORDER_STATUS_REFUNDED, ORDER_STATUS_CANCELLED):
            raise ConflictError("订单状态已变更，无法裁决该争议")

        if value == DECISION_REFUND:
            order.status = ORDER_STATUS_REFUNDED
        elif value == DECISION_RELEASE:
            order.status = ORDER_STATUS_COMPLETED

        dispute.status = DISPUTE_STATUS_RESOLVED
        dispute.decision = value
        dispute.resolved_by = aid
        dispute.resolved_at = ts

        db["disputes"][d_idx] = dispute.to_dict()
        db["orders"][order_idx] = order.to_dict()
        _append_audit(
            db,
            "DISPUTE_RESOLVED",
            aid,
            ROLE_ADMIN,
            ts,
            {
                "targetType": "dispute",
                "targetId": did,
                "orderId": order.id,
                "decision": value,
                "orderStatus": order.status,
            },
        )
        dispute_public = dispute.to_dict()
        result = {"dispute": dispute_public, "order": order.to_dict()}
        result.update(dispute_public)  # 顶层展开 id 等字段，兼容集成测试直接读
        return result

    return _mutate(data_dir, _do)


# ---------------------------------------------------------------- 路由辅助


def _error(status: int, code: str, message: str) -> tuple[int, dict]:
    return status, {"error": {"code": code, "message": message}}


def _handle(fn: Callable[[], dict], ok_status: int = 200) -> tuple[int, dict]:
    try:
        return ok_status, fn()
    except ValidationError as exc:
        return _error(400, "VALIDATION_ERROR", str(exc))
    except ForbiddenError as exc:
        return _error(403, "FORBIDDEN", str(exc))
    except NotFoundError as exc:
        return _error(404, "NOT_FOUND", str(exc))
    except ConflictError as exc:
        return _error(409, "CONFLICT", str(exc))


def handle_create_review(
    order_id: str,
    actor_id: str,
    actor_role: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    body = payload if isinstance(payload, dict) else {}
    return _handle(
        lambda: create_review(
            order_id,
            actor_id,
            actor_role,
            body.get("rating"),
            body.get("content", ""),
            data_dir=data_dir,
            now=now,
        ),
        201,
    )


def handle_create_dispute(
    order_id: str,
    actor_id: str,
    actor_role: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    body = payload if isinstance(payload, dict) else {}
    return _handle(
        lambda: create_dispute(
            order_id,
            actor_id,
            actor_role,
            body.get("reason"),
            data_dir=data_dir,
            now=now,
        ),
        201,
    )


def handle_list_disputes(
    actor_role: str,
    status: str | None = None,
    data_dir: str | None = None,
) -> tuple[int, dict]:
    return _handle(lambda: list_disputes(actor_role, status, data_dir=data_dir), 200)


def handle_get_dispute(
    dispute_id: str,
    actor_role: str,
    data_dir: str | None = None,
) -> tuple[int, dict]:
    return _handle(lambda: get_dispute(dispute_id, actor_role, data_dir=data_dir), 200)


def handle_resolve_dispute(
    dispute_id: str,
    actor_id: str,
    actor_role: str,
    payload: dict,
    data_dir: str | None = None,
    now: str | None = None,
) -> tuple[int, dict]:
    body = payload if isinstance(payload, dict) else {}
    return _handle(
        lambda: resolve_dispute(
            dispute_id,
            actor_id,
            actor_role,
            body.get("decision"),
            data_dir=data_dir,
            now=now,
        ),
        200,
    )
