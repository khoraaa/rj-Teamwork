#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""环境自检：跑测试前先确认这台机器不会"测试明明过了却报错".

用法：
    python tools/check_env.py

检查项：
    1. 控制台编码：中文 Windows 控制台是 GBK(cp936)，脚本里 print("✓") 会抛
       UnicodeEncodeError。各测试脚本已接入 tools/_console.py 兜底；这里再验证一遍
       不设 PYTHONIOENCODING 时打印 ✓/✗ 不炸。
    2. pytest：tools/test_api.py、tools/test_engine.py、tools/test_store.py 需要。
    3. venv：tools/test_venv_env_test.py 需要（python -m venv）。
    4. node + Chrome/Edge：所有 *.e2e.js / *_e2e.js 浏览器验收需要。
    5. 多 AI 配置：data/settings.json 里至少一个端点可用（模型类测试需要）。

任何一项失败都会以非 0 退出码结束，并给出修复建议。
"""
import json
import os
import shutil
import subprocess
import sys

try:  # 中文 Windows 控制台是 GBK，print("✓") 会炸；统一兜底成替换字符
    import _console
    _console.patch()
except ImportError:  # pragma: no cover
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
FAILS = []
WARNS = []


def ok(name, detail=""):
    print("  [OK]   %s %s" % (name, ("— " + detail) if detail else ""))


def warn(name, detail, fix):
    WARNS.append((name, detail, fix))
    print("  [WARN] %s — %s" % (name, detail))
    print("         （不影响 acceptance_runner；需要时：%s）" % fix)


def bad(name, detail, fix):
    FAILS.append((name, detail, fix))
    print("  [FAIL] %s — %s" % (name, detail))
    print("         修复：%s" % fix)


def check_console():
    """模拟"图形界面/管道"下不设 PYTHONIOENCODING，验证 _console.py 兜底后 ✓ 能打印。"""
    raw = "print('\\u2713 raw')\n"
    patched = (
        "import sys\n"
        "sys.path.insert(0, 'tools')\n"
        "import _console\n"
        "_console.patch()\n"
        "print('\\u2713 patched')\n"
    )
    env = dict(os.environ)
    env.pop("PYTHONIOENCODING", None)
    try:
        r = subprocess.run([PY, "-c", patched], capture_output=True, timeout=30, cwd=ROOT, env=env)
    except Exception as exc:  # noqa: BLE001
        bad("控制台编码", "探测失败：%s" % exc, "重装 Python 3.10+")
        return
    if r.returncode != 0 or b"patched" not in r.stdout:
        bad("控制台编码", "接入 tools/_console.py 后仍无法打印 ✓（%s）"
            % r.stderr.decode("utf-8", "replace").strip()[:200],
            "确认 tools/_console.py 存在且脚本在 import sys 后立即 import _console；"
            "或先 `chcp 65001`、或设 PYTHONIOENCODING=utf-8 再跑。")
        return
    raw_r = subprocess.run([PY, "-c", raw], capture_output=True, timeout=30, cwd=ROOT, env=env)
    if raw_r.returncode != 0:
        ok("控制台编码", "裸 print(✓) 会炸（GBK 控制台），_console.py 兜底已生效——这正是别人"
           "『测试跑不通』的常见原因")
    else:
        ok("控制台编码", "可直接打印 ✓")


def check_pytest():
    try:
        import pytest  # noqa: F401
        ok("pytest", "已安装 %s" % pytest.__version__)
    except ImportError:
        warn("pytest", "未安装，test_api/test_engine/test_store 跑不了",
            "pip install pytest（本机之前就不装；这些用例不在 acceptance_runner 表里）")


def check_venv():
    try:
        r = subprocess.run([PY, "-m", "venv", "--help"], capture_output=True, timeout=60)
        if r.returncode == 0:
            ok("venv", "python -m venv 可用")
        else:
            bad("venv", "python -m venv 不可用", "安装 python3-venv / 重装完整 Python")
    except Exception as exc:  # noqa: BLE001
        bad("venv", str(exc), "重装完整 Python")


def check_node_browser():
    node = shutil.which("node")
    if node:
        try:
            v = subprocess.run(["node", "--version"], capture_output=True, timeout=30).stdout.decode().strip()
            ok("node", v)
        except Exception:  # noqa: BLE001
            bad("node", "无法执行", "重装 Node.js")
    else:
        bad("node", "不在 PATH", "安装 Node.js 并重开终端")
    candidates = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in candidates:
        if os.path.exists(c):
            ok("浏览器", c)
            return
    bad("浏览器", "未找到 Chrome/Edge", "装 Chrome 或 Edge（tools/browser_e2e.js 已支持 Edge）")


def check_ai_settings():
    env_key = os.environ.get("AUTFLOW_LLM_KEY") or os.environ.get("AUTFLOW_LLM_API_KEY")
    if env_key:
        ok("多 AI 配置", "环境变量已给端点（%s）" % (os.environ.get("AUTFLOW_LLM_URL")
                                              or os.environ.get("AUTFLOW_LLM_BASE_URL") or "?url"))
        return
    path = os.path.join(ROOT, "data", "settings.json")
    if not os.path.exists(path):
        warn("多 AI 配置", "缺 data/settings.json", "启动服务后在设置页填端点")
        return
    try:
        with open(path, encoding="utf-8") as fh:
            s = json.load(fh)
    except Exception as exc:  # noqa: BLE001
        bad("多 AI 配置", "读不了：%s" % exc, "修好 JSON 或删掉让服务重建")
        return
    eps = s.get("llm") or {}
    if isinstance(eps, dict):
        eps = eps.get("endpoints") or []
    usable = [e for e in eps if isinstance(e, dict) and (e.get("api_key") or "").strip()]
    if usable:
        ok("多 AI 配置", "%d 个可用端点（默认 %s）" % (len(usable), s.get("llm", {}).get("default_agent", "-")))
    else:
        warn("多 AI 配置", "没有填 api_key 的端点",
            "模型类测试会退回 mock；要真跑请在设置页填 base_url/api_key/model")


def main():
    print("环境自检（%s）" % ROOT)
    print("-" * 56)
    for fn in (check_console, check_pytest, check_venv, check_node_browser, check_ai_settings):
        fn()
    print("-" * 56)
    if FAILS:
        print("发现 %d 个阻断问题（会直接影响跑测试）。" % len(FAILS))
        return 1
    if WARNS:
        print("环境可用；%d 条提醒（只影响可选用例，不影响 acceptance_runner 全量跑）。" % len(WARNS))
        return 0
    print("环境正常：可以 `python -m tools.acceptance_runner` 全量跑。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

