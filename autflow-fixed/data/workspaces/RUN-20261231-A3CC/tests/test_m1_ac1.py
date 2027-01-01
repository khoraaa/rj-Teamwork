"""M1 模块（平台基础数据、账号与对象级隔离）模块级验收测试。

只使用设计文档 / 冻结契约声明的公开入口：
  - src.api.m1.handle_request(method, path, headers=None, body=None, data_dir=None, now=None)
  - src.m1.service.resolve_business_date / ensure_seed_data / create_session /
    authenticate / list_warehouses / get_warehouse / create_warehouse /
    list_owners / create_owner

不启动应用服务，不 import 其它模块的实现。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.api.m1 import handle_request
from src.m1.service import (
    authenticate,
    create_session,
    create_warehouse,
    ensure_seed_data,
    get_warehouse,
    list_owners,
    list_warehouses,
    resolve_business_date,
)

BUSINESS_DATE = "2025-03-10"


# --------------------------------------------------------------------------- #
# 通用辅助（仅做参数拼装与取值适配，不实现任何业务逻辑）
# --------------------------------------------------------------------------- #
def _mapping(obj):
    """把返回值统一成 dict 以便断言；兼容 dict / to_dict() / model_dump() / dataclass。"""
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "to_dict"):
        return obj.to_dict()
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if hasattr(obj, "dict"):
        return obj.dict()
    try:
        import dataclasses

        if dataclasses.is_dataclass(obj):
            return dataclasses.asdict(obj)
    except Exception:  # pragma: no cover
        pass
    raise AssertionError(f"无法把返回值转换为映射: {obj!r}")


def _call(method, path, headers=None, body=None, data_dir=None, now=BUSINESS_DATE):
    """调用冻结契约声明的 M1 HTTP 入口，返回 (status, body_dict)。"""
    return handle_request(
        method,
        path,
        headers=headers,
        body=body,
        data_dir=data_dir,
        now=now,
    )


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _login(username, password, data_dir):
    status, body = _call(
        "POST",
        "/api/session",
        body={"username": username, "password": password},
        data_dir=data_dir,
    )
    assert status == 200, f"登录失败: {status} {body}"
    payload = _mapping(body)
    assert isinstance(payload.get("token"), str) and payload["token"], payload
    return payload


def _seed_admin(data_dir):
    """使用设计文档声明的种子入口准备预置管理员账号，返回其用户名/密码。"""
    seeded = _mapping(ensure_seed_data(data_dir))
    accounts = seeded.get("accounts") if isinstance(seeded, dict) else None
    if isinstance(accounts, list):
        for account in accounts:
            acc = _mapping(account)
            if acc.get("role") == "admin" and acc.get("username") and acc.get("password"):
                return acc["username"], acc["password"]
    return "admin", "admin123"


@pytest.fixture()
def data_dir(tmp_path):
    """隔离的临时数据目录，避免污染工作区 data/*.json。"""
    return str(tmp_path / "m1-data")


@pytest.fixture()
def admin_token(data_dir):
    username, password = _seed_admin(data_dir)
    return _login(username, password, data_dir)["token"]


# --------------------------------------------------------------------------- #
# AC-1：M1 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）
# --------------------------------------------------------------------------- #
# acceptance: AC-1
def test_ac1_case(data_dir, admin_token):
    """M1 公开接口可在独立测试中完成登录、建仓、列表与对象级读取的核心行为。"""
    # 1) 会话：预置管理员账号登录成功，返回 token 与 user.role
    session = _login(*_seed_admin(data_dir), data_dir)
    assert session["user"]["role"] == "admin"

    # 2) 未携带令牌访问受保护列表 -> 401 UNAUTHORIZED
    status, body = _call("GET", "/api/warehouses", data_dir=data_dir)
    assert status == 401
    assert _mapping(body).get("code") == "UNAUTHORIZED"

    # 3) 管理员创建仓库 -> 201，并能在列表中读到
    status, body = _call(
        "POST",
        "/api/warehouses",
        headers=_bearer(admin_token),
        body={"code": "WH-AC1", "name": "仓库A", "address": "addr-a"},
        data_dir=data_dir,
    )
    assert status == 201, body
    created = _mapping(body)
    warehouse_id = created.get("id") or created.get("warehouseId")
    assert warehouse_id, created

    status, body = _call(
        "GET",
        "/api/warehouses",
        headers=_bearer(admin_token),
        data_dir=data_dir,
    )
    assert status == 200, body
    listing = _mapping(body)
    assert isinstance(listing.get("items"), list)
    assert listing.get("total") >= 1
    assert any(
        (_mapping(item).get("id") or _mapping(item).get("warehouseId")) == warehouse_id
        for item in listing["items"]
    )

    # 4) 按 id 读取仓库 -> 200；不存在的 id -> 404 NOT_FOUND
    status, body = _call(
        "GET",
        f"/api/warehouses/{warehouse_id}",
        headers=_bearer(admin_token),
        data_dir=data_dir,
    )
    assert status == 200, body
    assert (_mapping(body).get("id") or _mapping(body).get("warehouseId")) == warehouse_id

    status, body = _call(
        "GET",
        "/api/warehouses/not-exists-id",
        headers=_bearer(admin_token),
        data_dir=data_dir,
    )
    assert status == 404
    assert _mapping(body).get("code") == "NOT_FOUND"

    # 5) 业务时间解析：优先使用传入的 APP_NOW 语义值
    assert resolve_business_date(BUSINESS_DATE) == BUSINESS_DATE


# acceptance: AC-1
def test_ac1_service_layer_core_behavior(data_dir):
    """service 层公开函数同样可在独立测试中完成核心行为（不启动应用服务）。"""
    username, password = _seed_admin(data_dir)

    session = _mapping(create_session(username, password, data_dir=data_dir, now=BUSINESS_DATE))
    token = session["token"]
    assert isinstance(token, str) and token

    actor = _mapping(authenticate(token, data_dir=data_dir, now=BUSINESS_DATE))
    assert actor.get("role") == "admin"

    created = _mapping(
        create_warehouse(
            token,
            {"code": "WH-SVC", "name": "服务层仓库"},
            data_dir=data_dir,
            now=BUSINESS_DATE,
        )
    )
    warehouse_id = created.get("id") or created.get("warehouseId")
    assert warehouse_id, created

    fetched = _mapping(get_warehouse(token, warehouse_id, data_dir=data_dir))
    assert (fetched.get("id") or fetched.get("warehouseId")) == warehouse_id

    listed = _mapping(list_warehouses(token, page=1, page_size=100, data_dir=data_dir))
    assert isinstance(listed.get("items"), list)
    assert any(
        (_mapping(item).get("id") or _mapping(item).get("warehouseId")) == warehouse_id
        for item in listed["items"]
    )

    owners = _mapping(list_owners(token, page=1, page_size=100, data_dir=data_dir))
    assert isinstance(owners.get("items"), list)


# acceptance: AC-1
def test_ac1_health_and_persistence_is_local_json(data_dir):
    """健康探针可用，且数据落在传入的临时目录（本地 JSON 持久化，不依赖外部服务）。"""
    status, body = _call("GET", "/api/health", data_dir=data_dir)
    assert status == 200, body
    assert isinstance(_mapping(body).get("status"), str)

    _seed_admin(data_dir)
    files = [p for p in Path(data_dir).rglob("*.json")]
    assert files, f"临时数据目录下应产生本地 JSON 数据文件: {data_dir}"
    for path in files:
        json.loads(path.read_text(encoding="utf-8"))
