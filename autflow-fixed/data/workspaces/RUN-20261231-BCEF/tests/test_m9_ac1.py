"""AC-1（M9 前端界面与交互规范）：学生端卡片网格集市 vs 管理员端左侧导航+表格工单。

设计契约（docs/design-m9.md）明确：本模块为纯前端界面与交互规范，
不声明任何 Python 公开 API（public_api 为空），endpoints 亦为空；
界面规范由前端页面与 tests/ui_check.py 直接验证。

因此本文件不 import 任何 src.mX 实现模块（也不 import src.app），
只按验收条款/探针声明的可执行入口运行 ``tests/ui_check.py -k ac9_1``，
并断言退出码为 0。若该验收脚本尚未交付，测试按真实失败暴露（不 skip）。
"""

from __future__ import annotations

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI_CHECK = os.path.join(ROOT, "tests", "ui_check.py")


# acceptance: AC-1
def test_ac1_case():
    """学生集市 .item-grid 网格(≥6 卡片) / 管理员 /admin/review 侧栏+表格 / 导航集合不相等。"""
    assert os.path.isfile(UI_CHECK), (
        "验收条款要求的界面检查脚本不存在: %s（工作区根目录: %s）" % (UI_CHECK, ROOT)
    )

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", UI_CHECK, "-k", "ac9_1", "--maxfail=1"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    assert proc.returncode == 0, (
        "tests/ui_check.py -k ac9_1 退出码应为 0，实际 %r\n--- 输出 ---\n%s"
        % (proc.returncode, proc.stdout)
    )
