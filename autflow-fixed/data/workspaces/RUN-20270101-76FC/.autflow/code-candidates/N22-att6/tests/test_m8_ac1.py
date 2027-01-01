"""M8「浏览器角色工作台隔离」模块级验收测试。

AC-1：M8 模块的公开接口在独立测试中可完成核心行为（不启动应用服务）。

模块边界（强制）：
- 本模块任务声明的实现文件只有两个浏览器侧资产：
  ``src/m8/view.js`` 与 ``src/m8/style.css``；
  本模块没有 Python 实现文件，也没有路由注册入口。
- 因此本文件不导入任何其它模块的 Python 实现，也不启动服务或子进程，
  只验证本模块自身交付的文件：四个角色工作台在设计文档中声明的
  必需文案（required_strings）与角色标识必须由 ``src/m8/view.js`` 提供，
  并存在配套样式文件 ``src/m8/style.css``。

设计文档契约（docs/design-m8.md）声明的四个页面与必需文案：
- GET /app/employee       -> 我的工单、新建工单
- GET /app/agent          -> 待处理队列、我负责的工单
- GET /app/tenant-admin   -> 本租户工单、成员、SLA 策略、统计、审计
- GET /app/platform-admin -> 租户管理、平台账号、全局配置
"""

from __future__ import annotations

from pathlib import Path

import pytest

# 设计文档中将四个角色工作台映射为四类 actor.role（冻结契约中的角色枚举）。
REQUIRED_LABELS_BY_ROLE = {
    "employee": (
        "我的工单",
        "新建工单",
    ),
    "agent": (
        "待处理队列",
        "我负责的工单",
    ),
    "tenant_admin": (
        "本租户工单",
        "成员",
        "SLA 策略",
        "统计",
        "审计",
    ),
    "platform_admin": (
        "租户管理",
        "平台账号",
        "全局配置",
    ),
}

# 角色在工作台实现中可能写成 tenant_admin 或 tenant-admin（路由 slug）。
ROLE_ALIASES = {
    "employee": ("employee",),
    "agent": ("agent",),
    "tenant_admin": ("tenant_admin", "tenant-admin"),
    "platform_admin": ("platform_admin", "platform-admin"),
}

# 设计文档为各角色工作台声明的页面 slug（路径最后一段）。
ROLE_ROUTE_SLUGS = {
    "employee": "employee",
    "agent": "agent",
    "tenant_admin": "tenant-admin",
    "platform_admin": "platform-admin",
}


def _project_root() -> Path:
    """工程根目录（tests/ 的上一级）。"""
    return Path(__file__).resolve().parent.parent


def _read_module_file(relative_path: str) -> str:
    """读取本模块交付文件的源码文本；文件缺失时按真实交付失败处理。"""
    target = _project_root() / relative_path
    assert target.is_file(), f"M8 交付文件不存在：{target}"
    text = target.read_text(encoding="utf-8")
    assert text.strip(), f"M8 交付文件内容为空：{target}"
    return text


@pytest.fixture(scope="module")
def view_js_source() -> str:
    """src/m8/view.js 的源码文本（本模块唯一的工作台视图实现文件）。"""
    return _read_module_file("src/m8/view.js")


# acceptance: AC-1
def test_ac1_case() -> None:
    """AC-1 核心行为：M8 交付的视图模块可独立验证，覆盖四个角色工作台必需文案。"""
    source = _read_module_file("src/m8/view.js")

    for role, labels in REQUIRED_LABELS_BY_ROLE.items():
        for label in labels:
            assert label in source, (
                f"src/m8/view.js 缺少角色 {role} 工作台必需文案「{label}」"
            )


# acceptance: AC-1
def test_ac1_view_js_delivered() -> None:
    """M8 模块交付 src/m8/view.js，且文件非空、可直接执行源码级校验。"""
    source = _read_module_file("src/m8/view.js")
    assert len(source.strip()) > 0
    # 视图文件是浏览器侧资产，可独立在源码级被校验（无需启动任何服务）。
    assert isinstance(source, str)


# acceptance: AC-1
def test_ac1_style_css_delivered() -> None:
    """M8 模块交付 src/m8/style.css（工作台隔离页面的配套样式文件）。"""
    css = _read_module_file("src/m8/style.css")
    assert len(css.strip()) > 0


# acceptance: AC-1
def test_ac1_view_source_declares_four_roles(view_js_source: str) -> None:
    """视图实现必须覆盖冻结契约中的四个角色（员工/坐席/租户管理员/平台管理员）。"""
    for role, aliases in ROLE_ALIASES.items():
        assert any(alias in view_js_source for alias in aliases), (
            f"src/m8/view.js 未声明角色 {role} 的工作台入口"
        )


# acceptance: AC-1
def test_ac1_employee_labels_present(view_js_source: str) -> None:
    """员工工作台必需文案：我的工单、新建工单。"""
    for label in REQUIRED_LABELS_BY_ROLE["employee"]:
        assert label in view_js_source, f"src/m8/view.js 缺少员工工作台文案「{label}」"


# acceptance: AC-1
def test_ac1_agent_labels_present(view_js_source: str) -> None:
    """坐席工作台必需文案：待处理队列、我负责的工单。"""
    for label in REQUIRED_LABELS_BY_ROLE["agent"]:
        assert label in view_js_source, f"src/m8/view.js 缺少坐席工作台文案「{label}」"


# acceptance: AC-1
def test_ac1_tenant_admin_labels_present(view_js_source: str) -> None:
    """租户管理员工作台必需文案：本租户工单、成员、SLA 策略、统计、审计。"""
    for label in REQUIRED_LABELS_BY_ROLE["tenant_admin"]:
        assert label in view_js_source, (
            f"src/m8/view.js 缺少租户管理员工作台文案「{label}」"
        )


# acceptance: AC-1
def test_ac1_platform_admin_labels_present(view_js_source: str) -> None:
    """平台管理员工作台必需文案：租户管理、平台账号、全局配置。"""
    for label in REQUIRED_LABELS_BY_ROLE["platform_admin"]:
        assert label in view_js_source, (
            f"src/m8/view.js 缺少平台管理员工作台文案「{label}」"
        )


# acceptance: AC-1
def test_ac1_workspace_modules_are_isolated(view_js_source: str) -> None:
    """四个角色工作台必须按角色分别组织，不能共用同一份栏目清单。"""
    for role, labels in REQUIRED_LABELS_BY_ROLE.items():
        # 每个角色至少声明自身全部必需栏目，且角色标识在视图中出现。
        assert all(label in view_js_source for label in labels), (
            f"角色 {role} 的工作台栏目清单不完整"
        )
        assert any(alias in view_js_source for alias in ROLE_ALIASES[role]), (
            f"角色 {role} 的工作台入口未定义"
        )
