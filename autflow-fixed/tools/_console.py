# -*- coding: utf-8 -*-
"""控制台输出兜底：让测试脚本在中文 Windows（GBK 代码页）下不再崩在最后一行。

问题：`cmd.exe` 里的 Python stdout 默认是 cp936，而各测试脚本会打印 ✓ / ✗ / ⚠
这类 GBK 编不出来的字符，于是**测试本身全过了**，却在打印结果时抛
`UnicodeEncodeError: 'gbk' codec can't encode character '\\u2713'`，
看起来就像"测试跑不通"。

做法：保留控制台原有编码（不改成 UTF-8，免得整个中文输出变成乱码），
只把错误策略改成 replace —— 编不出来的字符退化成 `?`，其余正常显示。

用法（放在文件顶部、`import sys` 之后）：

    import _console  # noqa: F401  控制台编码兜底

也可以显式调用 `_console.patch()`。
"""
import sys


def patch():
    """把 stdout/stderr 的错误策略改成 replace，失败时静默跳过。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            # 被重定向成管道/文件、或 Python < 3.7 时没有 reconfigure，保持原样
            pass


patch()
