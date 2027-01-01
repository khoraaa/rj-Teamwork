"""M9 「四角色工作台前端 UI 与交互规范」验收测试 —— AC-2。

# acceptance: AC-2
桌面端 1280×800 下页面无横向滚动，所有关键页面有可见 h1、筛选栏或队列切换、
主操作按钮；不出现 alert 对话框。

本模块没有 register_routes 公开入口，唯一公开入口为
`src.api.m9.render_workbench_html()`（见设计公开接口清单），返回工作台 HTML 字符串。
测试直接调用该公开入口，解析返回的 HTML 文档，断言关键页面骨架满足 AC-2，
并断言工作台前端源码不使用浏览器 alert/confirm/prompt 承载业务反馈。
"""
from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

from src.api.m9 import render_workbench_html


# --------------------------------------------------------------------------- #
# HTML 解析工具（标准库，仅用于读取公开入口返回的 HTML 文档）
# --------------------------------------------------------------------------- #
class _WorkspaceCollector(HTMLParser):
    """收集 h1 文本、按钮文本、表单/筛选区域文本以及页面可见文本。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h1_texts: list[str] = []
        self.button_texts: list[str] = []
        self.form_texts: list[str] = []
        self.visible_text: list[str] = []
        self._h1_depth = 0
        self._h1_buf: list[str] = []
        self._button_depth = 0
        self._button_buf: list[str] = []
        self._form_depth = 0
        self._form_buf: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._skip_depth += 1
        if tag == "h1":
            self._h1_depth += 1
            if self._h1_depth == 1:
                self._h1_buf = []
        if tag == "button":
            self._button_depth += 1
            if self._button_depth == 1:
                self._button_buf = []
        if tag == "form":
            self._form_depth += 1
            if self._form_depth == 1:
                self._form_buf = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style"} and self._skip_depth:
            self._skip_depth -= 1
        if tag == "h1" and self._h1_depth:
            self._h1_depth -= 1
            if self._h1_depth == 0:
                self.h1_texts.append("".join(self._h1_buf).strip())
        if tag == "button" and self._button_depth:
            self._button_depth -= 1
            if self._button_depth == 0:
                self.button_texts.append("".join(self._button_buf).strip())
        if tag == "form" and self._form_depth:
            self._form_depth -= 1
            if self._form_depth == 0:
                self.form_texts.append("".join(self._form_buf).strip())

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        self.visible_text.append(data)
        if self._h1_depth:
            self._h1_buf.append(data)
        if self._button_depth:
            self._button_buf.append(data)
        if self._form_depth:
            self._form_buf.append(data)


def _collect(html: str) -> _WorkspaceCollector:
    parser = _WorkspaceCollector()
    parser.feed(html)
    parser.close()
    return parser


def _render() -> str:
    html = render_workbench_html()
    assert isinstance(html, str), "render_workbench_html() 必须返回 HTML 字符串"
    assert html.strip(), "render_workbench_html() 返回的 HTML 不能为空"
    return html


def _page_text(collector: _WorkspaceCollector) -> str:
    return "".join(collector.visible_text)


# --------------------------------------------------------------------------- #
# AC-2：桌面端 1280×800 关键页面骨架 + 不出现 alert 对话框
# --------------------------------------------------------------------------- #
def test_ac2_key_pages_have_visible_h1() -> None:
    """所有关键页面都存在可见且非空的 h1。"""
    html = _render()
    collector = _collect(html)

    assert collector.h1_texts, "工作台页面必须渲染 h1 标题"
    assert all(text for text in collector.h1_texts), (
        "h1 文本不能为空，实际: %r" % (collector.h1_texts,)
    )


def test_ac2_key_pages_have_filter_bar_or_queue_switch() -> None:
    """关键页面存在文本含“筛选”的表单或队列切换区域。"""
    html = _render()
    collector = _collect(html)
    text = _page_text(collector)

    has_filter_form = any("筛选" in form for form in collector.form_texts)
    has_filter_text = "筛选" in text
    has_queue_switch = any(
        title in text
        for title in ("待收货/待上架", "待拣货", "待打包", "待发货", "盘点录入")
    )
    assert has_filter_form or has_filter_text or has_queue_switch, (
        "关键页面必须存在文本“筛选”的筛选栏或队列切换区域"
    )


def test_ac2_key_pages_have_primary_action_button() -> None:
    """关键页面存在主操作按钮。"""
    html = _render()
    collector = _collect(html)

    assert any(text for text in collector.button_texts), (
        "关键页面必须渲染非空主操作按钮，实际按钮: %r" % (collector.button_texts,)
    )


def test_ac2_no_browser_alert_dialog_in_view_source() -> None:
    """前端不得使用浏览器 alert/confirm/prompt 承载业务反馈。"""
    html = _render()
    banned = re.findall(r"\b(?:window\s*\.\s*)?(alert|confirm|prompt)\s*\(", html)
    assert banned == [], (
        "工作台前端不得使用浏览器 alert/confirm/prompt，实际命中: %r" % (banned,)
    )


def test_ac2_desktop_viewport_meta_and_no_horizontal_overflow_rules() -> None:
    """1280×800 桌面端：页面声明 viewport 且样式不含固定超宽导致横向滚动。"""
    html = _render()
    assert re.search(r'<meta[^>]+name=["\']viewport["\']', html, re.I), (
        "工作台页面必须声明 viewport meta 以支持 1280×800 桌面端"
    )
    wide_fixed = re.findall(r"min-width\s*:\s*(\d{4,})px", html)
    offenders = [w for w in wide_fixed if int(w) > 1280]
    assert offenders == [], (
        "页面样式不应声明超过 1280px 的固定最小宽度，实际: %r" % (offenders,)
    )
