"""AC-3（M9 前端界面与交互规范）：倒计时实时刷新、延时标记与被超越非模态提示。

设计契约（docs/design-m9.md）明确：本模块为纯前端界面与交互规范，
不声明任何 Python 公开 API（public_api 为空），endpoints 亦为空；
界面规范由前端页面与 tests/ui_check.py 直接验证。

因此本文件不 import 任何 src.mX 实现模块（也不 import src.app），
只按验收条款/探针声明的可执行入口运行 ``tests/ui_check.py -k ac9_4``，
并断言退出码为 0。若该验收脚本尚未交付，测试按真实失败暴露（不 skip）。
"""

from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI_CHECK = os.path.join(ROOT, "tests", "ui_check.py")


# acceptance: AC-3
def test_ac3_case():
    """倒计时按 APP_NOW 与 endTime 差值每秒递减；extended 触发“刚刚延时”；被超越出现 .outbid-toast 非模态提示。"""
    assert os.path.isfile(UI_CHECK), (
        "验收条款要求的界面检查脚本不存在: %s（工作区根目录: %s）" % (UI_CHECK, ROOT)
    )

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", UI_CHECK, "-k", "ac9_4", "--maxfail=1"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    assert proc.returncode == 0, (
        "tests/ui_check.py -k ac9_4 退出码应为 0，实际 %r\n--- 输出 ---\n%s"
        % (proc.returncode, proc.stdout)
    )
