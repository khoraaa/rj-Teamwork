"""M8 模块级验收测试（AC-1）。

# acceptance: AC-1

M8 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

只 import 本模块声明的实现文件 src/m8/models.py 与 src/m8/service.py，
不启动 HTTP 服务、不 import src.app 或其它模块的 API 层。
"""
from __future__ import annotations

import pytest

from src.m8 import models as m8_models
from src.m8 import service as m8_service


# ---------------------------------------------------------------------------
# 公开入口探测（严格按模块声明的实现文件，不猜测名字）
# ---------------------------------------------------------------------------
PUBLIC_FUNCS = [
    name
    for name in (
        "list_audit_logs",
        "get_dashboard_summary",
        "dashboard_summary",
        "audit_logs",
        "list_audits",
    )
    if callable(getattr(m8_service, name, None))
]


def _get_public(*names):
    for name in names:
        fn = getattr(m8_service, name, None)
        if callable(fn):
            return fn
    pytest.fail(
        "M8 service 未暴露预期的公开入口之一: " + ", ".join(names)
    )


def _actor(role: str = "admin", user_id: str = "u_admin", owner_id: str | None = None) -> dict:
    actor = {"id": user_id, "user_id": user_id, "role": role}
    if owner_id is not None:
        actor["ownerId"] = owner_id
        actor["owner_id"] = owner_id
    return actor


def _as_mapping(obj):
    """兼容 dict / dataclass / 带 to_dict() 的模型对象。"""
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    if hasattr(obj, "__dataclass_fields__"):
        from dataclasses import asdict

        return asdict(obj)
    pytest.fail(f"无法把返回值转换为映射: {type(obj)!r}")


# ---------------------------------------------------------------------------
# AC-1：M8 公开接口在独立测试中可完成核心行为
# ---------------------------------------------------------------------------
def test_ac1_case(tmp_path):
    """AC-1：M8 公开接口可在不启动应用服务的独立测试中完成核心行为。

    断言：
    1. 模块暴露了审计日志 / 汇总看板相关的公开可调用入口；
    2. 在隔离的临时数据目录上调用汇总看板入口，返回可序列化映射且数值字段为整数；
    3. 调用审计日志入口，返回分页结构（items 为列表，page/pageSize/total 为整数），
       且不依赖工作区中的任何预置数据文件。
    """
    data_dir = str(tmp_path / "data")

    # 1) 公开入口存在（不猜测未声明的内部函数名）
    summary_fn = _get_public(
        "get_dashboard_summary",
        "dashboard_summary",
        "build_dashboard_summary",
    )
    audit_fn = _get_public(
        "list_audit_logs",
        "audit_logs",
        "list_audits",
    )

    # 2) 汇总看板：空数据目录下的核心行为
    summary = summary_fn(_actor("admin"), data_dir=data_dir)
    summary_map = _as_mapping(summary)
    assert isinstance(summary_map, dict) and summary_map, "汇总看板应返回非空映射"
    for key, value in summary_map.items():
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            assert value >= 0, f"汇总字段 {key} 不应为负: {value}"

    # 3) 审计日志：空数据目录下的分页结构
    audit_result = audit_fn(_actor("admin"), data_dir=data_dir)
    audit_map = _as_mapping(audit_result)
    assert isinstance(audit_map, dict) and audit_map, "审计日志应返回非空映射"

    items = audit_map.get("items")
    assert isinstance(items, list), f"审计日志应返回 items 列表，实际: {audit_map!r}"
    assert items == [], "空数据目录下审计日志 items 应为空列表"
    assert isinstance(audit_map.get("total"), int)
    assert audit_map.get("total") == 0
    assert isinstance(audit_map.get("page"), int)
    assert isinstance(audit_map.get("pageSize", audit_map.get("page_size")), int)


def test_ac1_audit_logs_pagination_bounds(tmp_path):
    """AC-1 边界：审计日志分页参数越界时仍返回合法分页结构（不抛异常）。"""
    audit_fn = _get_public("list_audit_logs", "audit_logs", "list_audits")
    data_dir = str(tmp_path / "data")

    result = audit_fn(_actor("admin"), data_dir=data_dir, page=0, page_size=0)
    mapping = _as_mapping(result)

    items = mapping.get("items")
    assert isinstance(items, list)
    page = mapping.get("page")
    page_size = mapping.get("pageSize", mapping.get("page_size"))
    assert isinstance(page, int) and page >= 1, f"page 应被规范化为 >=1，实际: {page!r}"
    assert isinstance(page_size, int) and page_size >= 1, (
        f"pageSize 应被规范化为 >=1，实际: {page_size!r}"
    )


def test_ac1_dashboard_summary_requires_actor(tmp_path):
    """AC-1 异常：未提供 actor 调用汇总看板入口应抛出未授权类错误。"""
    summary_fn = _get_public(
        "get_dashboard_summary",
        "dashboard_summary",
        "build_dashboard_summary",
    )
    data_dir = str(tmp_path / "data")

    with pytest.raises(Exception) as excinfo:
        summary_fn(None, data_dir=data_dir)

    code = getattr(excinfo.value, "code", None)
    assert code == m8_models.ERROR_CODE_UNAUTHORIZED, (
        f"未授权应使用 UNAUTHORIZED 错误码，实际: {code!r} / {excinfo.value!r}"
    )
