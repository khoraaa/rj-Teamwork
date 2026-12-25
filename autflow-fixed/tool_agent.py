"""真实执行器：让模型在**受限工作区**里写代码、读文件、跑命令。

这不是"让模型输出一段 JSON 就当完成"，而是：
  1. 每次运行有一个独立工作区目录（`<数据目录>/runs/<run_id>/workspace`）；
  2. 模型通过工具调用真的落盘、真的跑测试命令；
  3. 所有路径都做越界检查，命令有白名单、超时、输出截断，环境变量不泄露密钥；
  4. 结束时按工作区实际内容统计产物（文件、行数、sha256、测试结果），而不是模型自报。

本地模拟模式（mode=mock）完全不碰这里，保证无密钥时全流程与旧版一致。
"""
import ast
import hashlib
import inspect
import json
import os
import re
import importlib.util
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

try:
    import contract as _contract_mod
except Exception:  # pragma: no cover
    _contract_mod = None

# 直接指向当前解释器：Windows 上 `python` 常被 Store 别名挡住（exit 9009）
PYTHON = ('"%s"' % sys.executable) if " " in sys.executable else sys.executable

MAX_FILE_BYTES = 400 * 1024
MAX_RUN_BYTES = 24 * 1024 * 1024
MAX_OUTPUT = 8000
# 工具编码阶段的单轮输出预算上限。模型在写多份/较长文件时可能先触发
# max_tokens 截断；之前上限固定在 16384，而设置里的 max_tokens 也常是
# 16384，导致截断后预算没有继续上调的空间。给一个更高的上限，让“长度截断
# 自动扩额”能真正生效；多文件仍要求每轮只写一个文件，避免一次塞满输出。
MAX_AGENT_OUTPUT_TOKENS = 32768


_CONTROL_TAG_RE = re.compile(
    r"</?(?:final_answer|final|parameter|function|tool_call|invoke)"
    r"(?:\s[^<>]*)?>", re.I)


def _strip_control_tags(text):
    """剥离模型写进文件正文的 DSML/工具调用控制标签。

    ToolAgent 走的是 write_file 参数落盘，不经过 _generate_step_code 的清洗；
    </final>、<parameter> 这类漏出的标签会直接写进源码，随后语法门连续报
    “第 N 行 invalid syntax”，并且重试时把同一段脏正文再送一遍。
    """
    if not isinstance(text, str):
        return text
    out = []
    for line in text.splitlines():
        if "\uff5cDSML\uff5c" in line or "\uff5cend▁of▁sentence\uff5c" in line:
            continue
        cleaned = _CONTROL_TAG_RE.sub("", line)
        if line.strip() and not cleaned.strip():
            continue
        out.append(cleaned)
    # Keep the file's trailing newline: splitlines()/join() silently removes it,
    # which makes a later edit_file with an old_text ending in "\n" fail.
    suffix = "\n" if text.endswith("\n") else ""
    return "\n".join(out) + suffix


def _test_source_path(path):
    """测试生成阶段允许先写测试骨架，最终由 test_unit 统一验收。"""
    norm = str(path or "").replace("\\", "/").strip("/").lower()
    base = norm.rsplit("/", 1)[-1]
    return (norm.startswith("tests/") or "/tests/" in "/" + norm
            or base.startswith("test_") or base.endswith("_test.py"))


def code_artifact_error(path, content, allow_placeholder=False):
    """返回 Python 产物的问题描述；合法时返回 None。

    只拦截“写入了文件但没有任何实现”的空壳：空内容、语法错误、只有
    文档字符串/注释，或只有 pass/.../NotImplementedError 这类占位语句。
    allow_placeholder=True 时仅放行无实现骨架（语法仍必须正确），供测试
    生成先搭结构再填充用例；最终交付由 test_unit 的测试文件验收把关。
    """
    norm = str(path or "").replace("\\", "/").strip()
    if not norm.lower().endswith(".py"):
        return None
    name = norm.rsplit("/", 1)[-1].lower()
    if name == "__init__.py":
        return None
    text = str(content or "")
    if not text.strip():
        return "文件内容为空"
    try:
        tree = ast.parse(text)
    except SyntaxError as exc:
        return "Python 语法错误：%s" % (exc.msg or exc)
    # ast.parse 不检查 from __future__ 的位置（会等到 compile/运行才报错）；
    # 产物必须能被真正编译执行，否则测试收集阶段就会卡死。
    try:
        compile(text, name, "exec")
    except SyntaxError as exc:
        return "Python 编译错误：%s（第 %s 行）" % (exc.msg or exc, exc.lineno or "?")
    # 产品代码（src/app）不得导入 tests.*，否则测试收集时会被测试模块的导入
    # 循环/语法问题污染，业务模块也失去独立性。
    if not norm.startswith("tests/"):
        for node in ast.walk(tree):
            modules = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            for module in modules:
                if module.split(".", 1)[0] == "tests":
                    return ("产品代码不得导入测试模块 tests.*（%s）；"
                            "测试应由测试节点独立编写" % module)
    if allow_placeholder:
        return None
    substantive = False
    stack = list(tree.body)
    while stack:
        node = stack.pop(0)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                and isinstance(node.value.value, str):
            continue  # 文档字符串不算实现
        if isinstance(node, ast.Pass):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) \
                and node.value.value is Ellipsis:
            continue
        if isinstance(node, ast.Raise) and (
                (isinstance(node.exc, ast.Name)
                 and node.exc.id == "NotImplementedError")
                or (isinstance(node.exc, ast.Call)
                    and isinstance(node.exc.func, ast.Name)
                    and node.exc.func.id == "NotImplementedError")):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Name):
            continue  # 只有裸变量名的表达式（x / awaiting）不是实现
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            stack = list(node.body) + stack
            continue
        if isinstance(node, ast.ClassDef):
            if node.bases or node.decorator_list:
                substantive = True
                break
            stack = list(node.body) + stack
            continue
        substantive = True
        break
    if not substantive:
        return "只有占位内容（注释/文档字符串/pass），没有实现代码"
    return None


def _public_python_symbols(source):
    """提取 Python 模块顶层公开函数/类/常量名，用于返工时保护已发布接口。"""
    try:
        tree = ast.parse(str(source or ""))
    except SyntaxError:
        return set()
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
            for target in targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    names.add(target.id)
    return names


# 允许执行的命令首词（只放开发/测试常用工具，运维类命令一律不给）
ALLOWED_PROGRAMS = {
    "python", "python3", "py", "pip", "pytest", "node", "npm", "npx", "tsc",
    "eslint", "jest", "vitest", "vite", "go", "cargo", "rustc", "mvn", "java",
    "javac", "dotnet", "make", "cmake", "gcc", "g++", "git", "echo", "dir", "type",
}
SHELL_META = ("&&", "||", "|", ";", ">", "<", "`", "$(", "${", "\n", "\r")


def _split_command_chain(cmd, sep=";"):
    """按顶层分号拆命令链（引号内的分号不拆）；引号不配对返回 None。"""
    parts, buf, quote = [], [], None
    for ch in cmd:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == sep:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts if quote is None else None


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _kill_process_tree(proc):
    """杀掉整棵进程树：Windows 用 taskkill /T，POSIX 用进程组。

    shell=True 时 proc 是 cmd.exe，pytest 是它的孙进程；只 proc.kill() 会留下
    在后台空转的 pytest，所以必须按树杀。
    """
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


class Workspace:
    """一次运行的隔离工作区：所有读写都限制在 root 之内。"""

    def __init__(self, root):
        self.root = os.path.abspath(root)
        self.created = time.time()

    def ensure(self):
        os.makedirs(self.root, exist_ok=True)
        return self

    # ---------------- 路径安全 ----------------
    def safe_path(self, rel):
        if not isinstance(rel, str) or not rel.strip():
            raise ValueError("路径不能为空")
        rel = rel.strip().replace("\\", "/")
        if "\x00" in rel:
            raise ValueError("路径含非法字符")
        if re.match(r"^[a-zA-Z]:", rel) or rel.startswith("/"):
            raise ValueError("只接受工作区内的相对路径：%s" % rel)
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError("不允许跳出工作区：%s" % rel)
        if parts and parts[0] == ".git":
            raise ValueError("不允许直接改 .git")
        target = os.path.abspath(os.path.join(self.root, *parts))
        if target != self.root and not target.startswith(self.root + os.sep):
            raise ValueError("越界路径：%s" % rel)
        return target, "/".join(parts)

    # ---------------- 文件操作 ----------------
    def write(self, rel, content):
        target, norm = self.safe_path(rel)
        data = (content or "").encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("单文件超过 %dKB 上限" % (MAX_FILE_BYTES // 1024))
        if self.total_bytes() + len(data) > MAX_RUN_BYTES:
            raise ValueError("本次运行写入总量超过 %dMB 上限" % (MAX_RUN_BYTES // 1024 // 1024))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as f:
            f.write(data)
        return {"path": norm, "bytes": len(data), "sha256": sha256_bytes(data)[:12]}

    def read(self, rel, limit=MAX_FILE_BYTES):
        target, norm = self.safe_path(rel)
        with open(target, "rb") as f:
            data = f.read(limit + 1)
        return {"path": norm, "content": data[:limit].decode("utf-8", "replace"),
                "truncated": len(data) > limit}

    def list(self, base="", depth=2):
        target, norm = self.safe_path(base or ".")
        out = []
        if not os.path.isdir(target):
            return out
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", "node_modules", ".venv", ".autflow")]
            rel_dir = os.path.relpath(dirpath, self.root).replace("\\", "/")
            if rel_dir.count("/") >= depth:
                dirnames[:] = []
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                rel_file = os.path.relpath(full, self.root).replace("\\", "/")
                try:
                    size = os.path.getsize(full)
                except OSError:
                    continue
                out.append({"path": rel_file, "bytes": size})
        return out[:400]

    def total_bytes(self):
        total = 0
        for item in self.list("", depth=8):
            total += item["bytes"]
        return total

    def snapshot(self):
        """{path: {bytes, sha256}}，用于算出"这次真正改了哪些文件"。

        不能用 list()（它截断到 400 条）。工作区文件超过 400 个时，
        排在后面的目标文件会被漏掉，导致真实改动被误判成“没写任何文件”。
        """
        snap = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames
                           if d not in (".git", "__pycache__", "node_modules", ".venv")]
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.root).replace("\\", "/")
                try:
                    with open(full, "rb") as f:
                        snap[rel] = {"bytes": os.path.getsize(full),
                                     "sha256": sha256_bytes(f.read())[:16]}
                except OSError:
                    continue
        return snap

    # ---------------- 命令执行 ----------------
    def run(self, command, timeout=120):
        cmd = (command or "").strip()
        if not cmd:
            raise ValueError("命令为空")
        # 测试/实现 Agent 常用 `python -c "..."` 在隔离目录里构造夹具并调用
        # 一个公开入口；带 JSON 的语句很容易超过 400 字符。这里是“命令长度”
        # 护栏而不是安全边界（安全仍由白名单决定），留足正常调试空间。
        if len(cmd) > 2000:
            raise ValueError("命令过长")
        # 允许用顶层 ";" 串联多条白名单命令（逐条校验后顺序执行，遇失败即停）；
        # 其余 shell 连接符（&&、||、|、重定向等）仍然禁止。
        if ";" in cmd:
            parts = _split_command_chain(cmd, ";")
            if parts is None:
                raise ValueError("命令的引号不配对，无法按 ; 拆分命令")
            parts = [part.strip() for part in parts if part.strip()]
            if len(parts) > 1:
                results = []
                for part in parts:
                    res = self.run(part, timeout=timeout)
                    results.append((part, res))
                    if not res.get("ok") or res.get("timeout"):
                        break
                last = results[-1][1]
                merged = "\n\n".join(
                    "$ %s\n%s" % (part, res.get("output") or "")
                    for part, res in results
                )
                return {
                    "ok": all(res.get("ok") for _, res in results),
                    "code": last.get("code", 0 if last.get("ok") else 1),
                    "ms": sum(int(res.get("ms") or 0) for _, res in results),
                    "output": merged[-MAX_OUTPUT:],
                    "timeout": any(res.get("timeout") for _, res in results),
                    "chained": len(results),
                }
        for meta in SHELL_META:
            if meta == ";":
                # 顶层 ";" 已在上面按命令链拆开；这里还能出现的 ";" 位于引号内
                # （如 python -c "import a; ..."），交给子进程原样处理。
                continue
            if meta in cmd:
                raise ValueError("命令里不允许出现 shell 连接符（%s），一次只跑一条" % meta)
        argv = shlex.split(cmd, posix=False)
        if not argv:
            raise ValueError("命令为空")
        prog = os.path.basename(argv[0]).strip('"\'').lower()
        prog = re.sub(r"\.(exe|cmd|bat)$", "", prog)
        python_versioned = re.fullmatch(r"python\d+(?:\.\d+)?", prog) is not None
        if prog not in ALLOWED_PROGRAMS and not python_versioned:
            raise ValueError("命令 %r 不在白名单内（可用：%s）"
                             % (prog, "、".join(sorted(ALLOWED_PROGRAMS))[:200]))
        # 环境变量：放行常规变量（缺 SystemDrive/ProgramData 这类变量会让被测程序
        # 生成 "%SystemDrive%\..." 这种字面量目录），但绝不把密钥传给被测程序
        secret_re = re.compile(r"(?i)(api[_-]?key|token|secret|password|passwd|"
                               r"credential|authorization)")
        env = {k: v for k, v in os.environ.items()
               if not secret_re.search(k) and not k.upper().startswith("AUTFLOW_LLM")}
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            import test_unit
            test_unit._ensure_posix_bash(env)
        except Exception:
            pass
        # 模型自己的 pip/pytest 也要落在工作区 .venv 里，和测试执行用同一个解释器。
        if prog in ("pip", "pip3", "pytest"):
            try:
                import test_unit
                test_unit.ensure_venv(self.root)
            except Exception:
                pass
        venv_root = os.path.join(self.root, ".venv")
        venv_bin = (os.path.join(venv_root, "Scripts") if os.name == "nt"
                    else os.path.join(venv_root, "bin"))
        if os.path.isdir(venv_bin):
            env["VIRTUAL_ENV"] = venv_root
            env["PATH"] = venv_bin + os.pathsep + env.get("PATH", "")
        started = time.time()
        popen_kw = {}
        if os.name == "nt":
            popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kw["start_new_session"] = True
        proc = subprocess.Popen(cmd, cwd=self.root, env=env, shell=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                **popen_kw)
        try:
            raw, _ = proc.communicate(timeout=timeout)
            code = proc.returncode
            timed_out = False
        except subprocess.TimeoutExpired:
            # 只杀 shell 进程不够：pytest / python 是孙进程，必须按进程树整棵杀掉，
            # 否则死循环用例会一直占着 CPU 和端口。
            _kill_process_tree(proc)
            try:
                raw, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                raw = b""
            code = -9
            timed_out = True
        out = (raw or b"").decode("utf-8", "replace")
        return {"ok": code == 0, "code": code,
                "ms": int((time.time() - started) * 1000),
                "output": out[-MAX_OUTPUT:], "timeout": timed_out}


# --------------------------------------------------------------------------
# 测试结果解析：不同语言的测试框架，输出格式各异，但都只需要 passed/total
# --------------------------------------------------------------------------
def parse_test_output(text):
    text = text or ""
    passed = total = 0
    found = False
    # pytest 的汇总行可能同时含 passed / failed / errors（例如
    # "48 passed, 19 errors in 1.53s"）：原先只认 passed+failed，会把
    # 收集/夹具错误误判成“48/48 全过”，界面显示通过但退出码为 1。
    # 先按汇总行统一收集三类计数，避免 errors 被静默丢掉。
    if not found:
        for line in reversed(text.splitlines()):
            if " in " not in line:
                continue
            if not re.search(r"\d+ (?:passed|failed|errors?)\b", line):
                continue
            counts = {}
            for num, kind in re.findall(r"(\d+) (passed|failed|errors?)\b", line):
                key = "errors" if kind.startswith("error") else kind
                counts[key] = counts.get(key, 0) + int(num)
            if counts:
                passed = counts.get("passed", 0)
                total = passed + counts.get("failed", 0) + counts.get("errors", 0)
                found = True
                break
    m = re.search(r"(\d+) passed[^\d]*(\d+) failed", text)
    if not found and m:
        passed, failed = int(m.group(1)), int(m.group(2))
        total = passed + failed
        found = True
    if not found:
        m = re.search(r"(\d+) failed[^\d]*(\d+) passed", text)
        if m:
            failed, passed = int(m.group(1)), int(m.group(2))
            total = passed + failed
            found = True
    # pytest 全部失败时摘要只有 "N failed"，仍属于明确的用例失败。
    if not found:
        m = re.search(r"(\d+) failed(?:\s|,|$)", text)
        if m:
            passed, total = 0, int(m.group(1))
            found = True
    # 只有 errors（收集/夹具错误）时也必须识别成失败，不能落到后面的
    # “N passed”兜底分支或返回 found=False。
    if not found:
        m = re.search(r"(\d+) errors?(?:\s|,|$)", text)
        if m:
            passed, total = 0, int(m.group(1))
            found = True
    if not found:
        m = re.search(r"(\d+) passed", text)
        if m:
            passed = total = int(m.group(1))
            found = True
    if not found:
        m = re.search(r"Tests:\s*(?:(\d+) failed,\s*)?(\d+) passed,\s*(\d+) total", text)
        if m:
            passed, total = int(m.group(2)), int(m.group(3))
            found = True
    if not found:
        m = re.search(r"Ran (\d+) tests?", text)      # 标准库 unittest
        if m:
            total = int(m.group(1))
            passed = total
            fail = re.search(r"FAILED \(([^)]*)\)", text)
            if fail:
                bad = sum(int(x) for x in re.findall(r"(?:failures|errors)=(\d+)",
                                                     fail.group(1)))
                passed = max(0, total - bad)
            found = True
    if not found:
        # Node 20/22 的 TAP reporter 输出 ``# pass 1``；Node 24 默认
        # spec reporter 输出 ``ℹ pass 1``。两者都要识别，避免测试通过
        # 但结构化结果仍被记录成 0/0。
        m = re.search(r"(?:#|ℹ)\s+pass\s+(\d+)", text)
        if m:
            passed = int(m.group(1))
            m2 = re.search(r"(?:#|ℹ)\s+fail\s+(\d+)", text)
            total = passed + (int(m2.group(1)) if m2 else 0)
            found = True
    if not found:
        m = re.search(r"(\d+)\s+passing", text)
        if m:
            passed = int(m.group(1))
            m2 = re.search(r"(\d+)\s+failing", text)
            total = passed + (int(m2.group(1)) if m2 else 0)
            found = True
    return {"passed": passed, "total": total, "found": found}


def has_pytest():
    try:
        return importlib.util.find_spec("pytest") is not None
    except Exception:
        return False


PYTEST_CMD = PYTHON + " -m pytest -q"
# 没装 pytest 时退回标准库 unittest：宁可少个框架，也不能让"测试阶段"跑不起来
UNITTEST_CMD = PYTHON + " -m unittest discover -s tests"

_VENV_PYTEST_CACHE = {}


def _workspace_venv_python(ws):
    """返回工作区 .venv 的解释器路径；不存在返回空串。"""
    root = getattr(ws, "root", "") or ""
    if not root:
        return ""
    candidates = (
        [os.path.join(root, ".venv", "Scripts", "python.exe"),
         os.path.join(root, ".venv", "Scripts", "python")]
        if os.name == "nt" else
        [os.path.join(root, ".venv", "bin", "python"),
         os.path.join(root, ".venv", "bin", "python3")]
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    return ""


def _venv_has_pytest(python):
    """探测工作区 .venv 是否装了 pytest（按解释器路径缓存）。"""
    if not python:
        return False
    if python in _VENV_PYTEST_CACHE:
        return _VENV_PYTEST_CACHE[python]
    ok = False
    try:
        proc = subprocess.run(
            [python, "-c",
             "import importlib.util,sys;sys.exit(0 if importlib.util.find_spec('pytest') else 1)"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        ok = proc.returncode == 0
    except Exception:
        ok = False
    _VENV_PYTEST_CACHE[python] = ok
    return ok


def _quote_exe(path):
    return ('"%s"' % path) if " " in path else path


def _pytest_targets(cmd):
    """pytest 命令的显式测试目标（文件/目录）；整仓运行返回空元组。"""
    low = str(cmd or "").strip().lower()
    m = re.search(r"\bpytest\b(.*)$", low)
    if not m:
        return None
    return tuple(tok for tok in m.group(1).split() if not tok.startswith("-"))


def same_test_command(executed, detected):
    """判断模型已跑过的测试命令是否等价于要复用的测试命令。"""
    a = " ".join(str(executed or "").strip().split())
    b = " ".join(str(detected or "").strip().split())
    if not a or not b:
        return False
    if a == b:
        return True
    al, bl = a.lower(), b.lower()
    if "--collect-only" in al or "--collect-only" in bl or re.search(r"\bpytest\b[^\n]*\s--co(\s|$)", al) or re.search(r"\bpytest\b[^\n]*\s--co(\s|$)", bl):
        # 只收集用例不代表运行过测试，不能作为通过证据。
        return False
    if al.startswith("npm test") and bl.startswith("npm test"):
        return True
    ta, tb = _pytest_targets(a), _pytest_targets(b)
    if ta is not None and tb is not None:
        return ta == tb
    return False


def detect_test_command(ws):
    """按实际测试文件推断运行器；混合工作区优先执行显式 Node 测试文件。

    不能仅因存在 tests/ 就选 pytest：纯前端项目也会有 tests/，而其中
    test_*.py 可能是其他任务生成的后端测试。对 Node 测试使用明确文件列表，
    避免 `node --test tests/` 在不同 Node 版本/平台上的目录解析差异。
    """
    # 不从 Workspace.list("") 推断测试：它为 UI 预览有 400 文件上限，
    # 混合项目的大量源码/产物可能把后面的 tests/ 文件挤掉。
    test_root, _ = ws.safe_path("tests")
    files = []
    if os.path.isdir(test_root):
        for dirpath, dirnames, filenames in os.walk(test_root):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in (".git", "__pycache__", "node_modules",
                                              ".venv", "venv"))
            for name in filenames:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, ws.root).replace("\\", "/")
                files.append(rel)
    workspace_files = [item["path"].replace("\\", "/")
                       for item in ws.list("", depth=8)]
    names = {item["path"].split("/")[-1] for item in ws.list("", depth=1)}
    names = {item["path"].split("/")[-1] for item in ws.list("", depth=1)}
    js_tests = sorted(path for path in files
                      if path.startswith("tests/")
                      and re.search(
                          r"(?:^|/)(?:test[^/]*|[^/]+\.(?:test|spec))\.(?:mjs|cjs|js)$",
                          path, re.IGNORECASE))
    if js_tests:
        quote = (lambda path: subprocess.list2cmdline([path])) if os.name == "nt" else shlex.quote
        return "node --test " + " ".join(quote(path) for path in js_tests)

    venv_py = _workspace_venv_python(ws)
    if _venv_has_pytest(venv_py):
        py_cmd = _quote_exe(venv_py) + " -m pytest -q"
    else:
        py_cmd = PYTEST_CMD if has_pytest() else UNITTEST_CMD
    if "package.json" in names:
        try:
            with open(os.path.join(ws.root, "package.json"), encoding="utf-8") as f:
                pkg = json.load(f)
            if (pkg.get("scripts") or {}).get("test"):
                return "npm test --silent"
        except Exception:
            pass
    has_python_tests = any(path.startswith("tests/") and path.endswith(".py")
                           for path in files)
    if ({"pytest.ini", "conftest.py", "pyproject.toml", "setup.cfg", "tox.ini"}
            & names or has_python_tests):
        return py_cmd
    pys = [path for path in workspace_files if path.endswith(".py")]
    if pys:
        return py_cmd
    return ""


# --------------------------------------------------------------------------
# 工具定义：OpenAI 与 Anthropic 两种协议共用一份 schema
# --------------------------------------------------------------------------
TOOLS = [
    {"name": "list_files",
     "description": "列出工作区里的文件（相对路径 + 字节数）。开始干活前先看一眼现状。",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "相对目录，默认项目根"}}, "required": []}},
    {"name": "read_file",
     "description": "读取工作区里某个文本文件的内容。",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "相对路径"}},
         "required": ["path"]}},
    {"name": "write_file",
     "description": "把完整内容写入工作区文件（覆盖写）。必须写可运行的完整代码，不要留 TODO 或省略号。"
                    "修改已有文件中的少量内容请优先用 edit_file，不要整文件重写大文件。",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "相对路径，如 src/app.py"},
         "content": {"type": "string", "description": "文件完整内容"}},
         "required": ["path", "content"]}},
    {"name": "edit_file",
     "description": "对已有文件做局部替换：把 old_text（必须与文件中现有内容逐字一致且只出现一次）"
                    "替换为 new_text，文件其余内容保持不变。修改已有文件请优先用它，避免整文件重写。",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "相对路径，如 src/m1/service.py"},
         "old_text": {"type": "string", "description": "要被替换的原文片段，逐字一致且唯一"},
         "new_text": {"type": "string", "description": "替换后的新片段"}},
         "required": ["path", "old_text", "new_text"]}},
    {"name": "run_command",
     "description": "在工作区里执行一条命令（只允许 pytest/python/node/npm/git 等开发命令）。"
                    "每次调用可以用 ; 串联多条命令（逐条执行，遇失败即停）；"
                    "禁止使用 &&、||、|、>、< 等 shell 串接符。",
     "parameters": {"type": "object", "properties": {
         "command": {"type": "string", "description": "命令，例如 python -m py_compile src/m1/service.py; python -m pytest -q"}},
         "required": ["command"]}},
    {"name": "finish",
     "description": "任务完成或无法安全解决时调用。files 填你写/改过的相对路径；"
                    "无法确认根因或无法安全修复时设置 blocked=true，并在 notes 说明原因。",
     "parameters": {"type": "object", "properties": {
         "summary": {"type": "string"},
         "files": {"type": "array", "items": {"type": "string"}},
         "notes": {"type": "string", "description": "遗留风险、后续建议或无法解决的原因"},
         "blocked": {"type": "boolean",
                     "description": "无法安全完成任务时设为 true，让流程暂停并转人工"}},
         "required": ["summary"]}},
]


def _as_json_obj(text):
    """模型可能直接把产物 JSON 当正文返回；能解析就解析，不能就算了。"""
    text = (text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(text[start:end + 1])
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _plain_source(text):
    """兼容不稳定的 tool-call 端点：从普通回复中取一个完整文件正文。"""
    value = str(text or "").strip()
    if not value:
        return ""
    parsed = _as_json_obj(value)
    if parsed:
        for key in ("content", "code", "source"):
            body = parsed.get(key)
            if isinstance(body, str) and body.strip():
                return body.strip() + ("\n" if body.endswith("\n") else "")
    fenced = re.fullmatch(r"```(?:[A-Za-z0-9_+.-]+)?\s*\n?(.*?)\n?```", value,
                          flags=re.DOTALL)
    if fenced:
        value = fenced.group(1).strip()
    return value + ("\n" if value and not value.endswith("\n") else "")


# 轻量安全扫描：只做能在几秒内跑完、且结论可解释的静态检查
SECURITY_PATTERNS = (
    (r"\beval\s*\(", "high", "使用 eval 执行动态代码"),
    (r"\bexec\s*\(", "high", "使用 exec 执行动态代码"),
    (r"\bos\.system\s*\(", "high", "直接调用 shell"),
    (r"subprocess\.[a-z_]+\([^)]*shell\s*=\s*True", "medium", "subprocess 使用 shell=True"),
    (r"(?i)(password|passwd|secret|token|api_key)\s*=\s*['\"][^'\"]{4,}['\"]", "high", "疑似硬编码凭据"),
    (r"(?i)verify\s*=\s*False", "high", "关闭 TLS 证书校验"),
    (r"\bpickle\.loads\s*\(", "medium", "反序列化不可信数据"),
    (r"(?i)\b(TODO|FIXME|XXX)\b", "low", "存在未完成标记"),
)
SCAN_EXT = (".py", ".js", ".ts", ".tsx", ".html", ".css", ".json", ".sh", ".yml", ".yaml")


def scan_workspace(ws, limit=60):
    findings = []
    for item in ws.list("", depth=6):
        if not item["path"].endswith(SCAN_EXT):
            continue
        try:
            text = ws.read(item["path"], limit=200000)["content"]
        except Exception:
            continue
        for pattern, level, label in SECURITY_PATTERNS:
            for m in re.finditer(pattern, text):
                line = text.count("\n", 0, m.start()) + 1
                findings.append({"file": item["path"], "line": line,
                                 "level": level, "issue": label,
                                 "snippet": text.splitlines()[line - 1][:120]
                                 if line - 1 < len(text.splitlines()) else ""})
                break                      # 同一文件同一类问题只报一次
        if len(findings) >= limit:
            break
    return findings[:limit]


def security_score(findings):
    weight = {"high": 25, "medium": 10, "low": 3}
    penalty = sum(weight.get(f["level"], 5) for f in findings)
    return max(0, 100 - penalty)


def _compact_messages(messages, threshold=30000, keep_last=3, floor=2000):
    """压缩较早的工具输出，控制多轮读文件后的上下文体积；最近几条保持原样。

    只改写旧 tool 消息的正文，不删除 assistant/tool 配对，避免破坏模型协议；
    被截断的输出明确标注，模型需要时可以重新 read_file 相关片段。
    """
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    total = sum(len(str(messages[i].get("content") or "")) for i in tool_idx)
    if total <= threshold:
        return messages
    out = [dict(m) for m in messages]
    for i in tool_idx[:-keep_last] if keep_last else tool_idx:
        if total <= threshold:
            break
        content = str(out[i].get("content") or "")
        if len(content) <= floor:
            continue
        short = content[:floor] + "\n…（较早的工具输出已压缩，需要请重新 read_file 片段）"
        total -= len(content) - len(short)
        out[i]["content"] = short
    return out


def _accepts_param(chat, name):
    """老客户端/测试桩可能没有某个可选参数，按签名判断后再传，避免 TypeError。"""
    if chat is None:
        return False
    try:
        params = inspect.signature(chat).parameters
    except (TypeError, ValueError):
        return True
    if name in params:
        return True
    return any(p.kind == p.VAR_KEYWORD for p in params.values())


def _accepts_temperature(chat):
    return _accepts_param(chat, "temperature")


_SECRET_ARG_RE = re.compile(
    r"(?i)((?:api[_-]?key|access[_-]?token|token|secret|password)\s*[=:]\s*)\S+")


def _safe_tool_arguments(name, args):
    """给执行日志/失败摘要用的安全参数副本：不落盘正文、不泄露密钥。"""
    if not isinstance(args, dict):
        return {"type": type(args).__name__}
    if name == "write_file":
        return {"path": str(args.get("path") or ""),
                "content_chars": len(str(args.get("content") or ""))}
    if name == "edit_file":
        return {"path": str(args.get("path") or ""),
                "old_chars": len(str(args.get("old_text") or "")),
                "new_chars": len(str(args.get("new_text") or ""))}
    if name in ("read_file", "list_files"):
        return {"path": str(args.get("path") or "")}
    if name == "run_command":
        command = str(args.get("command") or "").replace("\n", " ")
        return {"command": _SECRET_ARG_RE.sub(r"\1***", command)[:300]}
    if name == "finish":
        return {"summary": str(args.get("summary") or "")[:200],
                "files": [str(p) for p in (args.get("files") or [])][:20],
                "blocked": bool(args.get("blocked"))}
    return {str(k): str(v)[:120] for k, v in list(args.items())[:8]}


def _tool_call_text(name, safe_args):
    if safe_args.get("path"):
        return "%s %s" % (name, safe_args["path"])
    if name == "run_command" and safe_args.get("command"):
        return "run_command %s" % safe_args["command"][:120]
    if name == "finish":
        return "finish"
    return str(name)


def _tool_trace_summary(trace, limit=6):
    """把最近工具调用压成一行人可读摘要，供转人工/失败现场使用。"""
    if not trace:
        return "（无工具调用）"
    parts = []
    for item in trace[-limit:]:
        label = _tool_call_text(str(item.get("tool") or ""),
                                item.get("arguments") or {})
        parts.append("%s%s" % (label, "✓" if item.get("ok") else "✗"))
    return " → ".join(parts)


class ToolAgent:
    """工具型 Agent。"""
    """带工具的编码执行器。run() 返回 {ok, output, error}，由编排器转成节点状态。"""

    name = "tool"

    def __init__(self, client, settings, workspace, log=None, ai_id=None,
                 tools=None, system_prompt=None, allow_commands=True,
                 run_tests=True, temperature=0.2, allowed_files=None,
                 readonly_prefixes=None, test_write_allowlist=None,
                 defer_test_validation=False):
        self.client = client
        self.settings = settings
        self.ws = workspace
        self.log = log or (lambda *_: None)
        # 这个节点指定的 AI（为空表示用默认端点）；调用时透传给 LLMClient
        self.ai_id = ai_id or None
        self.tools = TOOLS if tools is None else tools
        self.system_prompt = system_prompt
        self.allow_commands = allow_commands
        self.run_tests = run_tests
        self.allowed_files = (None if allowed_files is None else
                              {str(path).replace("\\", "/").strip()
                               for path in allowed_files if str(path).strip()})
        # 测试文件已生成/已放行后就是冻结验收契约：实现节点返工只许改
        # 实现代码，不能顺手改测试把失败“修绿”。
        self.readonly_prefixes = tuple(
            str(path).replace("\\", "/").strip("/").lower()
            for path in (readonly_prefixes or ()) if str(path).strip())
        # 集成联调可以写自己声明的 tests/test_integration.py，但不能改已冻结的
        # 既有单元测试；这个白名单只对测试路径生效。
        self.test_write_allowlist = {
            str(path).replace("\\", "/").strip("/").lower()
            for path in (test_write_allowlist or ()) if str(path).strip()}
        # 测试生成需要更高的温度，避免每次失败后逐字重复同一份代码
        self.temperature = 0.2 if temperature is None else float(temperature)
        # 测试生成允许先落骨架、再用 edit_file 补全；最终仍由 test_unit 验收。
        self.defer_test_validation = bool(defer_test_validation)

    def _readonly_error(self, path):
        normalized = str(path or "").replace("\\", "/").strip("/").lower()
        base = normalized.rsplit("/", 1)[-1]
        if normalized in self.test_write_allowlist:
            return ""
        for prefix in self.readonly_prefixes:
            if normalized == prefix or normalized.startswith(prefix.rstrip("/") + "/"):
                return ("%s 属于已冻结的验收文件（%s），实现节点不能修改测试文件；"
                        "请修改产品实现，让它真实通过测试。" % (normalized, prefix))
        if normalized.startswith("tests/") or "/tests/" in ("/" + normalized) \
                or base.startswith("test_") or base.endswith("_test.py"):
            if self.readonly_prefixes:
                return ("%s 是测试文件，已冻结；实现节点不能修改测试。"
                        "请修改产品实现。" % normalized)
        return ""

    def _interface_manifest(self, task):
        """把目标文件依赖的本地模块真实导出接口交给模型，避免臆造符号。"""
        task = task or {}
        files = [str(path).replace("\\", "/").strip()
                 for path in (task.get("files") or []) if str(path).strip()]
        if not files:
            return ""
        step_target = str(task.get("step_target") or "").replace("\\", "/").strip()
        siblings = [path for path in files if path != step_target] if step_target else []
        try:
            import test_unit
            return test_unit.local_interface_manifest(
                self.ws.root, files, include_files=siblings)
        except Exception:
            return ""

    def _write_import_guard(self, path, content):
        """写入前检查本地 import 名字：只读依赖缺失直接拒绝，可写依赖只提示。

        返回 (hard_error, warning)。对于本次任务可同时写入的依赖模块，不硬拒绝，
        而是把缺失名字和真实可用导出回传给模型，让它在同一轮对齐接口。
        """
        normalized = str(path or "").replace("\\", "/").strip()
        if not normalized.lower().endswith(".py"):
            return "", ""
        try:
            import test_unit
            issues = test_unit.local_import_name_issues(
                self.ws.root, normalized, content)
        except Exception:
            return "", ""
        hard = []
        warnings = []
        try:
            tree = ast.parse(str(content or ""), filename=normalized)
            attr_problems = test_unit._missing_python_module_attributes(
                self.ws.root,
                os.path.join(self.ws.root, normalized),
                tree)
            internal_problems = test_unit.python_internal_call_problems(
                normalized, content)
            structure_problems = test_unit.python_test_file_structure_problems(
                content, normalized)
        except (OSError, SyntaxError, ValueError):
            attr_problems = []
            internal_problems = []
            structure_problems = []
        for problem in structure_problems[:4]:
            hard.append("集成/回归测试隔离检查未通过：" + problem)
        for problem in internal_problems[:4]:
            hard.append("本模块内部调用接口不一致：" + problem)
        for problem in attr_problems[:4]:
            match = re.search(r"访问本地模块 ([^ ]+) 中不存在的名字", problem)
            writable = bool(
                match and self.allowed_files is not None
                and match.group(1) in self.allowed_files)
            (warnings if writable else hard).append(
                "引用了模块中不存在的属性：" + problem)
        for issue in issues[:4]:
            module = issue.get("module") or ""
            module_file = issue.get("module_file") or ""
            missing = "、".join(issue.get("missing") or [])
            available = "、".join((issue.get("available") or [])[:20]) or "（无可静态读取的公开导出）"
            if issue.get("missing_module"):
                message = ("导入了不存在的本地模块：%s。"
                           "不要动态猜测模块名；请改用本任务/现有源码真实存在且已声明的模块入口。"
                           % module)
            else:
                message = ("从 %s 导入了不存在的名字：%s（该模块真实可用：%s）。"
                           "请按真实导出名实现或调用，禁止臆造名字。"
                           % (module, missing, available))
            writable = (self.allowed_files is not None
                        and module_file in self.allowed_files)
            if self.allowed_files is not None and not writable:
                hard.append(message)
            else:
                warnings.append(message)
        if hard:
            return ("写入前接口检查未通过：%s。请先修正接口、签名或测试结构问题，"
                    "再写入。" % "；".join(hard[:3])), ""
        if warnings:
            return "", ("写入前接口检查提醒（相关模块本次也可写，请同步保持接口一致）：%s"
                        % "；".join(warnings[:3]))
        return "", ""

    # ---------------- 工具分发 ----------------
    def _exec_tool(self, name, args):
        try:
            if name == "list_files":
                return {"ok": True, "files": self.ws.list(args.get("path") or "")}
            if name == "read_file":
                info = self.ws.read(args.get("path") or "")
                start = args.get("start_line")
                count = args.get("limit")
                if start or count:
                    lines = str(info.get("content") or "").splitlines()
                    try:
                        start_i = max(0, int(start) - 1) if start else 0
                        end_i = start_i + int(count) if count else len(lines)
                    except (TypeError, ValueError):
                        start_i, end_i = 0, len(lines)
                    info = dict(info,
                                content="\n".join(lines[start_i:end_i]),
                                truncated=bool(info.get("truncated") or end_i < len(lines)))
                return {"ok": True, **info}
            if name == "write_file":
                path = args.get("path") or ""
                content = _strip_control_tags(str(args.get("content") or ""))
                readonly = self._readonly_error(path)
                if readonly:
                    raise ValueError(readonly)
                defer_test = (self.defer_test_validation
                              and _test_source_path(path)
                              and not self._readonly_error(path))
                if not defer_test:
                    placeholder = content.strip().lower().rstrip(";")
                    if placeholder in {"placeholder", "todo", "tbd", "待实现"}:
                        raise ValueError("拒绝用占位词覆盖任务文件：%s" % path)
                    if self._placeholder_test(path, content):
                        raise ValueError("拒绝用空壳测试覆盖任务文件：%s" % path)
                artifact_error = code_artifact_error(
                    path, content, allow_placeholder=defer_test)
                if artifact_error:
                    raise ValueError("拒绝写入空壳产物 %s：%s" % (path, artifact_error))
                if self.allowed_files is not None:
                    _target, normalized = self.ws.safe_path(path)
                    if normalized not in self.allowed_files:
                        raise ValueError(
                            "此任务只能写入声明的目标文件：%s；拒绝写入 %s。"
                            "不要创建临时、探针、笔记或文档文件；"
                            "需要验证请用 run_command。" %
                            ("、".join(sorted(self.allowed_files)) or "（无）", normalized))
                import_error, import_warning = self._write_import_guard(path, content)
                if import_error:
                    raise ValueError(import_error)
                removal_error = self._public_symbol_removal_error(path, content)
                if removal_error:
                    raise ValueError(removal_error)
                info = self.ws.write(args.get("path") or "", content)
                self.log("写入 %s（%d 字节）" % (info["path"], info["bytes"]))
                result = {"ok": True, **info}
                if import_warning:
                    self.log(import_warning)
                    result["note"] = import_warning
                return result
            if name == "edit_file":
                path = args.get("path") or ""
                readonly = self._readonly_error(path)
                if readonly:
                    raise ValueError(readonly)
                old_text = str(args.get("old_text") or "")
                new_text = _strip_control_tags(str(args.get("new_text") or ""))
                if not old_text:
                    raise ValueError("edit_file 需要非空的 old_text（必须与文件现有内容逐字一致）")
                if old_text == new_text:
                    raise ValueError("edit_file 的 old_text 与 new_text 相同，没有改动")
                if self.allowed_files is not None:
                    _target, normalized = self.ws.safe_path(path)
                    if normalized not in self.allowed_files:
                        raise ValueError(
                            "此任务只能写入声明的目标文件：%s；拒绝写入 %s。"
                            "不要创建临时、探针、笔记或文档文件；"
                            "需要验证请用 run_command。" %
                            ("、".join(sorted(self.allowed_files)) or "（无）", normalized))
                current = self.ws.read(path)
                if current.get("truncated"):
                    raise ValueError("文件内容过长无法局部编辑，请改用 write_file 重写完整文件")
                text = str(current.get("content") or "")
                occurrences = text.count(old_text)
                if occurrences == 0:
                    raise ValueError("edit_file 未找到 old_text：必须与文件现有内容逐字一致")
                if occurrences > 1:
                    raise ValueError("edit_file 的 old_text 出现 %d 次，请带上更多上下文使其只出现一次" % occurrences)
                content = text.replace(old_text, new_text, 1)
                defer_test = (self.defer_test_validation
                              and _test_source_path(path)
                              and not self._readonly_error(path))
                if not defer_test:
                    placeholder = content.strip().lower().rstrip(";")
                    if placeholder in {"placeholder", "todo", "tbd", "待实现"}:
                        raise ValueError("拒绝用占位词覆盖任务文件：%s" % path)
                    if self._placeholder_test(path, content):
                        raise ValueError("拒绝用空壳测试覆盖任务文件：%s" % path)
                artifact_error = code_artifact_error(
                    path, content, allow_placeholder=defer_test)
                if artifact_error:
                    raise ValueError("拒绝写入空壳产物 %s：%s" % (path, artifact_error))
                import_error, import_warning = self._write_import_guard(path, content)
                if import_error:
                    raise ValueError(import_error)
                removal_error = self._public_symbol_removal_error(path, content)
                if removal_error:
                    raise ValueError(removal_error)
                info = self.ws.write(path, content)
                self.log("编辑 %s（%d 字节，局部替换）" % (info["path"], info["bytes"]))
                result = {"ok": True, **info}
                if import_warning:
                    self.log(import_warning)
                    result["note"] = import_warning
                return result
            if name == "run_command":
                if not self.allow_commands:
                    return {"ok": False, "error": "当前测试生成阶段禁止执行命令"}
                self.log("执行命令（超时上限 %ss）：%s"
                         % (int(self.settings.get("timeout") or 180),
                            args.get("command")))
                res = self.ws.run(args.get("command") or "",
                                  timeout=int(self.settings.get("timeout") or 180))
                self.log("执行 %s → exit %s" % (args.get("command"), res["code"]))
                return {"ok": True, **res}
            if name == "finish":
                return {"ok": True, "done": True, **args}
            return {"ok": False, "error": "未知工具 %s" % name}
        except Exception as exc:
            self.log("工具 %s 失败：%s" % (name, exc))
            return {"ok": False, "error": str(exc)}

    def _runtime_smoke_error(self, rel, source):
        """真实启动一次并做 HTTP 冒烟；在临时工作区副本里跑，隔离数据库。"""
        # 测试文件由 pytest 执行，不是可独立监听端口的服务入口；否则集成测试
        # 只要源码里出现 flask/http.server 等字样，就会被误判为启动失败。
        if _test_source_path(rel):
            return ""
        low = str(source or "").lower()
        if not any(key in low for key in ("httpserver", "serve_forever",
                                          "basehttprequesthandler", "uvicorn.run",
                                          "flask", "fastapi")):
            return ""
        default = 8000
        explicit = re.search(
            r"(?:server_address\s*=\s*\([^)]*?,\s*|"
            r"\(\s*[\"'](?:127\.0\.0\.1|localhost|0\.0\.0\.0)[\"']\s*,\s*|"
            r"\bport\s*=\s*|\bPORT\s*=\s*)(\d{2,5})",
            str(source or ""))
        if explicit:
            try:
                default = int(explicit.group(1))
            except ValueError:
                default = 8000
        sock = socket.socket()
        try:
            sock.bind(("127.0.0.1", 0))
            free_port = sock.getsockname()[1]
        finally:
            sock.close()
        # 规格明确禁止端口配置时仍以默认端口启动；其余情况优先用动态端口。
        reads_port_config = bool(re.search(
            r"(?:os\.environ|os\.getenv|getenv\s*\(|argparse|add_argument|sys\.argv|"
            r"--port)", str(source or "")))
        probe_port = free_port if reads_port_config else default
        # 先确认检测端口空闲。尤其不能把别的进程占着的默认端口当成
        # 本次进程启动成功的证据；默认端口被占用就跳过启动冒烟。
        check = socket.socket()
        try:
            check.bind(("127.0.0.1", probe_port))
        except OSError:
            check.close()
            return ""
        finally:
            try:
                check.close()
            except OSError:
                pass
        probe_candidates = []
        for candidate in (probe_port, default, free_port):
            if candidate in probe_candidates:
                continue
            check = socket.socket()
            try:
                check.bind(("127.0.0.1", candidate))
            except OSError:
                continue
            finally:
                try:
                    check.close()
                except OSError:
                    pass
            probe_candidates.append(candidate)
        temp = tempfile.mkdtemp(prefix="autflow_runtime_smoke_")
        target = os.path.join(temp, rel.replace("/", os.sep))
        proc = None
        try:
            shutil.copytree(self.ws.root, temp, dirs_exist_ok=True,
                            ignore=shutil.ignore_patterns(
                                ".git", ".autflow", ".venv", "node_modules",
                                "__pycache__", ".pytest_cache", "*.pyc"))
            env = dict(os.environ)
            env.update({
                "PORT": str(probe_port),
                "APP_PORT": str(probe_port),
                "APP_HOST": "127.0.0.1",
                "NOTES_DB": os.path.join(temp, "notes.db"),
                "AUTFLOW_DB": os.path.join(temp, "notes.db"),
                "DATABASE_URL": "sqlite:///" + os.path.join(temp, "notes.db").replace("\\", "/"),
                "PYTHONUNBUFFERED": "1",
            })
            probe_python = _workspace_venv_python(self.ws) or sys.executable
            proc = subprocess.Popen(
                [probe_python, target], cwd=temp, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace")
            deadline = time.time() + 6
            port = None
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                for candidate in probe_candidates:
                    try:
                        with socket.create_connection(("127.0.0.1", int(candidate)), 0.25):
                            port = int(candidate)
                            break
                    except OSError:
                        continue
                if port:
                    break
                time.sleep(0.15)
            if not port:
                err = ""
                try:
                    if proc.poll() is None:
                        proc.terminate()
                    _out, err = proc.communicate(timeout=2)
                except Exception:
                    err = ""
                return ("完成门槛未通过：%s 无法在 6 秒内真实启动（%s）"
                        % (rel, (err or "进程未监听预期端口")[-500:]))
            status = 0
            for path in ("/", "/api/health", "/health"):
                try:
                    with urllib.request.urlopen(
                            "http://127.0.0.1:%d%s" % (port, path), timeout=3) as resp:
                        status = int(getattr(resp, "status", 0) or 0)
                        resp.read(1024)
                        if status:
                            break
                except urllib.error.HTTPError as exc:
                    status = int(exc.code or 0)
                    if status:
                        break
                except Exception:
                    continue
            if not status:
                return ("完成门槛未通过：%s 已启动但 HTTP 冒烟请求没有响应" % rel)
            return ""
        except Exception as exc:
            return "完成门槛未通过：%s 启动冒烟异常：%s" % (rel, exc)
        finally:
            try:
                if proc and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except Exception:
                        proc.kill()
            except Exception:
                pass
            if proc:
                for stream in (proc.stdout, proc.stderr):
                    try:
                        if stream:
                            stream.close()
                    except Exception:
                        pass
            shutil.rmtree(temp, ignore_errors=True)

    def _completion_error(self, node, ctx):
        """交付完成门槛：语法、导入、入口、重复定义、公开路由/符号、真实启动。"""
        task = (ctx or {}).get("task") or {}
        kind = self._effective_kind(node, ctx)
        if kind not in ("implementation", "foundation", "design", "delivery",
                        "api", "data", "contract", "integration"):
            return ""
        targets = [path for path in self._required_targets(node, ctx)
                   if str(path).lower().endswith(".py")]
        if not targets:
            return ""
        required_symbols = [str(x) for x in (task.get("required_symbols") or []) if str(x).strip()]
        required_routes = [str(x) for x in (task.get("required_routes") or []) if str(x).strip()]
        for rel in targets:
            try:
                text = str(self.ws.read(rel).get("content") or "")
            except Exception as exc:
                return "完成门槛未通过：无法读取目标文件 %s（%s）" % (rel, exc)
            try:
                tree = ast.parse(text)
            except SyntaxError as exc:
                return "完成门槛未通过：%s 语法错误（%s）" % (rel, exc)
            seen = {}
            for item in tree.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if item.name in seen:
                        return ("完成门槛未通过：%s 中公开符号 %s 被重复定义（第 %d 行与第 %d 行），"
                                "后续模块必须复用 Wave 0 的入口/helper，不得重新定义"
                                % (rel, item.name, seen[item.name], item.lineno))
                    seen[item.name] = item.lineno
            for symbol in required_symbols:
                if not re.search(r"(?m)^\s*(?:def|class)\s+%s\b|^\s*%s\s*="
                                 % (re.escape(symbol), re.escape(symbol)), text):
                    return ("完成门槛未通过：%s 缺少任务要求的公开符号/路由 %s"
                            % (rel, symbol))
            for route in required_routes:
                if route not in text:
                    return "完成门槛未通过：%s 缺少任务要求的公开路由 %s" % (rel, route)
            if task.get("requires_runnable_entry"):
                if not re.search(
                        r"(?m)^\s*if\s+__name__\s*==\s*['\"]__main__['\"]|"
                        r"serve_forever\s*\(|uvicorn\.run\s*\(|\.run\s*\(\s*host\s*=|"
                        r"\bapp\.run\s*\(", text):
                    return ("单文件入口完成门槛未通过：%s 没有任何可启动入口"
                            "（需要 __main__ 入口或 serve_forever()/uvicorn.run()/app.run()，"
                            "并实现任务要求的全部验收条款）。请补全后再 finish。" % rel)
        # 真实 import 一个独立解释器；不能只靠正则或模型口头声明。
        probe = (
            "import importlib.util,sys\n"
            "for rel in %r:\n"
            " s=importlib.util.spec_from_file_location('autflow_probe',rel)\n"
            " m=importlib.util.module_from_spec(s); s.loader.exec_module(m)\n"
        ) % (targets,)
        try:
            probe_python = _workspace_venv_python(self.ws) or sys.executable
            res = subprocess.run([probe_python, "-c", probe], cwd=self.ws.root,
                                 capture_output=True, text=True, timeout=15,
                                 encoding="utf-8", errors="replace")
        except Exception as exc:
            return "完成门槛未通过：目标文件导入检查异常（%s）" % exc
        if res.returncode != 0:
            return ("完成门槛未通过：目标文件无法导入（%s）"
                    % (str(res.stderr or res.stdout or "")[-600:]))
        for rel in targets:
            try:
                text = str(self.ws.read(rel).get("content") or "")
            except Exception:
                continue
            smoke = self._runtime_smoke_error(rel, text)
            if smoke:
                return smoke
        return ""

    def _public_symbol_removal_error(self, path, content):
        """返工时禁止删除仍被其它源码引用的公开函数/类/常量。

        RUN-20261217-A591/N22：实现返工重写 models.py 时删掉了 create_booking、
        BookingNotFoundError 等符号，api/m3.py 的导入整片失效，连带把测试也拖坏。
        只在外部文件还引用该名字时拦截，单纯删未使用的私有实现不受影响。
        """
        normalized = str(path or "").replace("\\", "/").strip("/")
        if not normalized.lower().endswith(".py"):
            return ""
        base = normalized.rsplit("/", 1)[-1].lower()
        if normalized.lower().startswith("tests/") or base.startswith("test_"):
            return ""
        try:
            old = self.ws.read(normalized).get("content") or ""
        except Exception:
            return ""
        removed = _public_python_symbols(old) - _public_python_symbols(content)
        if not removed:
            return ""
        referenced = {}
        for item in self.ws.list("", depth=6):
            rel = str(item.get("path") or "")
            low = rel.lower()
            if any(seg in (".autflow", ".venv", "node_modules", ".git", "__pycache__",
                           ".pytest_cache")
                   for seg in low.replace("\\", "/").split("/")):
                continue
            if rel == normalized or not low.endswith(".py"):
                continue
            if low.startswith("tests/") or os.path.basename(low).startswith("test_"):
                continue
            try:
                other = self.ws.read(rel).get("content") or ""
            except Exception:
                continue
            for symbol in removed:
                if re.search(r"\b%s\b" % re.escape(symbol), other):
                    referenced.setdefault(symbol, []).append(rel)
            if len(referenced) >= 6:
                break
        if not referenced:
            return ""
        names = "、".join(sorted(referenced)[:8])
        sample = "；".join(
            "%s ← %s" % (symbol, "、".join(refs[:3]))
            for symbol, refs in sorted(referenced.items())[:4])
        return ("拒绝删除仍被引用的公开接口：%s（%s）。"
                "返工必须保留现有公开函数/类/常量，只补缺失逻辑，不要重写整个文件。"
                % (names, sample))

    @staticmethod
    def _placeholder_test(path, content):
        """识别只含占位测试函数或恒真断言的 .py 文件，防止空壳测试过门。"""
        if not str(path).replace("\\", "/").lower().endswith(".py"):
            return False
        text = str(content or "")
        low = text.lower()
        if not re.search(r"def\s+test_", low):
            return False
        if re.search(
                r"def\s+test_[a-z0-9_]*(placeholder|dummy|stub|todo|trivial|noop)[a-z0-9_]*\s*\(",
                low):
            return True
        asserts = []
        for line in text.splitlines():
            raw = line.split("#", 1)[0].strip()
            if re.search(r"\bself\.assert", raw) or "pytest.raises" in raw:
                return False
            m = re.match(r"assert\b(.*)$", raw)
            if m:
                asserts.append(m.group(1).strip())
        if not asserts:
            return True
        for expr in asserts:
            if not re.match(
                    r"^(true|1|1\s*==\s*1|true\s+is\s+true|not\s+false)(\s*[,;].*)?$",
                    expr.lower()):
                return False
        return True

    # ---------------- 提示词 ----------------
    def _system_prompt(self, node):
        if self.system_prompt:
            return self.system_prompt
        task = getattr(self, "_active_task", {}) or {}
        kind = self._effective_kind(node, {"task": task})
        if kind == "design":
            return "\n".join([
                "你是设计规格 Agent。本任务只负责写任务声明的设计文档，不实现功能。",
                "只能写目标文件列表中的 docs/ 设计文档；不得创建或修改 src/、tests/、HTML、CSS、package.json。",
                "不得运行项目测试或安装依赖；文档须逐条对应输入的验收标准，写清接口/导出、输入输出、状态与错误分支。",
                "写完目标文档后调用 finish；summary 中必须附上可解析的 design-v1 JSON，"
                "包含 artifact=design-v1、endpoints 数组和 entities 数组。",
                "任务节点：%s" % (node.get("name") or node.get("id")),
            ])
        if kind == "integration":
            declared = [str(p).replace("\\", "/").strip()
                        for p in (task.get("files") or []) if str(p).strip()]
            if declared and node.get("task_id"):
                return "\n".join([
                    "你是 AutoFlow 的集成验收 Agent。此节点负责编写并运行集成/回归测试；"
                    "只允许写任务声明的目标测试文件，不得修改 app/、src/、static/ 等实现文件；"
                    "若测试暴露实现或装配缺陷，保留失败结果让平台回退到对应实现节点，"
                    "不得削弱测试断言来换取通过。",
                    "任务声明的目标测试文件：%s。必须用 write_file 写出完整、可运行的测试"
                    "（pytest 或项目现有测试框架；规格是单文件标准库脚本时用 subprocess "
                    "启动 python <入口> 并走 HTTP 验证，不要假设 Flask/src 包），覆盖任务列出的每条验收条款。"
                    % "、".join(declared),
                    "测试失败时优先判断是实现缺失还是测试假设错误：测试自身的数据/接口假设错误可在本文件修正，"
                    "但实现/装配缺陷不在本节点修，保留失败并指明具体文件与断言；按真实契约修正测试，"
                    "不得删除验收用例或把断言改成恒真。不要创建探针、临时文件，也不要写 def test_placeholder / assert True 这类空壳测试。",
                    "启动与隔离必须遵循契约的 runtime：优先用 start_command 启动真实服务；"
                    "Windows 上启动 start.sh 必须使用环境变量 AUTFLOW_POSIX_BASH 提供的 Git Bash 绝对路径，"
                    "不要硬编码 bash（系统目录里的 bash 可能是未安装的 WSL 占位）；"
                    "若要在进程内启动，只能调用契约/设计中明确声明的模块级工厂函数及其真实签名，"
                    "禁止对 create_app(...) 的返回对象臆造 build_server/start 等未声明方法；"
                    "临时数据目录优先用工厂参数或复制工作区后按 start_command 启动，避免写死数据路径。"
                    "测试自己的接口假设写错时，修正测试文件，不要改产品去迎合臆造接口。",
                    "隔离规则（强制）：集成测试的 Service/服务器 fixture 必须使用 function scope，"
                    "每个会写数据的用例（预约/取消/签到/释放/重启/端到端流程）必须使用独立临时工作区和独立服务进程，"
                    "禁止 module/session 级共享服务或共享可写数据库；全局只读检查也必须使用已启动的 service fixture，"
                    "没有服务时不得访问 localhost，不得依赖 ss/netstat 等系统工具。",
                    "隔离工作区必须复制完整项目（src/app + data + 启动脚本）到临时目录，"
                    "并从该临时目录启动服务；禁止只复制 data/ 却把原项目根目录加入 PYTHONPATH/"
                    "从原项目导入源码，否则实现按源码相对路径仍会读写原项目 data，造成用例间污染和假 409。",
                    "时间与断言规则：签到测试使用同一基准时间 T 创建当天、位于签到窗口内的预约，"
                    "并在窗口内签到，不得用 D+1 的预约在 T 时刻签到；只断言验收条款/探针明确要求的状态码、"
                    "响应体字段和行为，不要断言未声明的实现细节（例如失败登录的 Set-Cookie 清理）；"
                    "测试自己的数据或时间假设错了就改测试，不要改产品迎合错误假设。",
                    "固定编号/固定值集合断言必须与验收原文一致：同时校验集合长度、首尾编号和关键元素，"
                    "不要用错误的字符串模板凭空生成期望集合（例如把 A-110 生成成 A-1010）；"
                    "不要把前一个用例留下的数据当成干净种子，写用例应基于每个用例独立工作区的初始 seed。",
                    "进程清理必须跨平台：测试在 Windows 上运行时 os.killpg 不存在，禁止直接调用它；"
                    "停止服务时要把整个进程树杀掉（Windows 用 taskkill /PID <pid> /T /F 或等价的递归终止，"
                    "POSIX 才用 os.killpg/进程组），并等待监听端口释放；每个用例 teardown 必须真正结束服务，"
                    "不能遗留固定端口 18765 的进程，否则下一个用例的 start 会失败或整套测试超时。",
                    "写完用 run_command 运行一次测试（优先工作区 .venv 下的 pytest），失败就修正后重跑；"
                    "通过后调用 finish，summary 说明测试命令、退出码和测试结果。",
                    "run_command 可用 ; 串联多条命令（逐条执行，遇失败即停），"
                    "不要使用 &&、||、|、>、< 等 shell 串接符。",
                    "任务类型：integration；节点：%s" % (node.get("name") or "集成测试"),
                ])
            return "\n".join([
                "你是 AutoFlow 的集成验收 Agent。此节点的目标是检查并汇总已有模块，不是重新实现项目。",
                "先查看工作区和已有测试，只运行一次最合适的集成/回归测试命令。",
                "若测试失败，依据真实错误做最小修复并重跑；可以修改 app/、src/ 下的实现文件修复联调问题，"
                "但不要为了通过而削弱测试；若测试通过，不要为了满足形式而写文件。",
                "集成测试启动遵循契约 start_command；禁止对 create_app(...) 返回对象臆造 build_server/start "
                "等未声明方法；测试自己的接口假设写错时先修正测试，不要改产品迎合臆造接口。",
                "隔离规则（强制）：Service/服务器 fixture 必须 function scope，每个写用例使用独立临时工作区和独立服务进程，"
                "禁止 module/session 级共享服务或共享可写数据库；不要依赖 ss/netstat 等系统工具。"
                "测试函数不得同时声明 service fixture 又在函数内调用 _start_service 启动固定端口的新服务，"
                "每个用例只使用一种服务启动方式；Windows 上启动 start.sh 必须使用环境变量 AUTFLOW_POSIX_BASH 提供的 Git Bash，不要硬编码 bash。"
                "隔离工作区必须复制完整项目（src/app + data + 启动脚本）到临时目录，并从该临时目录启动服务；"
                "禁止只复制 data/ 却把原项目根目录加入 PYTHONPATH/从原项目导入源码，否则服务仍会读写原项目 data，造成用例间污染。",
                "时间与断言规则：签到测试用同一基准时间 T 创建当天窗口内的预约并在窗口内签到；"
                "只断言验收条款/探针明确要求的行为，不要断言未声明的实现细节。",
                "进程清理必须跨平台：测试在 Windows 上运行时 os.killpg 不存在，禁止直接调用它；"
                "停止服务要杀掉整个进程树（Windows 用 taskkill /PID <pid> /T /F 或等价递归终止，"
                "POSIX 才用 os.killpg/进程组）并等待端口释放，否则固定端口会泄漏、整套测试会超时。",
                "运行结果已满足验收后立即调用 finish，summary 说明测试命令、退出码和测试结果；files 可为空。",
                "run_command 可用 ; 串联多条命令（逐条执行，遇失败即停），"
                "不要使用 &&、||、|、>、< 等 shell 串接符。",
                "任务类型：integration；节点：%s" % (node.get("name") or "集成测试"),
            ])
        return "\n".join([
            "你是一名资深工程师，在隔离工作区里完成一个具体开发任务。",
            "规则：",
            "1. 先 list_files 看清现状，再动手；新项目就从零建目录结构。",
            "2. write_file 必须写**完整可运行**的代码：不要省略号、不要 TODO、不要伪代码。",
            "2a. 只用 write_file 写任务声明的目标文件；禁止创建临时、探针、笔记、草稿等额外文件"
            "（如 .probe_*.py、docs/_tmp_note.md）；需要验证请用 run_command。",
            "2b. 不要写占位内容（placeholder/TODO/只有注释和 pass 的空壳）；"
            "长文件保持代码精简、少写冗长注释，避免一次输出超长被截断。",
            "2c. 修改已有文件时优先用 edit_file 做局部替换（old_text 必须与文件现有内容逐字一致且唯一）；"
            "只有新建文件或文件很短（≤120 行）时才用 write_file 整文件重写。"
            "禁止反复整文件重写几十 KB 的大文件（会超出单轮输出上限被截断）。",
            "2d. 一次只写一个目标文件：任务有多份目标文件时必须分多轮调用 write_file，"
            "不要把多份长文件放进同一次输出；单个长文件先用 write_file 写精简完整版，"
            "再用 edit_file 分块补充，避免整轮输出超长被截断。",
            "3. 写完用 run_command 跑一次测试或自检（python -m pytest -q / python -m py_compile 目标文件 / npm test / node 脚本），确保没有语法错误和 ImportError。",
            "3c. 产品代码（src/、app/）禁止 import tests.*；from __future__ 必须位于模块开头（文档字符串之后）。"
            "不要为了跑通而把测试里的 fixture/helper 搬进产品代码。",
            "3a. run_command 可用 ; 串联多条命令（如 python -m py_compile X.py; python -m pytest -q），"
            "逐条执行遇失败即停；不要使用 &&、||、|、>、< 等 shell 串接符。",
            "3b. 修改已有文件时只做最小改动：保留现有公开函数、类、字段、常量名和函数签名，不要整套重写；"
            "若必须改公共接口，必须同时修改所有引用它的声明目标文件，并确认整个任务文件组能正常 import。",
            "3d. 设计文档 public_api 中列出的每个入口都必须在本任务中实际实现并导出"
            "（函数/类/异常/常量），名字和模块路径保持一致；不能省略、改名或只写内部等价物。"
            "测试只会通过 design public_api 与 HTTP 契约调用；缺少任一入口，本轮实现就不算完成。",
            "3e. 接口层（src/api/*.py 或 app/api/*.py）只能 import/调用设计 public_api 中"
            "明确声明的服务函数；禁止猜测或自造 handle_*_request 等未声明的内部入口，"
            "也不要假设未声明函数的返回形状（例如把 service 返回值当成 HTTP 状态/列表解包）。"
            "若接口层需要新的服务入口或返回结构，先在实现计划中用已声明的 public_api 表达；"
            "不要偷偷调用文档里没有的函数来绕过检查。",
            "3f. 生成或修改静态前端页面时，页面调用每个写接口（POST/PUT/PATCH）必须提交"
            "契约验收/探针示例中该接口的全部请求体字段：字段名、类型要一致，页面要有对应"
            "输入或明确默认值并随请求发送；不能只提交部分字段，也不能依赖后端补默认值。",
            "4. 测试失败要自己改，最多迭代 %s 步。" % (self.settings.get("max_steps") or 14),
            "5. 结束时调用 finish，files 里列出真正写过的文件；"
            "若跑过测试且已全部通过、确实无需修改，也可直接 finish，并在 summary 里写明测试命令与结果。",
            "6. 只用标准库或已声明的依赖，不要联网下载。",
            "任务类型：%s；节点：%s" % (node.get("kind") or "implementation",
                                        node.get("name") or ""),
        ])

    def _user_prompt(self, node, ctx):
        task = ctx.get("task") or {}
        spec = ctx.get("spec") or {}
        req = str(ctx.get("requirement") or "").strip()
        step_mode = bool(ctx.get("step_mode"))
        lines = []
        if not step_mode:
            # 子步骤模式的系统提示已带当前步骤的验收条款/代码，不再重复整份规格，
            # 否则每次调用都要多付这几千字的上下文。
            lines += [
                "## 规格",
                "名称：%s" % (spec.get("name") or ""),
                "摘要：%s" % (spec.get("summary") or ""),
            ]
            if not spec.get("summary") and req:
                # 没有结构化规格时（需求直出工作流），把原始需求原文交给执行方，
                # 否则任务描述为空，模型只能凭空发挥。
                lines += ["", "## 原始需求（必须逐条满足）", req[:2000]]
            if req and spec.get("summary"):
                lines.append("原始需求：%s" % req[:600])
            modules = spec.get("modules") or []
            if modules:
                lines.append("模块：")
                for m in modules[:8]:
                    lines.append("- %s（%s）：%s" % (m.get("name"), m.get("priority") or "P1",
                                                    (m.get("goal") or "")[:120]))
            if spec.get("constraints"):
                lines.append("全局约束：" + "；".join(str(c) for c in spec["constraints"][:6]))
        lines += ["", "## 本次任务", "标题：%s" % (task.get("title") or node.get("name")),
                  "做什么：%s" % (task.get("what") or ""),
                  "怎么做：%s" % (task.get("how") or ""),
                  "优先级：%s，预估 %s 人日" % (task.get("priority") or "P1",
                                              task.get("estimate") or 3)]
        if task.get("files"):
            lines.append("目标文件（本轮必须实际写入）：" + "、".join(task["files"]))
        required_public = task.get("_required_public_api") or []
        if required_public:
            lines.extend([
                "",
                "## 必须落实的设计 public_api（缺一不可，签名逐字一致）",
                "以下入口由设计文档声明，是本任务必须实际导出到模块顶层的精确点路径；"
                "每一项都要存在且名字完全一致（函数/类/异常/常量均可）。"
                "带函数签名的条目必须逐字落实参数名、默认值、关键字/仅位置参数和返回类型，"
                "不能改名、省略参数或改变返回结构：",
            ])
            lines.extend("- " + str(item) for item in required_public)
        if task.get("step_target"):
            lines.append(
                "本子步骤主目标：%s。优先只修改这个文件；同一任务的其他目标文件"
                "仅在接口必需时做最小同步，不要重写全部文件。"
                % task["step_target"])
        manifest = self._interface_manifest(task)
        if manifest:
            lines.extend([
                "",
                "## 相关模块真实导出接口（只读参考，调用前必须核对）",
                "下面是从现有本地源码静态读取的真实导出名与公开签名。只能使用清单中"
                "存在的名字；清单未列出某个名字时视为不存在，不要按常识臆造。"
                "若与目标文件正文不一致，以正文为准。",
                manifest,
            ])
        # 共享文件的读改写必须在一次完整视图上进行：把声明目标的当前全文
        # 直接放进初始上下文，不能只给末尾若干行；模型仍可用 read_file 复核。
        target_budget = 220000
        for rel in (task.get("files") or []):
            rel = str(rel).replace("\\", "/").strip()
            if not rel:
                continue
            reader = getattr(self.ws, "read", None)
            if not callable(reader):
                continue
            try:
                loaded = reader(rel, limit=target_budget)
            except (OSError, ValueError):
                continue
            content = str(loaded.get("content") or "")
            if not content.strip():
                continue
            lines.extend([
                "",
                "## 目标文件当前完整内容：%s" % rel,
                "（该文件当前共 %d 字符；编辑必须基于这份最新全文，保留已有公开函数/路由/入口）"
                % len(content),
                "```text",
                content,
                "```",
            ])
            target_budget -= len(content)
            if target_budget <= 0:
                lines.append("（目标文件总长超出上下文预算，后续目标请用 read_file 分段读取）")
                break
        if self.allowed_files is not None:
            lines.append(
                "允许写入的文件（仅限）：" + ("、".join(sorted(self.allowed_files)) or "（无）")
                + "；其他路径一律拒绝，禁止创建临时、探针、笔记文件。")
        if task.get("acceptance") and not step_mode:
            lines.append("验收标准：")
            acceptance = list(task["acceptance"])
            # 种子任务要从验收示例里提取固定数据（学号、姓名、教室、排课、
            # 初始记录等），这些值可能分散在任意一条验收里；只展示前 8 条会
            # 丢掉后置条款中的初始数据。普通任务仍保持原有条数上限。
            if str(task.get("part") or "") == "seed":
                lines.extend("- " + str(a) for a in acceptance)
            else:
                lines.extend("- " + str(a) for a in acceptance[:8])
        rework = ctx.get("rework") or {}
        rework_note = str(rework.get("note") or "").strip()
        target_text = "、".join(
            str(path) for path in (task.get("files") or []) if str(path).strip())
        if rework_note and target_text and "【填绝对路径】" in rework_note:
            # 人工意见里的占位符由真实任务目标替换，避免模型把提示词本身当路径。
            rework_note = rework_note.replace("【填绝对路径】", target_text)
        if rework_note:
            lines.append("")
            lines.append("## 人工退回意见（第 %s 轮，必须落实）"
                         % (rework.get("round") or 1))
            lines.append(rework_note[:800])
            lines.append("先按这条意见修改现有实现，再重新自测；不要把上次的内容原样交回来。")
        upstream = ctx.get("upstream") or []
        if upstream:
            lines.append("")
            lines.append("## 上游交付物摘要")
            for item in upstream[:4]:
                lines.append("- %s：%s" % (item.get("name"), (item.get("summary") or "")[:200]))
        rework = str(ctx.get("rework_context") or "").strip()
        if rework:
            lines.extend([
                "",
                "## 上一轮真实失败现场（报错尾部 + 失败测试源码片段，必须修复）",
                rework,
            ])
        if rework or rework_note:
            feedback_text = rework + "\n" + rework_note
            no_write_feedback = any(marker in feedback_text for marker in (
                "没有写入或修改目标文件",
                "没有修改任何任务目标文件",
                "未修改任何任务目标文件",
                "没写入任何文件",
                "没有产生有效写入",
                "no file was modified",
            ))
            if no_write_feedback:
                # 这类失败不是断言不匹配。目标全文已在上面，继续读测试/搜索项目
                # 只会把步数耗尽；必须把“直接写入”提升为唯一动作。
                lines.extend([
                    "",
                    "## 本轮唯一目标：立即实际写入",
                    "上一轮失败原因是模型没有修改目标文件，不是测试断言失败。"
                    "目标文件当前全文已经在上方，禁止再读取测试、调用 list_files 或搜索整个项目。",
                    "下一步必须直接调用 edit_file（old_text 逐字取自上方目标文件全文）"
                    "或 write_file，实际修改：%s。" % (target_text or "任务目标文件"),
                    "只输出分析文字、只读文件或调用 finish 都视为未完成。",
                ])
            else:
                lines.extend([
                    "",
                    "## 自主诊断与修复要求",
                    "先检查失败用例、对应实现和相关上下文，判断最可能的根因，并形成简短、具体的修复方案；"
                    "不要把猜测当事实，也不要只根据意见或错误文本盲目改代码。",
                    "然后在隔离工作区实施最小修复，运行失败用例及相关回归测试；若仍失败，"
                    "根据新的失败证据重新诊断并修正，不要重复原样重试。",
                    "返工时必须保留现有公开函数名、参数签名、返回字段、状态枚举和常量取值，"
                    "不要顺手改名或改结构；如果失败原因是测试要求的行为实现缺失，只补行为，不改接口。"
                    "对已有的大文件只用 edit_file 做针对性的局部替换，不要整文件重写；"
                    "修改完成后用 py_compile 和一次 import 自检，确认任务内各文件相互一致。",
                    "调用 finish 时，summary 必须简洁说明“根因、修复、验证结果”；"
                    "notes 记录无法确认的原因或仍未解决的风险。没有实际运行测试时不得声称测试通过。",
                    "如果根因无法确认、修复存在风险或验证仍失败，调用 finish 并设置 blocked=true，"
                    "说明原因；不要把未解决的返工报告为成功。",
                ])
        contract_text = ""
        if _contract_mod is not None and ctx.get("contract"):
            try:
                contract_text = _contract_mod.prompt_summary(ctx.get("contract"))
            except Exception:
                contract_text = ""
        if contract_text:
            lines.extend(["", contract_text])
        lines.append("")
        lines.append("## 工作区现状")
        # 隐藏目录（.autflow/.pytest_cache/.git 等）的产物不占正文预算；
        # 之前只看前 40 条，报告文件一多就会把 src/、tests/ 挤出清单，
        # 模型因此误判“工作区没有实现”。
        files = [f for f in self.ws.list("", depth=4)
                 if not str(f.get("path") or "").startswith(".")]
        if files:
            lines.extend("- %s (%d B)" % (f["path"], f["bytes"]) for f in files[:200])
            if len(files) > 200:
                lines.append("（其余 %d 个文件未列出，可用 list_files 查看）"
                             % (len(files) - 200))
        else:
            lines.append("（空工作区，需要你从零创建）")
        return "\n".join(lines)

    # ---------------- 主流程 ----------------
    @staticmethod
    def _effective_kind(node, ctx):
        task = (ctx or {}).get("task") or {}
        kind = node.get("kind") or task.get("kind")
        # 模板直接生成的汇总测试节点有时没有 task_id/kind；由其角色和
        # test-v1 契约识别为集成验收，避免落入“必须写代码”的通用分支。
        if not kind and node.get("role") == "tester" and node.get("out_schema") == "test-v1":
            return "integration"
        return kind

    @staticmethod
    def _required_targets(node, ctx):
        """任务声明里必须真实落盘的文件，不能靠模型一句“完成”跳过。"""
        task = (ctx or {}).get("task") or {}
        files = [str(item).replace("\\", "/")
                 for item in (task.get("files") or []) if str(item).strip()]
        kind = ToolAgent._effective_kind(node, ctx)
        if kind == "verification":
            return [
                path for path in files
                if path.startswith("tests/")
                or "test" in os.path.basename(path).lower()
            ]
        if kind in ("implementation", "foundation", "design", "delivery",
                    "api", "data", "contract"):
            return files
        if kind == "integration" and files and node.get("task_id"):
            # 任务级集成节点声明了集成测试文件（如 T30 tests/test_integration.py），
            # 该文件就是节点产物；模板级 test-v1 汇总节点没有 task_id，仍允许空文件完成。
            return files
        return []

    def _missing_targets(self, targets):
        missing = []
        for path in targets:
            try:
                target, _ = self.ws.safe_path(path)
            except ValueError:
                missing.append(path)
                continue
            if not os.path.isfile(target) or os.path.getsize(target) <= 0:
                missing.append(path)
                continue
            try:
                with open(target, encoding="utf-8", errors="replace") as f:
                    content = f.read(MAX_FILE_BYTES)
            except OSError:
                missing.append(path)
                continue
            if code_artifact_error(path, content):
                missing.append(path)
        return missing

    @staticmethod
    def _rework_target(targets, ctx):
        """从返工现场中选择最相关的声明文件，供工具参数兼容模式使用。"""
        rework = ctx.get("rework") or {}
        evidence = "\n".join(filter(None, [
            str(ctx.get("rework_context") or "").strip(),
            str(rework.get("note") or "").strip(),
        ])).replace("\\", "/").lower()
        if not targets:
            return ""
        if not evidence:
            return targets[0] if len(targets) == 1 else ""

        ranked = []
        for index, path in enumerate(targets):
            normalized = str(path).replace("\\", "/").lower()
            module = normalized[:-3].replace("/", ".") if normalized.endswith(".py") else ""
            exact_count = evidence.count(normalized)
            module_count = evidence.count(module) if module else 0
            last = max(evidence.rfind(normalized), evidence.rfind(module) if module else -1)
            if exact_count or module_count:
                ranked.append((exact_count + module_count, last, -index, path))
        return max(ranked)[-1] if ranked else (targets[0] if len(targets) == 1 else "")

    def _plain_file_fallback(self, node, ctx, target, timeout_s, output_budget):
        """工具参数连续为空时，退化为普通文本生成，但只写唯一声明路径。"""
        language = os.path.splitext(target)[1].lstrip(".") or "text"
        messages = [
            {
                "role": "system",
                "content": (
                    "你是单文件代码生成器。只输出目标文件的完整正文，不要解释，"
                    "不要调用工具，不要输出 JSON。可以使用一个 Markdown 代码围栏。"
                ),
            },
            {
                "role": "user",
                "content": (
                    self._user_prompt(node, ctx)
                    + "\n\n## 工具调用兼容重试\n"
                    + "你的 write_file 工具参数连续为空。现在不要调用工具。"
                    + "请直接输出文件 %s 的完整 %s 正文；不得输出其他文件。"
                    % (target, language)
                ),
            },
        ]
        kwargs = {}
        if _accepts_temperature(getattr(self.client, "chat", None)):
            kwargs["temperature"] = getattr(self, "temperature", 0.2)
        try:
            response = self.client.chat(
                messages, tools=None, timeout=timeout_s,
                ai_id=getattr(self, "ai_id", None),
                max_tokens=output_budget, **kwargs
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc), "usage": {"in": 0, "out": 0}}
        code = _plain_source(response.get("content") or "")
        if not code.strip():
            return {
                "ok": False,
                "error": "兼容模式仍没有返回文件正文",
                "usage": response.get("usage") or {"in": 0, "out": 0},
            }
        if target.lower().endswith(".py"):
            try:
                compile(code, target, "exec")
            except SyntaxError as exc:
                return {
                    "ok": False,
                    "error": "兼容模式返回的 Python 语法错误：第 %s 行 %s"
                             % (exc.lineno or "?", exc.msg),
                    "usage": response.get("usage") or {"in": 0, "out": 0},
                }
        if target.lower().endswith(".json"):
            try:
                json.loads(code)
            except (TypeError, ValueError) as exc:
                return {
                    "ok": False,
                    "error": "兼容模式返回的 JSON 无效：%s" % exc,
                    "usage": response.get("usage") or {"in": 0, "out": 0},
                }
        result = self._exec_tool("write_file", {"path": target, "content": code})
        result["usage"] = response.get("usage") or {"in": 0, "out": 0}
        return result

    def run(self, node, ctx):
        started = time.time()
        self._active_task = (ctx or {}).get("task") or {}
        kind = self._effective_kind(node, ctx)
        before = self.ws.snapshot()
        self.log("开始执行（模型 %s）" % self.settings.get("model"))
        messages = [{"role": "system", "content": self._system_prompt(node)},
                    {"role": "user", "content": self._user_prompt(node, ctx)}]
        usage = {"in": 0, "out": 0}
        steps = 0
        finished = None
        max_steps = int(self.settings.get("max_steps") or 14)
        transcript = []
        required_targets = self._required_targets(node, ctx)
        rework = ctx.get("rework") or {}
        rework_required = bool(
            str(ctx.get("rework_context") or "").strip()
            or str(rework.get("note") or "").strip()
        )
        must_modify = bool((ctx or {}).get("must_modify")) and bool(required_targets)
        rework_target = self._rework_target(required_targets, ctx) if rework_required else ""
        written_paths = []
        tool_errors = []
        invalid_write_calls = 0
        invalid_write_limit = 5
        finish_refused = 0
        empty_write_calls = 0
        plain_fallback_targets = set()
        preexecuted_test = None
        verified_ok = False
        verified_command = ""
        no_tool_turns = 0
        last_missing_hint = None
        tool_trace = []
        no_write_steps = 0
        force_write_hint_sent = False
        no_write_step_limit = 4
        output_budget = max(int(self.settings.get("max_tokens") or 4096),
                            int((ctx or {}).get("min_output_tokens") or 0))
        output_budget_cap = max(MAX_AGENT_OUTPUT_TOKENS, output_budget)
        # 节点自带 timeout 时以它为准：超时要能被引擎归类成 E-TIMEOUT 并触发重试
        timeout_s = node.get("timeout") or ctx.get("timeout") or self.settings.get("timeout") or 180
        timeout_s = max(1, min(int(timeout_s), 600))

        while steps < max_steps:
            steps += 1
            messages = _compact_messages(messages)
            try:
                missing_before = self._missing_targets(required_targets)
                current = self.ws.snapshot()
                changed_targets_before = [
                    path for path in required_targets
                    if before.get(path, {}).get("sha256")
                    != current.get(path, {}).get("sha256")
                ]
                if kind == "integration":
                    # 集成联调要修 app/src 的装配或实现缺口，不能只把测试文件变化
                    # 当作本轮产物，否则修了实现仍会被判定“返工没改任何目标文件”。
                    changed_targets_before = sorted(
                        set(changed_targets_before) | {
                            path for path, meta in current.items()
                            if not str(path).startswith(".")
                            and before.get(path, {}).get("sha256") != meta.get("sha256")})
                # 上一轮模型调用之后有没有真正改到目标任务文件。连续只读不是
                # “正在认真分析”，而是典型的工具循环；必须在耗尽步数前干预。
                if steps > 1:
                    if changed_targets_before:
                        no_write_steps = 0
                        force_write_hint_sent = False
                    else:
                        no_write_steps += 1
                if (steps > 1 and required_targets and not changed_targets_before
                        and not verified_ok and no_write_steps >= no_write_step_limit):
                    target_text = "、".join(required_targets)
                    trace_text = _tool_trace_summary(tool_trace, 8)
                    reason = (
                        "模型连续 %d 步只读/分析，没有修改任何任务目标文件（%s）。"
                        "最近工具调用：%s。已提前停止，请按此摘要直接修改目标文件。"
                        % (no_write_steps, target_text, trace_text))
                    self.log("✗ " + reason[:600])
                    return {
                        "ok": False,
                        "error": {"code": "E-NOWRITE", "reason": reason},
                        "output": {
                            "artifact": node.get("out_schema") or "code-result-v1",
                            "steps": steps,
                            "required_files": list(required_targets),
                            "tool_trace": tool_trace[-14:],
                            "tool_trace_summary": trace_text,
                            "transcript": transcript,
                        },
                    }
                if missing_before:
                    hint = "、".join(missing_before)
                    if hint != last_missing_hint:
                        messages.append({
                            "role": "user",
                            "content": (
                                "当前仍缺少这些任务目标文件：%s。"
                                "下一轮必须调用 write_file 写这些确切路径，"
                                "写完前不要只读文件或反复检查。" % hint
                            ),
                        })
                        last_missing_hint = hint
                elif rework_required and not changed_targets_before:
                    hint = rework_target or "、".join(required_targets)
                    if hint != last_missing_hint:
                        messages.append({
                            "role": "user",
                            "content": (
                                "这是返工任务，现有文件不能证明本轮已经修复。"
                                "必须根据失败现场实际修改至少一个任务目标文件。"
                                "优先检查并修改：%s；修改前不要调用 finish。" % hint
                            ),
                        })
                        last_missing_hint = hint
                elif must_modify and not changed_targets_before:
                    hint = "、".join(required_targets)
                    if hint != last_missing_hint:
                        messages.append({
                            "role": "user",
                            "content": (
                                "这是当前子步骤：目标文件虽然已存在，但本轮还没有写入当前步骤"
                                "对应的内容。必须修改/更新：%s；对已有文件优先用 edit_file 做局部替换，"
                                "新建文件用 write_file；改之前不要调用 finish。" % hint
                            ),
                        })
                        last_missing_hint = hint
                force_write_due_to_reads = (
                    steps > 1 and required_targets and not missing_before
                    and not changed_targets_before and not verified_ok
                    and no_write_steps >= 2
                    and (must_modify or rework_required))
                if force_write_due_to_reads and not force_write_hint_sent:
                    messages.append({
                        "role": "user",
                        "content": (
                            "已连续 %d 步只读未写。目标文件当前全文就在上文，"
                            "不要再读取测试或搜索项目；下一步必须直接调用 edit_file "
                            "修改：%s（旧文本必须来自上方全文），或调用 write_file 覆盖该文件。"
                            "只输出分析文字或调用 finish 都视为未完成。"
                            % (no_write_steps, "、".join(required_targets))
                        ),
                    })
                    force_write_hint_sent = True
                    self.log("连续 %d 步只读未写，下一轮强制调用写工具"
                             % no_write_steps)
                tool_choice = None
                tool_names = {item.get("name") for item in self.tools}
                # 第一轮不要强制只允许 write_file：返工/联调任务必须先能
                # list_files/read_file 看清现有实现，否则模型只能凭记忆猜。
                # 反过来，第一轮存在待写文件时也不能落到 elif 去强制 finish，
                # 否则模型只调用一次 finish 就结束，直接报“执行了 1 步但没写目标文件”。
                pending_write = (missing_before
                                 or (rework_required and not changed_targets_before)
                                 or (must_modify and not changed_targets_before))
                if pending_write:
                    # 已有目标文件的返工/修改：先允许一两轮读取；若连续只读，
                    # 就强制 edit_file 做局部修改，避免把 14 步全耗在读测试上。
                    # 目标文件根本还不存在时，第二轮起强制 write_file。
                    if (force_write_due_to_reads and self.tools
                            and "edit_file" in tool_names):
                        tool_choice = {
                            "type": "function",
                            "function": {"name": "edit_file"},
                        }
                    elif (force_write_due_to_reads and self.tools
                          and "write_file" in tool_names):
                        tool_choice = {
                            "type": "function",
                            "function": {"name": "write_file"},
                        }
                    elif missing_before and steps > 1 and self.tools and "write_file" in tool_names:
                        tool_choice = {
                            "type": "function",
                            "function": {"name": "write_file"},
                        }
                elif (required_targets and self.tools and "finish" in tool_names
                      and finish_refused == 0
                      and (kind not in ("implementation", "foundation", "design",
                                        "delivery", "api", "data", "contract",
                                        "integration")
                           or changed_targets_before)):
                    # 编码类节点的目标文件可能已由同任务/上游兄弟步骤写出
                    # （如接口任务的目标 src/api/m2.py 已由功能任务创建）。
                    # 此时未改动目标就强制 finish，模型第一步便失去读写机会；
                    # 完成门槛一旦拒收，模型只能反复被拒而不能修文件。
                    # 因此编码类节点只有“本轮确实改过目标”后才允许强制 finish，
                    # 且 finish 曾被拒收后不再强制，确保模型还有机会修正。
                    tool_choice = {
                        "type": "function",
                        "function": {"name": "finish"},
                    }
                kwargs = {}
                chat_fn = getattr(self.client, "chat", None)
                if _accepts_temperature(chat_fn):
                    kwargs["temperature"] = getattr(self, "temperature", 0.2)
                if _accepts_param(chat_fn, "thinking"):
                    # 思考型模型（如 qwen4-max）的推理 token 也计入 max_tokens，
                    # 会吃掉写大文件所需的输出额度并拖慢到超时；工具编码阶段关闭
                    # 思考，把预算留给工具调用正文，靠 run_command 真实自检兜底。
                    kwargs["thinking"] = False
                self.log("调用模型（第 %d 步，超时上限 %ss）..." % (steps, int(timeout_s)))
                res = self.client.chat(messages, tools=self.tools, timeout=timeout_s,
                                       ai_id=getattr(self, "ai_id", None),
                                       tool_choice=tool_choice,
                                       max_tokens=output_budget, **kwargs)
                self.log("模型返回（第 %d 步）" % steps)
            except Exception as exc:                      # LLMError 由上层归类
                code = getattr(exc, "code", "E-AGENT")
                return {"ok": False, "error": {"code": code, "reason": str(exc)},
                        "output": {"artifact": node.get("out_schema") or "code-result-v1",
                                   "steps": steps}}
            usage["in"] += res["usage"].get("in", 0)
            usage["out"] += res["usage"].get("out", 0)
            content = res.get("content") or ""
            calls = res.get("tool_calls") or []
            if content:
                transcript.append(content[:600])
            if calls:
                self.log("第 %d 步工具调用：%s" % (
                    steps,
                    "；".join(
                        _tool_call_text(str(c.get("name") or ""),
                                        _safe_tool_arguments(
                                            str(c.get("name") or ""),
                                            c.get("arguments") or {}))
                        for c in calls)))
            truncated_round = res.get("finish") == "length"
            budget_raised = False
            if truncated_round and output_budget < output_budget_cap:
                # 工具调用里的长文件同样会被截断（如 tests/*.test.mjs 只写到一半）：
                # 这一轮的内容不完整，下一轮必须抬高预算，否则重写多少次都会再截断。
                # 设置里的 max_tokens 常已是 16384，旧上限 16384 会让扩额永远失效。
                output_budget = min(output_budget * 2, output_budget_cap)
                budget_raised = True

            if not calls:
                missing_now = self._missing_targets(required_targets)
                if res.get("finish") == "length":
                    messages.append({
                        "role": "assistant",
                        "content": content[:800] or "（输出达到长度上限）",
                    })
                    messages.append({
                        "role": "user",
                        "content": (
                            "上一次输出被 max_tokens 截断，没有产生工具调用。"
                            "不要输出长篇计划或代码正文，必须立即调用 write_file；"
                            "代码放入工具参数。" +
                            ("下一轮输出预算已提高到 %d。" % output_budget
                             if budget_raised else
                             "输出预算已达上限，请一次只写一个文件，保持精简；"
                             "长文件先写精简完整版，再用 edit_file 分块补充。")
                        ),
                    })
                    continue
                if missing_now and no_tool_turns < 2:
                    no_tool_turns += 1
                    messages.append({"role": "assistant", "content": content or ""})
                    messages.append({
                        "role": "user",
                        "content": (
                            "你还没有调用 write_file。以下任务目标文件仍不存在或为空："
                            + "、".join(missing_now)
                            + "。现在必须调用 write_file 写入完整可运行内容，"
                              "不能用文本总结代替落盘。"
                        ),
                    })
                    continue
                if ((must_modify or rework_required) and not changed_targets_before
                        and not verified_ok and no_tool_turns < 2):
                    no_tool_turns += 1
                    messages.append({"role": "assistant", "content": content or ""})
                    messages.append({
                        "role": "user",
                        "content": (
                            "当前还没有修改任何任务目标文件，不能直接结束。"
                            "现在必须调用 read_file/edit_file（或 write_file）修改/更新目标文件："
                            + "、".join(required_targets)
                            + "；完成后才能调用 finish。"
                        ),
                    })
                    continue
                # 部分节点（设计/说明）允许文本完成；实现节点会在下方按目标文件复核。
                finished = {"summary": content.strip()[:800] or "（模型未给总结）", "files": []}
                break

            # 按协议无关格式回填：assistant 带 tool_calls，随后每个结果一条 tool 消息
            messages.append({"role": "assistant", "content": content or "",
                             "tool_calls": [{"id": c.get("id") or "call_%d" % i,
                                             "name": c.get("name"),
                                             "arguments": c.get("arguments") or {}}
                                            for i, c in enumerate(calls)]})
            fallback_target = ""
            for i, call in enumerate(calls):
                name = call.get("name")
                args = dict(call.get("arguments") or {})
                if name == "write_file" and not str(args.get("path") or "").strip():
                    # 部分模型漏掉 path。若任务当前只剩一个声明的目标文件，
                    # 路径没有歧义，即使本次 content 也为空仍补上唯一路径；空文件
                    # 不会通过 required-target 检查，下一轮会明确提示模型补正文，
                    # 避免反复陷入“路径不能为空”的无效调用循环。
                    remaining = self._missing_targets(required_targets)
                    compatible_targets = remaining
                    if (not compatible_targets and rework_required
                            and not changed_targets_before and rework_target):
                        compatible_targets = [rework_target]
                    if len(compatible_targets) == 1:
                        args["path"] = compatible_targets[0]
                        self.log("write_file 未给路径，已按唯一任务目标补为 %s%s"
                                 % (compatible_targets[0], "（本次内容为空，后续仍需补正文）"
                                    if not str(args.get("content") or "").strip() else ""))
                empty_write = (name == "write_file"
                               and not str(args.get("content") or "").strip())
                if empty_write:
                    # 空正文不是有效落盘：不能反复覆盖成 0 字节文件。
                    result = {"ok": False,
                              "error": "write_file 的 content 为空，未写入文件"}
                    empty_write_calls += 1
                    remaining = self._missing_targets(required_targets)
                    compatible_targets = remaining
                    if (not compatible_targets and rework_required
                            and not changed_targets_before and rework_target):
                        compatible_targets = [rework_target]
                    if empty_write_calls >= 2 and compatible_targets:
                        # Empty tool arguments are ambiguous only until we anchor
                        # them to the task's declared file order. When a multi-file
                        # implementation has already written its earlier targets,
                        # use the first remaining target for a single-file fallback;
                        # then continue the normal tool loop for the rest. The model
                        # cannot pick an arbitrary path because fallback remains
                        # confined to the task's required-target list.
                        fallback_target = next(
                            (path for path in compatible_targets
                             if path not in plain_fallback_targets), "")
                else:
                    result = self._exec_tool(name, args)
                if not result.get("ok"):
                    error_text = str(result.get("error") or "工具执行失败")
                    is_write_like = name in ("write_file", "edit_file")
                    scope_rejected = (
                        is_write_like
                        and error_text.startswith("此任务只能写入声明的目标文件")
                    )
                    if is_write_like and scope_rejected:
                        # 越界写临时/探针/笔记文件不是内容写坏：反馈后继续，
                        # 不让它在凑齐目标文件前被无效写熔断。
                        result["error"] = (
                            error_text + "。不要创建临时、探针、笔记或文档文件；"
                            "修改已有文件优先用 edit_file，新建文件用 write_file，"
                            "需要验证请用 run_command。")
                        error_text = str(result["error"])
                    elif is_write_like and truncated_round:
                        # 本轮输出达到 max_tokens 被截断，内容不完整是长度造成的，
                        # 不计入无效参数熔断；能提高预算就提高，到上限则要求拆分输出。
                        result["error"] = (
                            error_text +
                            ("（本轮输出被长度上限截断，内容不完整；"
                             "下一轮输出预算已提高到 %d。局部修改请用 edit_file 缩短输出，"
                             "或保持代码精简后重写完整文件。）" % output_budget
                             if budget_raised else
                             "（本轮输出被长度上限截断，内容不完整；"
                             "输出预算已达 %d 上限。请一次只写一个文件，"
                             "长文件先写精简完整版，再用 edit_file 分块补充。）"
                             % output_budget))
                        error_text = str(result["error"])
                    elif is_write_like:
                        result["error"] = (
                            error_text + "（写入无效：请写入完整可运行的实现，"
                            "不要占位内容；代码过长时保持精简，"
                            "修改已有文件用 edit_file 做局部替换。）")
                        error_text = str(result["error"])
                    tool_errors.append({
                        "step": steps,
                        "tool": name,
                        "error": error_text[:500],
                    })
                    if is_write_like:
                        if scope_rejected:
                            self.log("%s 越界被拒绝：%s" % (name, error_text[:300]))
                        elif truncated_round:
                            self.log("%s 因输出截断未落盘：%s" % (name, error_text[:300]))
                        else:
                            invalid_write_calls += 1
                            self.log("%s 未落盘：%s" % (name, error_text[:300]))
                        # 有些模型（尤其 OpenAI 兼容端点）即使被强制选择
                        # finish，仍会继续调用 write_file 扩展任务范围。越界写入
                        # 必须继续拒绝，但若这个节点声明的全部目标文件已经真实
                        # 落盘，就不能让后续越界尝试推翻合法成果并把流程熔断。
                        # 此时安全收口到现有产物；目标尚缺失时仍按原规则失败。
                        current_after_error = self.ws.snapshot()
                        changed_targets_after_error = [
                            path for path in required_targets
                            if before.get(path, {}).get("sha256")
                            != current_after_error.get(path, {}).get("sha256")
                        ]
                        if kind == "integration":
                            changed_targets_after_error = sorted(
                                set(changed_targets_after_error) | {
                                    path for path, meta in current_after_error.items()
                                    if not str(path).startswith(".")
                                    and before.get(path, {}).get("sha256") != meta.get("sha256")})
                        if (required_targets
                                and not self._missing_targets(required_targets)
                                and (not rework_required or changed_targets_after_error)):
                            warning = (
                                "声明的目标文件已全部落盘；模型后续越界写入已拒绝，"
                                "按现有合法产物安全结束"
                            )
                            self.log("⚠ " + warning)
                            finished = {
                                "summary": warning,
                                "files": list(required_targets),
                                "notes": str(result.get("error") or "")[:500],
                            }
                            break
                        # 同一轮回复可能一次塞进 3 个空 write_file 调用。第二个
                        # 调用已经选好了单文件兼容目标，此时必须先退出本轮工具
                        # 循环并执行 plain fallback，不能被第三个空调用提前熔断。
                        # fallback 若也失败，下一轮仍会按原规则转人工。
                        if invalid_write_calls >= invalid_write_limit and not fallback_target:
                            code = "FAILED_TEST" if kind == "verification" else "E-AGENT"
                            return {
                                "ok": False,
                                "error": {
                                    "code": code,
                                    "reason": ("模型连续 %d 次给出无效 write_file 参数"
                                               "（空内容/占位内容/语法错误），已停止无效重试"
                                               % invalid_write_limit),
                                },
                                "output": {
                                    "artifact": node.get("out_schema") or "code-result-v1",
                                    "steps": steps,
                                    "tool_errors": tool_errors[-5:],
                                    "tool_trace": tool_trace[-14:],
                                    "tool_trace_summary": _tool_trace_summary(tool_trace, 8),
                                },
                            }
                if (name in ("write_file", "edit_file") and result.get("ok")
                        and result.get("path")):
                    invalid_write_calls = 0
                    written_paths.append(result["path"])
                if (name == "run_command" and result.get("ok")
                        and result.get("code") == 0):
                    command = str(args.get("command") or "").strip()
                    if re.search(r"(?i)(?:pytest|unittest|npm\s+test|node\s+--test|npx\s+(?:jest|vitest))",
                                 command):
                        # 真实跑过并通过测试：返工时测试已全绿是“无需修改”的
                        # 合法结论，不能强迫它为了满足格式去改文件。
                        verified_ok = True
                        verified_command = command
                    if kind == "integration" and re.match(
                            r"(?i)^(?:npm\s+test|(?:python(?:\d+(?:\.\d+)?)?|py)(?:\s|$).*pytest|pytest(?:\s|$)|node\s+--test(?:\s|$)|npx\s+(?:jest|vitest))",
                            command):
                        preexecuted_test = (command, result)
                if (name == "finish" and result.get("done")
                        and required_targets and not changed_targets_before
                        and not verified_ok
                        and (rework_required or must_modify)):
                    # 返工/子步骤还没改过任何目标文件就 finish：不能让它直接
                    # 结束并判失败，要把拒绝结果作为工具反馈放回对话，再给
                    # 模型一轮去实际 read_file/edit_file。
                    finish_refused += 1
                    result = {
                        "ok": False,
                        "done": False,
                        "error": (
                            "尚未修改任何任务目标文件，不能调用 finish。"
                            "请先对以下文件做实际修改："
                            + "、".join(required_targets)
                            + "；修改后用 run_command 验证，再调用 finish。"
                        ),
                        "refused": "finish_before_change",
                    }
                    self.log("finish 被拒绝：尚未修改目标文件")
                if result.get("done") and required_targets:
                    completion_error = self._completion_error(node, ctx)
                    if completion_error:
                        finish_refused += 1
                        result = {
                            "ok": False, "done": False,
                            "error": completion_error,
                            "refused": "completion_check",
                        }
                        self.log("finish 被拒绝：%s" % completion_error[:300])
                if result.get("done"):
                    summary = result.get("summary") or ""
                    finished = {
                        "summary": summary,
                        "files": result.get("files") or [],
                        "notes": result.get("notes") or "",
                        "blocked": bool(result.get("blocked")),
                    }
                trace_entry = {
                    "step": steps,
                    "tool": name,
                    "arguments": _safe_tool_arguments(name, args),
                    "ok": bool(result.get("ok")),
                }
                if result.get("error"):
                    trace_entry["error"] = str(result.get("error"))[:300]
                tool_trace.append(trace_entry)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id") or "call_%d" % i,
                    "name": name,
                    "content": json.dumps(result, ensure_ascii=False)[:6000]})
            if finish_refused >= 3 and not finished:
                break
            if fallback_target and not finished:
                plain_fallback_targets.add(fallback_target)
                self.log("↻ write_file 连续返回空参数，切换单文件纯代码兼容模式：%s"
                         % fallback_target)
                fallback = self._plain_file_fallback(
                    node, ctx, fallback_target, timeout_s, output_budget)
                fallback_usage = fallback.pop("usage", {}) or {}
                usage["in"] += int(fallback_usage.get("in") or 0)
                usage["out"] += int(fallback_usage.get("out") or 0)
                if fallback.get("ok"):
                    written_paths.append(fallback_target)
                    invalid_write_calls = 0
                    empty_write_calls = 0
                    tool_trace.append({
                        "step": steps, "tool": "write_file",
                        "arguments": {"path": fallback_target,
                                      "content_chars": int(fallback.get("bytes") or 0)},
                        "ok": True,
                    })
                    self.log("✓ 兼容模式写入 %s（%d 字节）"
                             % (fallback_target, int(fallback.get("bytes") or 0)))
                    if not self._missing_targets(required_targets):
                        finished = {
                            "summary": "模型工具参数为空，已通过单文件兼容模式完成",
                            "files": list(required_targets),
                        }
                else:
                    tool_errors.append({
                        "step": steps,
                        "tool": "plain_file_fallback",
                        "error": str(fallback.get("error") or "兼容生成失败")[:500],
                    })
                    tool_trace.append({
                        "step": steps, "tool": "plain_file_fallback",
                        "arguments": {"path": fallback_target},
                        "ok": False,
                        "error": str(fallback.get("error") or "兼容生成失败")[:300],
                    })
                    self.log("兼容模式未产出有效正文：%s"
                             % str(fallback.get("error") or "未知原因")[:300])
            if finished:
                break
            if preexecuted_test and kind == "integration":
                # 集成测试已有真实的成功退出结果；不要再要求模型为了结束而
                # 改文件或消耗剩余工具轮次，后续会直接用这份结果生成 test-v1。
                finished = {"summary": "集成测试命令成功：%s" % preexecuted_test[0],
                            "files": []}
                break

        after = self.ws.snapshot()
        workspace_changed = sorted(
            p for p, meta in after.items()
            if before.get(p, {}).get("sha256") != meta["sha256"]
        )
        # 多个节点会共享同一个运行工作区并发执行。若任务声明了目标文件，
        # 只能把这些目标的变化算作本节点产物；否则别的节点恰好在本轮写入的
        # staging/代码会被误挂到当前节点（曾出现 N13 把 N11 manifest 当产物）。
        if kind == "integration":
            # 集成联调修复的是 app/src 的实现或装配；这些文件也应计入本节点产物。
            changed = [p for p in workspace_changed if not str(p).startswith(".")]
        else:
            changed = ([path for path in required_targets if path in workspace_changed]
                       if required_targets else workspace_changed)
        loc = 0
        for path in changed:
            try:
                with open(os.path.join(self.ws.root, path), encoding="utf-8",
                          errors="replace") as f:
                    loc += sum(1 for _ in f)
            except OSError:
                continue
        elapsed = round(time.time() - started, 1)
        missing_targets = self._missing_targets(required_targets)
        changed_targets = [
            path for path in required_targets
            if before.get(path, {}).get("sha256")
            != after.get(path, {}).get("sha256")
        ]
        if kind == "integration":
            changed_targets = sorted(set(changed_targets) | set(changed))

        if missing_targets:
            detail = (finished or {}).get("summary") or "模型没有给出完成说明"
            return {
                "ok": False,
                "output": {
                    "artifact": node.get("out_schema") or "code-result-v1",
                    "files": changed,
                    "loc": loc,
                    "steps": steps,
                    "required_files": required_targets,
                    "missing_files": missing_targets,
                    "model_message": detail[:800],
                    "transcript": transcript[-3:],
                    "tool_errors": tool_errors[-8:],
                },
                "error": {
                    "code": "E-AGENT",
                    "reason": (
                        "模型执行了 %d 步，但没有写出任务目标文件：%s。"
                        "不允许用文本总结或无关文件冒充完成。"
                        % (steps, "、".join(missing_targets))
                    ),
                },
            }

        if rework_required and required_targets and not changed_targets and not verified_ok:
            trace_text = _tool_trace_summary(tool_trace, 8)
            return {
                "ok": False,
                "output": {
                    "artifact": node.get("out_schema") or "code-result-v1",
                    "files": changed,
                    "steps": steps,
                    "required_files": required_targets,
                    "suggested_file": rework_target,
                    "transcript": transcript[-3:],
                    "tool_errors": tool_errors[-8:],
                    "tool_trace": tool_trace[-14:],
                    "tool_trace_summary": trace_text,
                },
                "error": {
                    "code": "E-NOWRITE",
                    "reason": (
                        "返工没有修改任何任务目标文件，不能报告修复成功。"
                        "最近工具调用：%s。请直接修改目标文件，不要继续只读。"
                        % trace_text
                    ),
                },
            }

        if must_modify and required_targets and not changed_targets and not verified_ok:
            trace_text = _tool_trace_summary(tool_trace, 8)
            return {
                "ok": False,
                "output": {
                    "artifact": node.get("out_schema") or "code-result-v1",
                    "files": changed,
                    "steps": steps,
                    "required_files": required_targets,
                    "transcript": transcript[-3:],
                    "tool_errors": tool_errors[-8:],
                    "tool_trace": tool_trace[-14:],
                    "tool_trace_summary": trace_text,
                },
                "error": {
                    "code": "E-NOWRITE",
                    "reason": (
                        "当前子步骤没有写入或修改目标文件，不能报告完成。"
                        "最近工具调用：%s。请直接修改目标文件，不要继续只读。"
                        % trace_text
                    ),
                },
            }

        if (not changed and kind in ("implementation", "foundation", "delivery")
                and not (finished and finished.get("summary"))):
            if verified_ok and rework_required:
                # 返工时测试命令已真实跑通（退出码 0），模型只是继续读文件
                # 直到步数耗尽、没来得及调用 finish：按“复测通过、无需修改”
                # 接受，不要退回成“没写文件”的失败。
                finished = {
                    "summary": "返工复测通过，未修改文件：%s" % verified_command,
                    "files": [],
                }
            else:
                trace_text = _tool_trace_summary(tool_trace, 8)
                return {"ok": False,
                        "output": {"artifact": node.get("out_schema") or "code-result-v1",
                                   "steps": steps,
                                   "required_files": list(required_targets),
                                   "tool_trace": tool_trace[-14:],
                                   "tool_trace_summary": trace_text,
                                   "transcript": transcript[-3:]},
                        "error": {"code": "E-NOWRITE",
                                  "reason": "模型跑了 %d 步但没写入任何文件。最近工具调用：%s"
                                            % (steps, trace_text)}}

        files = changed or list((finished or {}).get("files") or [])
        if not files and required_targets and not missing_targets:
            # 人工重试/服务恢复时，目标文件可能已由上一轮合法写入；本轮模型只需
            # finish。仍把这些已验证存在的目标登记为节点产物，避免成功节点的
            # 产物面板为空。
            files = list(required_targets)
        digest = sha256_bytes("".join(
            after[path]["sha256"] for path in files if path in after
        ).encode())[:16]
        summary = (finished or {}).get("summary") or "完成 %d 个文件" % len(files)
        perms = sorted({item["path"] for item in self.ws.list("", depth=6)
                        if item["path"].endswith((".sh", ".bash", ".bat", ".ps1", ".cmd"))})
        base = {"files": files, "loc": loc, "steps": steps, "sha256": digest,
                "summary": summary[:600], "model": self.settings.get("model"),
                "usage": usage, "elapsed": elapsed, "exec": perms[:8]}
        if written_paths:
            base["written_files"] = written_paths
        if tool_errors:
            base["tool_errors"] = tool_errors[-8:]
        if tool_trace:
            base["tool_trace"] = tool_trace[-14:]
            base["tool_trace_summary"] = _tool_trace_summary(tool_trace, 8)

        # 产物按节点**声明**的 schema 产出，而不是按 kind 猜：
        # 猜错 schema 会被格式门拦下并触发无意义重试。
        schema = node.get("out_schema") or "code-result-v1"
        payload = dict(base, artifact=schema)
        blocked_finish = bool((finished or {}).get("blocked"))
        # 验证/集成/评审节点即使模型主动标记 blocked，也必须先让执行器真实跑一次
        # 测试命令：如果测试实际失败，这是产品/测试失败证据，应交给失败路由处理，
        # 而不是丢掉证据直接变成 E-AGENT 转人工。只有测试通过或无法建立测试时
        # 才保留模型的 blocked 结论。
        if blocked_finish and not (
                self.run_tests and kind in ("verification", "integration", "review")):
            return {
                "ok": False,
                "output": dict(payload, notes=(finished or {}).get("notes") or ""),
                "error": {
                    "code": "E-AGENT",
                    "reason": (
                        "返工未能安全完成，已请求人工处理：%s"
                        % ((finished or {}).get("notes") or
                           (finished or {}).get("summary") or "原因未说明")
                    ),
                },
            }
        # 模型直接回了一段 JSON 产物（设计/验证类节点常见），把它并进来
        inline = _as_json_obj((finished or {}).get("summary") or "")
        if inline:
            for k, v in inline.items():
                if k != "artifact":
                    payload.setdefault(k, v)

        # 测试/评审类任务：真的跑一次测试，用退出码与输出说话
        if (self.run_tests
                and kind in ("verification", "integration", "review")):
            task = (ctx or {}).get("task") or {}
            cmd = str(task.get("test_command") or "").strip() or detect_test_command(self.ws)
            if not cmd:
                return {"ok": False, "output": dict(payload, passed=0, total=0),
                        "error": {"code": "E-REVIEW",
                                  "reason": "工作区里没有可执行的测试"
                                            "（需要 tests/ 目录或 package.json 的 test 脚本），"
                                            "不能声称通过"}}
            same_test = bool(preexecuted_test
                             and same_test_command(preexecuted_test[0], cmd))
            if kind == "integration" and same_test:
                res = preexecuted_test[1]
            else:
                res = self.ws.run(cmd, timeout=int(self.settings.get("timeout") or 180))
            parsed = parse_test_output(res["output"])
            passed, total = parsed["passed"], parsed["total"]
            # 集成验收不能只凭退出码为 0 判绿：脚本可能没有实际发现测试，
            # 或输出格式无法解析。至少要拿到一条可识别的测试结果。
            ok = (res["ok"] and parsed["found"] and total > 0
                  and passed == total)
            checks = [{"criterion": str(a), "status": "pass" if ok else "fail",
                       "evidence": "%s · exit %s" % (cmd, res["code"])}
                      for a in (node.get("acceptance") or [])]
            payload.update(passed=passed, total=total, duration_ms=res["ms"],
                           command=cmd, output_tail=res["output"][-2000:],
                           acceptance_results=checks,
                           merged=bool(ok))
            if not res["ok"]:
                code = "E-TEST-FAIL" if (total and passed < total) else "E-REVIEW"
                return {"ok": False, "output": payload,
                        "error": {"code": code,
                                  "reason": "测试失败：%s 退出码 %s" % (cmd, res["code"])}}
            if not parsed["found"] or total <= 0:
                return {"ok": False, "output": payload,
                        "error": {"code": "E-REVIEW",
                                  "reason": "测试命令退出码为 0，但没有识别到实际测试用例统计；"
                                            "不能据此判定集成验收通过"}}
            if total and passed < total:
                return {"ok": False, "output": payload,
                        "error": {"code": "E-TEST-FAIL",
                                  "reason": "通过 %d/%d 条测试" % (passed, total)}}

        if blocked_finish:
            return {
                "ok": False,
                "output": dict(payload, notes=(finished or {}).get("notes") or ""),
                "error": {
                    "code": "E-AGENT",
                    "reason": (
                        "返工未能安全完成，已请求人工处理：%s"
                        % ((finished or {}).get("notes") or
                           (finished or {}).get("summary") or "原因未说明")
                    ),
                },
            }

        if schema == "scan-v1":
            # 安全扫描不编分数：真的扫一遍工作区里的危险写法
            findings = scan_workspace(self.ws)
            payload["findings"] = findings
            payload["score"] = security_score(findings)
            payload.setdefault("summary", "扫描 %d 个文件，发现 %d 处风险"
                               % (len(self.ws.list("", depth=6)), len(findings)))

        for key, default in (("endpoints", []), ("entities", []),
                             ("requirements", []), ("tasks", []),
                             ("passed", 0), ("total", 0), ("loc", loc),
                             ("merged", True), ("summary", summary[:600])):
            payload.setdefault(key, default)
        return {"ok": True, "output": payload}
