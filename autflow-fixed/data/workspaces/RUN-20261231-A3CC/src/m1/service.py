"""平台基础数据、账号与对象级隔离服务。

本模块提供平台基础数据（仓库、货主、SKU、账号）的持久化与查询，会话认证，
以及基于账号角色与对象归属的访问控制辅助函数。所有数据均通过 src.json.service
提供的 JSON 存储接口读写，不直接操作文件系统。
"""
from __future__ import annotations


import hashlib
import os
import secrets
import threading
import time
from datetime import date, datetime, timezone
from typing import Any, Optional

from src.json.service import (
    load_collection,
    load_mapping,
    save_collection,
    save_mapping,
)
from src.m1.models import (
    DEFAULT_ADMIN_PASSWORD,
    DEFAULT_ADMIN_USERNAME,
    ERROR_CODE_FORBIDDEN,
    ERROR_CODE_NOT_FOUND,
    ERROR_CODE_UNAUTHORIZED,
    ERROR_CODE_VALIDATION,
    ROLE_ADMIN,
    ROLE_KEEPER,
    ROLE_OWNER,
    ROLE_SUPERVISOR,
    ROLES,
    Account,
    AccountPublic,
    M1Error,
    Owner,
    Session,
    Sku,
    Warehouse,
    forbidden_error,
    not_found_error,
    unauthorized_error,
    validation_error,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

COLLECTION_WAREHOUSES = "warehouses"
COLLECTION_OWNERS = "owners"
COLLECTION_SKUS = "skus"
COLLECTION_ACCOUNTS = "accounts"
COLLECTION_SESSIONS = "sessions"

DEFAULT_PAGE = 1
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 1000

_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 时间与通用辅助
# ---------------------------------------------------------------------------


def resolve_business_date(now: Optional[str] = None) -> str:
    """统一业务日期，格式 YYYY-MM-DD。

    优先使用显式 now 参数，其次环境变量 APP_NOW，最后服务器当前日期。
    """
    candidate = now if now else os.environ.get("APP_NOW")
    if candidate:
        text = str(candidate).strip()
        if text:
            try:
                return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
            except ValueError:
                if len(text) >= 10:
                    return text[:10]
    return date.today().isoformat()


def _now_iso(now: Optional[str] = None) -> str:
    if now:
        return str(now)
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _normalize_text(value: Any, field_name: str, *, required: bool = True) -> str:
    if value is None:
        if required:
            raise validation_error(f"{field_name} 不能为空")
        return ""
    if not isinstance(value, str):
        raise validation_error(f"{field_name} 必须为字符串")
    text = value.strip()
    if required and not text:
        raise validation_error(f"{field_name} 不能为空")
    return text


def _normalize_optional_text(value: Any, field_name: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise validation_error(f"{field_name} 必须为字符串")
    text = value.strip()
    return text or None


def _normalize_page(value: Any, default: int = DEFAULT_PAGE) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if number < 1:
        return 1
    return number


def _normalize_page_size(value: Any, default: int = DEFAULT_PAGE_SIZE) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    if number < 1:
        return 1
    if number > MAX_PAGE_SIZE:
        return MAX_PAGE_SIZE
    return number


def _paginate(items: list[Any], page: int, page_size: int) -> dict[str, Any]:
    page = _normalize_page(page)
    page_size = _normalize_page_size(page_size)
    total = len(items)
    start = (page - 1) * page_size
    end = start + page_size
    return {
        "items": items[start:end],
        "total": total,
        "page": page,
        "pageSize": page_size,
    }


def _next_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000)}_{secrets.token_hex(3)}"


def _hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 存储辅助
# ---------------------------------------------------------------------------


def _load_list(name: str, data_dir: Optional[str] = None) -> list[dict[str, Any]]:
    items = load_collection(name, data_dir=data_dir)
    return [item for item in items if isinstance(item, dict)]


def _save_list(name: str, items: list[dict[str, Any]], data_dir: Optional[str] = None) -> None:
    save_collection(name, items, data_dir=data_dir)


def _load_sessions(data_dir: Optional[str] = None) -> dict[str, Any]:
    mapping = load_mapping(COLLECTION_SESSIONS, data_dir=data_dir)
    return mapping if isinstance(mapping, dict) else {}


def _save_sessions(mapping: dict[str, Any], data_dir: Optional[str] = None) -> None:
    save_mapping(COLLECTION_SESSIONS, mapping, data_dir=data_dir)


# ---------------------------------------------------------------------------
# 种子数据
# ---------------------------------------------------------------------------


def ensure_seed_data(data_dir: Optional[str] = None) -> dict[str, Any]:
    """确保预置管理员、四角色账号及基础资料存在，返回种子数据摘要。"""
    with _LOCK:
        accounts = _load_list(COLLECTION_ACCOUNTS, data_dir=data_dir)
        existing = None
        for item in accounts:
            if item.get("username") == DEFAULT_ADMIN_USERNAME:
                existing = item
                break
        if existing is None:
            timestamp = _now_iso()
            admin = Account(
                id=_next_id("acc"),
                username=DEFAULT_ADMIN_USERNAME,
                passwordHash=_hash_password(DEFAULT_ADMIN_PASSWORD),
                role=ROLE_ADMIN,
                warehouseId=None,
                ownerId=None,
                createdAt=timestamp,
            )
            accounts.append(admin.to_dict())
            _save_list(COLLECTION_ACCOUNTS, accounts, data_dir=data_dir)
            existing = admin.to_dict()

        timestamp = _now_iso()

        warehouses = _load_list(COLLECTION_WAREHOUSES, data_dir=data_dir)
        warehouse_ids: dict[str, str] = {}
        for code, name in (("WH-A", "仓库 A"), ("WH-B", "仓库 B")):
            found = next((item for item in warehouses if item.get("code") == code), None)
            if found is None:
                found = Warehouse(
                    id=_next_id("wh"),
                    code=code,
                    name=name,
                    address=None,
                    createdAt=timestamp,
                ).to_dict()
                warehouses.append(found)
            warehouse_ids[code] = str(found.get("id", ""))
        if warehouses:
            _save_list(COLLECTION_WAREHOUSES, warehouses, data_dir=data_dir)

        owners = _load_list(COLLECTION_OWNERS, data_dir=data_dir)
        owner_ids: dict[str, str] = {}
        for code, name in (("OWNER-A", "货主 A"), ("OWNER-B", "货主 B")):
            found = next((item for item in owners if item.get("code") == code), None)
            if found is None:
                found = Owner(
                    id=_next_id("own"),
                    code=code,
                    name=name,
                    contact=None,
                    createdAt=timestamp,
                ).to_dict()
                owners.append(found)
            owner_ids[code] = str(found.get("id", ""))
        if owners:
            _save_list(COLLECTION_OWNERS, owners, data_dir=data_dir)

        skus = _load_list(COLLECTION_SKUS, data_dir=data_dir)
        for sku_code, name, expiry in (
            ("SKU-1", "预置商品 1", "2030-12-31"),
            ("SKU-2", "预置商品 2", "2030-12-31"),
            ("SKU-3", "预置商品 3", "2030-12-31"),
        ):
            if not any(item.get("skuCode") == sku_code for item in skus):
                skus.append(
                    Sku(
                        id=_next_id("sku"),
                        skuCode=sku_code,
                        name=name,
                        unit=None,
                        createdAt=timestamp,
                        expiryDate=expiry,
                    ).to_dict()
                )
        if skus:
            _save_list(COLLECTION_SKUS, skus, data_dir=data_dir)

        seed_accounts = (
            ("sup_a", "sup123", ROLE_SUPERVISOR, "WH-A", None),
            ("sup_b", "sup123", ROLE_SUPERVISOR, "WH-B", None),
            ("keeper_a", "keeper123", ROLE_KEEPER, "WH-A", None),
            ("keeper_b", "keeper123", ROLE_KEEPER, "WH-B", None),
            ("owner_a", "owner123", ROLE_OWNER, None, "OWNER-A"),
            ("owner_b", "owner123", ROLE_OWNER, None, "OWNER-B"),
        )
        if not any(item.get("username") == "sup_a" for item in accounts):
            for username, password, role, warehouse_code, owner_code in seed_accounts:
                if any(item.get("username") == username for item in accounts):
                    continue
                accounts.append(
                    Account(
                        id=_next_id("acc"),
                        username=username,
                        passwordHash=_hash_password(password),
                        role=role,
                        warehouseId=warehouse_ids.get(warehouse_code) if warehouse_code else None,
                        ownerId=owner_ids.get(owner_code) if owner_code else None,
                        createdAt=timestamp,
                    ).to_dict()
                )
            _save_list(COLLECTION_ACCOUNTS, accounts, data_dir=data_dir)

        return {
            "adminUsername": existing.get("username"),
            "adminId": existing.get("id"),
            "accounts": len(accounts),
        }


# ---------------------------------------------------------------------------
# 认证与会话
# ---------------------------------------------------------------------------


def _find_account_by_username(username: str, data_dir: Optional[str] = None) -> Optional[dict[str, Any]]:
    for item in _load_list(COLLECTION_ACCOUNTS, data_dir=data_dir):
        if item.get("username") == username:
            return item
    return None


def _find_account_by_id(account_id: str, data_dir: Optional[str] = None) -> Optional[dict[str, Any]]:
    for item in _load_list(COLLECTION_ACCOUNTS, data_dir=data_dir):
        if item.get("id") == account_id:
            return item
    return None


def create_session(
    username: str,
    password: str,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict[str, Any]:
    """使用用户名与密码登录，返回会话令牌与用户公开信息。"""
    ensure_seed_data(data_dir=data_dir)
    username = _normalize_text(username, "username")
    if not isinstance(password, str) or not password:
        raise validation_error("password 不能为空")

    account = _find_account_by_username(username, data_dir=data_dir)
    if account is None:
        raise unauthorized_error("用户名或密码错误")
    if account.get("passwordHash") != _hash_password(password):
        raise unauthorized_error("用户名或密码错误")

    token = secrets.token_hex(24)
    timestamp = _now_iso(now)
    session = Session(token=token, userId=str(account.get("id", "")), createdAt=timestamp)

    with _LOCK:
        sessions = _load_sessions(data_dir=data_dir)
        sessions[token] = session.to_dict()
        _save_sessions(sessions, data_dir=data_dir)

    public = AccountPublic(
        id=str(account.get("id", "")),
        username=str(account.get("username", "")),
        role=str(account.get("role", "")),
        warehouseId=account.get("warehouseId"),
        ownerId=account.get("ownerId"),
        createdAt=str(account.get("createdAt", "")),
    )
    return {"token": token, "user": public.to_dict()}


def authenticate(
    token: str,
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict[str, Any]:
    """校验会话令牌并返回当前用户公开信息。"""
    if not isinstance(token, str) or not token.strip():
        raise unauthorized_error("缺少会话令牌")
    token = token.strip()

    sessions = _load_sessions(data_dir=data_dir)
    session = sessions.get(token)
    if not isinstance(session, dict):
        raise unauthorized_error("会话令牌无效")

    account = _find_account_by_id(str(session.get("userId", "")), data_dir=data_dir)
    if account is None:
        raise unauthorized_error("会话令牌无效")

    public = AccountPublic(
        id=str(account.get("id", "")),
        username=str(account.get("username", "")),
        role=str(account.get("role", "")),
        warehouseId=account.get("warehouseId"),
        ownerId=account.get("ownerId"),
        createdAt=str(account.get("createdAt", "")),
    )
    return public.to_dict()


# ---------------------------------------------------------------------------
# 角色与可见性辅助
# ---------------------------------------------------------------------------


def _require_authenticated(actor: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(actor, dict) or not actor.get("id") or not actor.get("role"):
        raise unauthorized_error("未授权")
    return actor


def _require_role(actor: dict[str, Any], allowed: tuple[str, ...]) -> dict[str, Any]:
    _require_authenticated(actor)
    if actor.get("role") not in allowed:
        raise forbidden_error("无权限执行该操作")
    return actor


def _require_admin(actor: dict[str, Any]) -> dict[str, Any]:
    return _require_role(actor, (ROLE_ADMIN,))


def _is_admin(actor: dict[str, Any]) -> bool:
    return isinstance(actor, dict) and actor.get("role") == ROLE_ADMIN


def _warehouse_visible(actor: dict[str, Any], warehouse_id: Optional[str]) -> bool:
    """判断仓库对象是否对调用者可见。"""
    role = actor.get("role")
    if role == ROLE_ADMIN:
        return True
    if role == ROLE_OWNER:
        return True
    if role in (ROLE_SUPERVISOR, ROLE_KEEPER):
        return warehouse_id is not None and warehouse_id == actor.get("warehouseId")
    return False


def _owner_visible(actor: dict[str, Any], owner_id: Optional[str]) -> bool:
    """判断货主对象是否对调用者可见。"""
    role = actor.get("role")
    if role == ROLE_OWNER:
        return owner_id is not None and owner_id == actor.get("ownerId")
    if role in (ROLE_ADMIN, ROLE_SUPERVISOR, ROLE_KEEPER):
        return True
    return False


# ---------------------------------------------------------------------------
# 仓库
# ---------------------------------------------------------------------------


def list_warehouses(
    token: str,
    page: int = 1,
    page_size: int = 20,
    data_dir: Optional[str] = None,
) -> dict[str, Any]:
    """分页查询仓库列表，按角色可见性过滤。"""
    actor = authenticate(token, data_dir=data_dir)
    warehouses = _load_list(COLLECTION_WAREHOUSES, data_dir=data_dir)
    visible = [
        Warehouse.from_dict(item).to_dict()
        for item in warehouses
        if _warehouse_visible(actor, item.get("id"))
    ]
    visible.sort(key=lambda item: (item.get("createdAt") or "", item.get("id") or ""))
    return _paginate(visible, page, page_size)


def get_warehouse(
    token: str,
    warehouse_id: str,
    data_dir: Optional[str] = None,
) -> dict[str, Any]:
    """查询仓库详情，越权或不存在统一返回 404。"""
    actor = authenticate(token, data_dir=data_dir)
    warehouse_id = _normalize_text(warehouse_id, "warehouse_id")
    warehouses = _load_list(COLLECTION_WAREHOUSES, data_dir=data_dir)
    target = None
    for item in warehouses:
        if item.get("id") == warehouse_id:
            target = item
            break
    if target is None or not _warehouse_visible(actor, warehouse_id):
        raise not_found_error("仓库不存在")
    return Warehouse.from_dict(target).to_dict()


def create_warehouse(
    token: str,
    payload: dict[str, Any],
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict[str, Any]:
    """创建仓库，仅管理员可操作。"""
    actor = authenticate(token, data_dir=data_dir)
    _require_admin(actor)
    if not isinstance(payload, dict):
        raise validation_error("请求体必须为对象")

    code = _normalize_text(payload.get("code"), "code")
    name = _normalize_text(payload.get("name"), "name")
    address = _normalize_optional_text(payload.get("address"), "address")

    with _LOCK:
        warehouses = _load_list(COLLECTION_WAREHOUSES, data_dir=data_dir)
        for item in warehouses:
            if item.get("code") == code:
                raise validation_error("仓库编码已存在")
        warehouse = Warehouse(
            id=_next_id("wh"),
            code=code,
            name=name,
            address=address,
            createdAt=_now_iso(now),
        )
        warehouses.append(warehouse.to_dict())
        _save_list(COLLECTION_WAREHOUSES, warehouses, data_dir=data_dir)
    return warehouse.to_dict()


# ---------------------------------------------------------------------------
# 货主
# ---------------------------------------------------------------------------


def list_owners(
    token: str,
    page: int = 1,
    page_size: int = 20,
    data_dir: Optional[str] = None,
) -> dict[str, Any]:
    """分页查询货主列表，按角色可见性过滤。"""
    actor = authenticate(token, data_dir=data_dir)
    owners = _load_list(COLLECTION_OWNERS, data_dir=data_dir)
    visible = [
        Owner.from_dict(item).to_dict()
        for item in owners
        if _owner_visible(actor, item.get("id"))
    ]
    visible.sort(key=lambda item: (item.get("createdAt") or "", item.get("id") or ""))
    return _paginate(visible, page, page_size)


def create_owner(
    token: str,
    payload: dict[str, Any],
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict[str, Any]:
    """创建货主，仅管理员可操作。"""
    actor = authenticate(token, data_dir=data_dir)
    _require_admin(actor)
    if not isinstance(payload, dict):
        raise validation_error("请求体必须为对象")

    name = _normalize_text(payload.get("name"), "name")
    contact = _normalize_optional_text(payload.get("contact"), "contact")
    code = _normalize_optional_text(payload.get("code"), "code")

    with _LOCK:
        owners = _load_list(COLLECTION_OWNERS, data_dir=data_dir)
        if code and any(item.get("code") == code for item in owners):
            raise validation_error("货主编码已存在")
        owner = Owner(
            id=_next_id("own"),
            name=name,
            contact=contact,
            createdAt=_now_iso(now),
            code=code or "",
        )
        owners.append(owner.to_dict())
        _save_list(COLLECTION_OWNERS, owners, data_dir=data_dir)
    return owner.to_dict()


# ---------------------------------------------------------------------------
# SKU
# ---------------------------------------------------------------------------


def list_skus(
    token: str,
    page: int = 1,
    page_size: int = 20,
    data_dir: Optional[str] = None,
) -> dict[str, Any]:
    """分页查询 SKU 列表，所有已登录角色可见全部平台 SKU。"""
    authenticate(token, data_dir=data_dir)
    skus = _load_list(COLLECTION_SKUS, data_dir=data_dir)
    visible = [Sku.from_dict(item).to_dict() for item in skus]
    visible.sort(key=lambda item: (item.get("createdAt") or "", item.get("id") or ""))
    return _paginate(visible, page, page_size)


def create_sku(
    token: str,
    payload: dict[str, Any],
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict[str, Any]:
    """创建 SKU，仅管理员可操作。"""
    actor = authenticate(token, data_dir=data_dir)
    _require_admin(actor)
    if not isinstance(payload, dict):
        raise validation_error("请求体必须为对象")

    sku_code = _normalize_text(payload.get("skuCode") or payload.get("code"), "skuCode")
    name = _normalize_text(payload.get("name"), "name")
    unit = _normalize_optional_text(payload.get("unit"), "unit")
    expiry_date = _normalize_optional_text(payload.get("expiryDate"), "expiryDate")

    with _LOCK:
        skus = _load_list(COLLECTION_SKUS, data_dir=data_dir)
        for item in skus:
            if item.get("skuCode") == sku_code:
                raise validation_error("SKU 编码已存在")
        sku = Sku(
            id=_next_id("sku"),
            skuCode=sku_code,
            name=name,
            unit=unit,
            createdAt=_now_iso(now),
            expiryDate=expiry_date,
        )
        skus.append(sku.to_dict())
        _save_list(COLLECTION_SKUS, skus, data_dir=data_dir)
    return sku.to_dict()


# ---------------------------------------------------------------------------
# 账号
# ---------------------------------------------------------------------------


def list_accounts(
    token: str,
    page: int = 1,
    page_size: int = 20,
    data_dir: Optional[str] = None,
) -> dict[str, Any]:
    """分页查询账号列表，仅管理员可操作。"""
    actor = authenticate(token, data_dir=data_dir)
    _require_admin(actor)
    accounts = _load_list(COLLECTION_ACCOUNTS, data_dir=data_dir)
    visible = [
        AccountPublic(
            id=str(item.get("id", "")),
            username=str(item.get("username", "")),
            role=str(item.get("role", "")),
            warehouseId=item.get("warehouseId"),
            ownerId=item.get("ownerId"),
            createdAt=str(item.get("createdAt", "")),
        ).to_dict()
        for item in accounts
    ]
    visible.sort(key=lambda item: (item.get("createdAt") or "", item.get("id") or ""))
    return _paginate(visible, page, page_size)


def create_account(
    token: str,
    payload: dict[str, Any],
    data_dir: Optional[str] = None,
    now: Optional[str] = None,
) -> dict[str, Any]:
    """创建账号，仅管理员可操作。"""
    actor = authenticate(token, data_dir=data_dir)
    _require_admin(actor)
    if not isinstance(payload, dict):
        raise validation_error("请求体必须为对象")

    username = _normalize_text(payload.get("username"), "username")
    password = payload.get("password")
    if not isinstance(password, str) or not password:
        raise validation_error("password 不能为空")
    role = _normalize_text(payload.get("role"), "role")
    if role not in ROLES:
        raise validation_error("role 非法")

    warehouse_id = _normalize_optional_text(payload.get("warehouseId"), "warehouseId")
    owner_id = _normalize_optional_text(payload.get("ownerId"), "ownerId")

    with _LOCK:
        accounts = _load_list(COLLECTION_ACCOUNTS, data_dir=data_dir)
        for item in accounts:
            if item.get("username") == username:
                raise validation_error("用户名已存在")

        if role in (ROLE_SUPERVISOR, ROLE_KEEPER):
            if not warehouse_id:
                raise validation_error("该角色必须提供 warehouseId")
            warehouses = _load_list(COLLECTION_WAREHOUSES, data_dir=data_dir)
            if not any(item.get("id") == warehouse_id for item in warehouses):
                raise validation_error("warehouseId 关联的仓库不存在")
            owner_id = None
        elif role == ROLE_OWNER:
            if not owner_id:
                raise validation_error("该角色必须提供 ownerId")
            owners = _load_list(COLLECTION_OWNERS, data_dir=data_dir)
            if not any(item.get("id") == owner_id for item in owners):
                raise validation_error("ownerId 关联的货主不存在")
            warehouse_id = None
        else:
            warehouse_id = None
            owner_id = None

        account = Account(
            id=_next_id("acc"),
            username=username,
            passwordHash=_hash_password(password),
            role=role,
            warehouseId=warehouse_id,
            ownerId=owner_id,
            createdAt=_now_iso(now),
        )
        accounts.append(account.to_dict())
        _save_list(COLLECTION_ACCOUNTS, accounts, data_dir=data_dir)

    return AccountPublic(
        id=account.id,
        username=account.username,
        role=account.role,
        warehouseId=account.warehouseId,
        ownerId=account.ownerId,
        createdAt=account.createdAt,
    ).to_dict()
