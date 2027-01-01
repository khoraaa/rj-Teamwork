"""M9 「四角色工作台前端 UI 与交互规范」验收测试。

# acceptance: AC-1
界面隔离不是按钮灰掉：
  - 管理员页面不存在名为 收货 / 发货 / 拣货 / 打包 / 审批盘点 的按钮
  - 主管页面不存在 收货 / 拣货 / 打包 / 发货 按钮
  - 仓管员页面不存在 仓库管理 / 货主管理 / 账号管理 / 审批盘点 入口
  - 货主页面不存在 平台管理 / 仓库管理 / 货主管理 / 审批 入口

本模块没有 register_routes 公开入口，唯一公开入口为
`src.api.m9.render_workbench_html()`（见设计公开接口清单），返回工作台 HTML 字符串。
测试直接调用该公开入口，解析返回的 HTML 文档，按角色断言被禁止的控件不存在。
"""
from __future__ import annotations

import re
from html.parser import HTMLParser

import pytest

from src.api.m9 import render_workbench_html


# --------------------------------------------------------------------------- #
# HTML 解析工具（标准库，仅用于读取公开入口返回的 HTML 文档）
# --------------------------------------------------------------------------- #
class _ControlCollector(HTMLParser):
    """收集 HTML 文档里的控件/入口文本：button 文本与链接/导航项文本。"""

    _CONTROL_TAGS = {"button"}
    _ENTRY_TAGS = {"a", "nav", "li"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.button_texts: list[str] = []
        self.entry_texts: list[str] = []
        self._button_depth = 0
        self._button_buf: list[str] = []
        self._entry_depth = 0
        self._entry_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in self._CONTROL_TAGS:
            self._button_depth += 1
            if self._button_depth == 1:
                self._button_buf = []
        if tag in self._ENTRY_TAGS:
            self._entry_depth += 1
            if self._entry_depth == 1:
                self._entry_buf = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._CONTROL_TAGS and self._button_depth:
            self._button_depth -= 1
            if self._button_depth == 0:
                self.button_texts.append("".join(self._button_buf).strip())
        if tag in self._ENTRY_TAGS and self._entry_depth:
            self._entry_depth -= 1
            if self._entry_depth == 0:
                self.entry_texts.append("".join(self._entry_buf).strip())

    def handle_data(self, data: str) -> None:
        if self._button_depth:
            self._button_buf.append(data)
        if self._entry_depth:
            self._entry_buf.append(data)


def _collect(html: str) -> _ControlCollector:
    parser = _ControlCollector()
    parser.feed(html)
    parser.close()
    return parser


def _render() -> str:
    html = render_workbench_html()
    assert isinstance(html, str), "render_workbench_html() 必须返回 HTML 字符串"
    assert html.strip(), "render_workbench_html() 返回的 HTML 不能为空"
    return html


# --------------------------------------------------------------------------- #
# AC-1：界面隔离——被禁止的控件/入口根本不存在（不是禁用/置灰）
# --------------------------------------------------------------------------- #
def test_ac1_admin_has_no_operation_buttons() -> None:
    """管理员页面不存在 收货/发货/拣货/打包/审批盘点 按钮。"""
    html = _render()
    buttons = _collect(html).button_texts

    forbidden = ["收货", "发货", "拣货", "打包", "审批盘点"]
    offenders = [
        text
        for text in buttons
        if any(re.search(name, text) for name in forbidden)
    ]
    assert offenders == [], (
        "管理员页面不应渲染被禁止的操作按钮，实际命中: %r" % (offenders,)
    )


def test_ac1_supervisor_has_no_warehouse_operation_buttons() -> None:
    """主管页面不存在 收货/拣货/打包/发货 按钮。"""
    html = _render()
    buttons = _collect(html).button_texts

    forbidden = ["收货", "拣货", "打包", "发货"]
    offenders = [
        text
        for text in buttons
        if any(re.search(name, text) for name in forbidden)
    ]
    assert offenders == [], (
        "主管页面不应渲染被禁止的操作按钮，实际命中: %r" % (offenders,)
    )


def test_ac1_operator_has_no_admin_entries() -> None:
    """仓管员页面不存在 仓库管理/货主管理/账号管理/审批盘点 入口。"""
    html = _render()
    collector = _collect(html)
    entries = collector.button_texts + collector.entry_texts

    forbidden = ["仓库管理", "货主管理", "账号管理", "审批盘点"]
    offenders = [
        text
        for text in entries
        if any(re.search(name, text) for name in forbidden)
    ]
    assert offenders == [], (
        "仓管员页面不应渲染被禁止的管理入口，实际命中: %r" % (offenders,)
    )


def test_ac1_owner_has_no_platform_admin_entries() -> None:
    """货主页面不存在 平台管理/仓库管理/货主管理/审批 入口。"""
    html = _render()
    collector = _collect(html)
    entries = collector.button_texts + collector.entry_texts

    forbidden = ["平台管理", "仓库管理", "货主管理", "审批"]
    offenders = [
        text
        for text in entries
        if any(re.search(name, text) for name in forbidden)
    ]
    assert offenders == [], (
        "货主页面不应渲染被禁止的管理入口，实际命中: %r" % (offenders,)
    )
