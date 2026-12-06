#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Verification 节点：测试生成、人工审查、隔离执行和结构化报告。

这个模块刻意把测试单元的四个阶段分开：

1. ``TestGenAgent`` 只读代码、把测试写入 staging，不执行任何命令；
2. 编排器把节点挂到 WAITING_REVIEW，人工放行后才进入下一步；
3. ``TestRunnerAgent`` 将 staging 落到工作区，用独立子进程跑 pytest；
4. ``review_report`` 只读 ``test_report.json``，给阶段 4 的评审节点提供证据。

测试失败时会保留最后 50 行真实输出，供定向重写使用。环境缺失、超时和测试代码
错误不会被混成一个模糊的“测试失败”。
"""

import ast
import contextlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET


DEFAULT_TEST_TIMEOUT = 60
DEFAULT_MAX_ROLLBACKS = 2
PIP_TIMEOUT = 300
PIP_RETRY_LOCK = 3
REWORK_LINES = 50
STAGE_DIRNAME = ".autflow/test_staging"

# 同一进程内并发跑多个测试节点时，pip 会同时改同一个 .venv，Windows 下直接
# [WinError 32]。进程内用线程锁串行化，跨进程再用 .venv/.installing.lock 兜底。
_PIP_LOCK = threading.Lock()
_PIP_LOCK_STALE = 900

# 命中这些字样时说明是“文件被占用/杀软扫描中”的瞬时冲突，值得重试而不是直接判失败。
_PIP_BUSY_MARKS = (
    "winerror 32",
    "being used by another process",
    "另一个程序正在使用此文件",
    "permission denied",
    "access is denied",
)


@contextlib.contextmanager
def _pip_guard(workspace, timeout=PIP_TIMEOUT):
    """串行化同一个工作区的装包动作：线程锁 + 跨进程锁文件。"""
    deadline = time.time() + max(30, int(timeout))
    wait = max(1, int(timeout))
    if not _PIP_LOCK.acquire(timeout=wait):
        raise RuntimeError("等待其他测试节点的依赖安装超过 %d 秒" % wait)
    lock_path = ""
    try:
        lock_path = os.path.join(os.path.abspath(workspace), ".venv.lock")
        while True:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, str(os.getpid()).encode("ascii", "ignore"))
                finally:
                    os.close(fd)
                break
            except FileExistsError:
                try:
                    age = time.time() - os.path.getmtime(lock_path)
                except OSError:
                    age = 0
                if age > _PIP_LOCK_STALE:
                    # 上一次进程异常退出留下的锁：超过 15 分钟视为失效。
                    try:
                        os.remove(lock_path)
                    except OSError:
                        pass
                    continue
                if time.time() > deadline:
                    raise RuntimeError(
                        "等待其他进程释放依赖安装锁超过 %d 秒：%s" % (wait, lock_path))
                time.sleep(0.5)
        yield
    finally:
        if lock_path:
            try:
                os.remove(lock_path)
            except OSError:
                pass
        _PIP_LOCK.release()


REPORT_NAME = "test_report.json"


def acceptance_spec(task):
    """把任务验收条款归一为稳定 ID：AC-1、AC-2……。

    规格出处仍原样保留，ID 用于测试函数名、JSON 报告和评审门之间的稳定关联。
    """
    criteria = list((task or {}).get("acceptance") or [])
    sources = list((task or {}).get("acceptance_sources") or [])
    out = []
    for i, text in enumerate(criteria):
        out.append({
            "id": "AC-%d" % (i + 1),
            "text": str(text),
            "source": str(sources[i]) if i < len(sources) else "",
        })
    return out


def acceptance_ids(task):
    return [item["id"] for item in acceptance_spec(task)]


def last_lines(text, limit=REWORK_LINES):
    lines = str(text or "").splitlines()
    return "\n".join(lines[-limit:])


_ERROR_LINE = re.compile(r"^(\w*(Error|Exception))\s*:\s*(.*)$")
_FAILED_LINE = re.compile(r"^(FAILED|ERROR)\s+(\S+)")


def failure_context(output, limit=40):
    """只截“失败现场”，不截尾部 N 行。

    pytest ``-q -rA`` 的尾部是大段 ``PASSED`` 摘要，真正的 traceback 在上面；
    只取 FAILURES 段里的 ``File "...", line N``、``E   ...``、``>`` 源码行，
    再补 ``FAILED`` 摘要行和最后一行统计。这样模型看到的是错在哪，而不是一片绿。
    """
    if isinstance(output, dict):
        text = (output.get("output") or output.get("output_tail")
                or output.get("stdout") or "")
    else:
        text = output or ""
    text = str(text)
    lines = [line.rstrip() for line in text.splitlines()]
    picked = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("E ") or stripped.startswith("E\t"):
            picked.append(line)
        elif 'File "' in stripped and ", line " in stripped:
            picked.append(line)
        elif stripped.startswith(">") and not stripped.startswith(">>"):
            picked.append(line)
        elif re.search(r"\.py:\d+:", stripped):
            picked.append(line)
        elif _FAILED_LINE.match(stripped):
            picked.append(line)
        elif stripped.startswith("=") and "FAILURES" in stripped:
            picked.append(line)
    if not picked:
        picked = [line for line in lines if "Error" in line or "assert" in line]
    if not picked:
        # 没有失败标记时才退到尾部；有 PASSED 成片说明这是“全绿摘要”，
        # 不能把它当成失败现场。
        if "PASSED" in text:
            return ""
        return "\n".join(lines[-50:])
    head = picked[:limit]
    last = lines[-1].strip() if lines else ""
    if last and last not in head:
        head = head[:max(0, limit - 1)] + [last]
    return "\n".join(head)


def error_signature(text, default="测试代码错误"):
    """从失败现场里提取最像“错误签名”的一行，如 AttributeError: 'function' ...。"""
    for line in str(text or "").splitlines():
        stripped = re.sub(r"^E\s+", "", line.strip())
        match = _ERROR_LINE.search(stripped)
        if match:
            return ("%s: %s" % (match.group(1), match.group(3).strip()))[:160]
    for line in str(text or "").splitlines():
        if _FAILED_LINE.match(line.strip()):
            return line.strip()[:160]
    return default


def _safe_name(value):
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "node"))[:80]


def stage_dir(workspace, node_id, attempt=1):
    root = os.path.abspath(workspace)
    path = os.path.join(root, *STAGE_DIRNAME.split("/"), _safe_name(node_id),
                        "attempt-%d" % max(1, int(attempt or 1)))
    if path != root and not path.startswith(root + os.sep):
        raise ValueError("staging 路径越界")
    return path


def _copy_workspace(source, destination):
    ignored = {".git", ".autflow", "__pycache__", "node_modules", ".venv", "venv"}

    def ignore(_dir, names):
        return [name for name in names if name in ignored or name.endswith(".pyc")]

    os.makedirs(os.path.dirname(destination), exist_ok=True)
    shutil.copytree(source, destination, ignore=ignore)


def _read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as stream:
        return stream.read()


def _write_text(path, text):
    """原子写文本，避免 Windows 上覆盖正在读的文件时报 EIO。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
    os.replace(tmp, path)


def _relative_file(root, rel):
    value = str(rel or "").replace("\\", "/")
    if not value or value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise ValueError("测试文件必须是工作区相对路径：%s" % value)
    parts = [part for part in value.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError("测试文件不能跳出工作区：%s" % value)
    root = os.path.abspath(root)
    target = os.path.abspath(os.path.join(root, *parts))
    if target != root and not target.startswith(root + os.sep):
        raise ValueError("测试文件路径越界：%s" % value)
    return target, "/".join(parts)


def _write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    os.replace(tmp, path)


def _write_manifest(stage, files, task, node):
    payload = {
        "node_id": node.get("id"),
        "task_id": node.get("task_id"),
        "acceptance": acceptance_spec(task),
        "files": files,
        "created_at": time.time(),
    }
    _write_json(os.path.join(stage, "manifest.json"), payload)
    return payload


def load_manifest(stage):
    path = os.path.join(stage, "manifest.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _acceptance_ids_from_text(text):
    ids = set()
    value = str(text or "")
    for pattern in (
        r"(?i)\bAC[-_ ]?(\d+)\b",
        r"(?:验收条款|验收点|acceptance)\s*[#＃:：]?\s*(\d+)",
    ):
        for match in re.finditer(pattern, value):
            ids.add("AC-%d" % int(match.group(1)))
    return ids


def scan_acceptance_map(sources, acceptance=None):
    """从真实测试源码提取“用例 → 验收 ID”映射。

    支持 ``test_ac3_register_success``、``test_ac_3`` 和
    ``# acceptance: AC-3``。也支持模块/函数 docstring 中的
    ``验收条款 #3`` 或 ``AC-3``；模块 docstring 只声明一个验收 ID 时，
    将它作为该文件测试函数的默认覆盖项。
    """
    acceptance = list(acceptance or [])
    mapping = {}
    for file_name, code in (sources or {}).items():
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        module_text = ast.get_docstring(tree, clean=False) or ""
        module_ids = _acceptance_ids_from_text(module_text)
        if len(acceptance) == 1 and acceptance[0].get("text") in module_text:
            module_ids.add(acceptance[0].get("id"))
        default_ids = module_ids if len(module_ids) == 1 else set()
        lines = code.splitlines()
        class_names = {}
        for class_node in ast.walk(tree):
            if not isinstance(class_node, ast.ClassDef):
                continue
            for child in class_node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    class_names[child] = class_node.name
        functions = [node for node in ast.walk(tree)
                     if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and node.name.startswith("test")]
        for node in functions:
            ids = set(default_ids)
            match = re.search(r"(?i)test_ac_?(\d+)(?:_|$)", node.name)
            if match:
                ids.add("AC-%d" % int(match.group(1)))
            function_text = ast.get_docstring(node, clean=False) or ""
            ids.update(_acceptance_ids_from_text(function_text))
            for item in acceptance:
                if item.get("text") and item.get("text") in function_text:
                    ids.add(item.get("id"))
            line_no = int(getattr(node, "lineno", 1))
            # 只认紧贴在函数上方的注释，不能把上一个用例的标记串到下一个用例。
            index = line_no - 2
            while index >= 0:
                stripped = lines[index].strip()
                if stripped.startswith("@"):
                    index -= 1
                    continue
                if not stripped.startswith("#"):
                    break
                ids.update(_acceptance_ids_from_text(stripped))
                for item in acceptance:
                    if item.get("text") and item.get("text") in stripped:
                        ids.add(item.get("id"))
                match = re.search(
                    r"(?i)#\s*acceptance\s*:\s*AC[-_ ]?(\d+)", stripped)
                if match:
                    ids.add("AC-%d" % int(match.group(1)))
                index -= 1
            ids = sorted(set(ids), key=lambda value: int(value.split("-")[1]))
            if ids:
                mapping.setdefault(file_name, []).append({
                    "case_id": node.name,
                    "qualified_name": (
                        "%s::%s" % (class_names[node], node.name)
                        if node in class_names else node.name
                    ),
                    "acceptance_ids": ids,
                    "line": line_no,
                })
    return mapping


def uncovered_acceptance(task, cases):
    covered = {
        item.get("acceptance_id")
        for item in (cases or [])
        if item.get("acceptance_id")
    }
    return [
        item for item in acceptance_spec(task)
        if item["id"] not in covered
    ]


def _python_files(root, limit=240):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name for name in dirnames
            if name not in {".git", ".autflow", "__pycache__", "node_modules", ".venv", "venv"}
        ]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace("\\", "/")
            out.append((rel, full))
            if len(out) >= limit:
                return out
    return out


def _local_module(root, module):
    parts = str(module or "").split(".")
    if not parts or not parts[0]:
        return False
    bases = ["", "src", "lib", "app"]
    for base in bases:
        rel = os.path.join(base, *parts) if base else os.path.join(*parts)
        if os.path.isfile(os.path.join(root, rel + ".py")):
            return True
        if os.path.isfile(os.path.join(root, rel, "__init__.py")):
            return True
        if os.path.isdir(os.path.join(root, rel)):
            return True
    # 测试常把 src/app 临时加入 sys.path；按文件基名识别这种本地导入。
    target = parts[0] + ".py"
    for _rel, full in _python_files(root):
        if os.path.basename(full) == target:
            return True
    return False


def validate_local_imports(code, workspace, prefixes=("src", "app", "lib"), strict=True):
    """返回代码里引用了、但工作区并不存在的本地模块名（如 src.services.user_service）。

    只校验以 ``prefixes`` 开头的跨包导入；相对导入、标准库、第三方库不在此处判定。
    """
    text = str(code or "")
    if not text.strip():
        return []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    bad = []
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            names = [node.module]
        for name in names:
            top = str(name).split(".")[0]
            if top not in prefixes:
                continue
            # 宽松模式：连父包都不存在时无法判断是“臆造”还是“还没生成”，先放过
            parent = ".".join(str(name).split(".")[:-1])
            if not strict and parent and not _local_module(workspace, parent):
                continue
            if not _local_module(workspace, name):
                bad.append(name)
    return sorted(set(bad))


def environment_preflight(workspace, extra_files=None):
    """用 AST + find_spec 检查导入，并区分语法错误与环境缺包。

    返回 ``missing_packages``、``parse_errors`` 和 ``imports``。缺包检查只关注
    非标准库、非工作区本地模块，避免把相对导入和项目包误报成第三方依赖。
    """
    # 当前测试以 staging 的 extra_files 为准；工作区里其它模块的测试不参与本次
    # import 判定，否则一个模块缺依赖会把并行模块全部误判为 FAILED_ENV。
    files = [
        (rel, full) for rel, full in _python_files(workspace)
        if not rel.startswith("tests/") and not os.path.basename(rel).startswith("test_")
    ]
    for rel, code in (extra_files or {}).items():
        files.append((rel, None))
    missing, parse_errors, imports = set(), [], []
    stdlib = getattr(sys, "stdlib_module_names", set())
    seen_paths = set()
    for rel, full in files:
        if rel in seen_paths:
            continue
        seen_paths.add(rel)
        try:
            code = extra_files[rel] if extra_files and rel in extra_files else _read_text(full)
            tree = ast.parse(code, filename=rel)
        except SyntaxError as exc:
            parse_errors.append({
                "file": rel,
                "line": exc.lineno or 0,
                "message": exc.msg or str(exc),
            })
            continue
        except OSError:
            continue
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                names = [node.module]
            for name in names:
                top = name.split(".")[0]
                imports.append({"file": rel, "module": name})
                if not top or top == "__future__" or top in stdlib:
                    continue
                if _local_module(workspace, top):
                    continue
                try:
                    found = importlib.util.find_spec(top)
                except (ImportError, ModuleNotFoundError, ValueError):
                    found = None
                if found is None:
                    missing.add(top)
    return {
        "ok": not missing and not parse_errors,
        "missing_packages": sorted(missing),
        "parse_errors": parse_errors,
        "imports": imports,
    }


def _materialize(stage, workspace, stage_manifest=None):
    manifest = stage_manifest or load_manifest(stage) or {}
    copied = []
    files = manifest.get("files") or []
    if not files:
        raise ValueError("staging 中没有可执行的测试文件")
    for rel in files:
        source, normalized = _relative_file(stage, rel)
        if not os.path.isfile(source):
            raise ValueError("staging 文件不存在：%s" % rel)
        target, _ = _relative_file(workspace, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(source, target)
        copied.append(normalized)
    return copied


def _kill_tree(proc):
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass


def _proc_env():
    """子进程环境：去掉密钥类变量，统一 UTF-8 输出。"""
    env = {
        key: value for key, value in os.environ.items()
        if not re.search(r"(?i)(api[_-]?key|token|secret|password|passwd|credential|authorization)", key)
        and not key.upper().startswith("AUTFLOW_LLM")
    }
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    return env


def _run_process(argv, cwd, timeout):
    env = _proc_env()
    kwargs = {
        "cwd": cwd,
        "env": env,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    started = time.time()
    proc = subprocess.Popen(argv, **kwargs)
    timed_out = False
    try:
        output, _ = proc.communicate(timeout=max(1, int(timeout)))
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            output, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            output = ""
    return {
        "code": proc.returncode,
        "output": output or "",
        "timeout": timed_out,
        "duration_ms": int((time.time() - started) * 1000),
    }


def venv_dir(workspace):
    """工作区级虚拟环境目录；跨平台统一放在工作区根下。"""
    return os.path.join(os.path.abspath(workspace), ".venv")


def venv_python(workspace):
    """返回工作区 .venv 的解释器路径；不存在返回空串。"""
    root = venv_dir(workspace)
    candidates = (
        [os.path.join(root, "Scripts", "python.exe"),
         os.path.join(root, "Scripts", "python")]
        if os.name == "nt" else
        [os.path.join(root, "bin", "python"),
         os.path.join(root, "bin", "python3")]
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    return ""


def ensure_venv(workspace, timeout=300):
    """确保工作区有可用的 .venv，返回 ``(python, created, error)``。

    Windows 用 ``Scripts/python.exe``，Linux/macOS 用 ``bin/python``；创建失败
    不抛异常，交给调用方转成 FAILED_ENV。
    """
    python = venv_python(workspace)
    if python:
        return python, False, ""
    root = venv_dir(workspace)
    try:
        os.makedirs(os.path.dirname(root), exist_ok=True)
        # 并发节点可能同时触发创建：同一时刻只允许一个线程/进程建 venv。
        with _pip_guard(workspace, timeout):
            python = venv_python(workspace)
            if python:
                return python, False, ""
            proc = subprocess.run(
                [sys.executable, "-m", "venv", root],
                cwd=workspace, env=_proc_env(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                timeout=max(30, int(timeout)),
            )
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        return "", False, "创建 .venv 失败：%s" % exc
    python = venv_python(workspace)
    if not python:
        return "", False, "创建 .venv 失败（未生成解释器，退出码 %s）：%s" % (
            proc.returncode, last_lines(proc.stdout or "", 10))
    return python, True, ""


def venv_has_module(python, module):
    """在目标解释器里探测模块是否可导入。"""
    if not python or not module:
        return False
    try:
        proc = subprocess.run(
            [python, "-c",
             "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec(%r) else 1)"
             % str(module)],
            env=_proc_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _module_name(package):
    """把 ``fastapi>=0.110`` / ``pydantic[email]`` 还原成可 import 的模块名。"""
    name = re.split(r"[=<>!~\[\] ]", str(package or "").strip(), 1)[0].strip()
    return name.replace("-", "_")


def _busy_text(text):
    low = str(text or "").lower()
    return any(mark in low for mark in _PIP_BUSY_MARKS)


def _pip_failure(error, installed, output="", skipped=None):
    return {"ok": False, "error": error, "output": output or "",
            "installed": installed, "skipped": skipped or []}


def pip_install(workspace, packages, timeout=PIP_TIMEOUT):
    """在 工作区 .venv 里静默安装包，返回 ``{ok, error, output, installed, skipped}``。

    并发安全：线程锁保证同一进程内只有一个装包动作，``.venv.lock`` 兜底跨进程；
    拿到锁后会重新探测，已经装上的包直接跳过，不重复装。
    """
    python = venv_python(workspace)
    if not python:
        return _pip_failure("工作区没有可用的 .venv", [])

    wanted, seen = [], set()
    for item in packages or []:
        name = str(item).strip()
        key = name.lower()
        if name and key not in seen:
            seen.add(key)
            wanted.append(name)
    if not wanted:
        return {"ok": True, "error": "", "output": "", "installed": [], "skipped": []}

    # 先无锁探测一遍：已存在的依赖不需要抢锁。
    pending = [name for name in wanted
               if not venv_has_module(python, _module_name(name))]
    skipped = [name for name in wanted if name not in pending]
    if not pending:
        return {"ok": True, "error": "", "output": "", "installed": [],
                "skipped": skipped}

    installed = []
    try:
        with _pip_guard(workspace, timeout):
            # 抢到锁后再探测一次：别的节点可能刚刚装完。
            todo = [name for name in pending
                    if not venv_has_module(python, _module_name(name))]
            skipped.extend(name for name in pending if name not in todo)
            for name in todo:
                output = ""
                for attempt in range(1, PIP_RETRY_LOCK + 1):
                    try:
                        proc = subprocess.run(
                            [python, "-m", "pip", "install", "--no-input", name, "-q"],
                            cwd=workspace, env=_proc_env(),
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace",
                            timeout=max(30, int(timeout)),
                        )
                    except subprocess.TimeoutExpired:
                        return _pip_failure(
                            "安装 %s 超过 %d 秒未完成" % (name, timeout),
                            installed, output, skipped)
                    except OSError as exc:
                        return _pip_failure(
                            "安装 %s 失败：%s" % (name, exc), installed, output, skipped)
                    output = proc.stdout or ""
                    if proc.returncode == 0:
                        break
                    if attempt < PIP_RETRY_LOCK and _busy_text(output):
                        # 文件被占用/杀软扫描：等一会儿重试，而不是立刻判死。
                        time.sleep(1.5 * attempt)
                        continue
                    return _pip_failure(
                        "安装 %s 失败（pip 退出码 %s）" % (name, proc.returncode),
                        installed, output, skipped)
                # 装完后必须再验一次：pip 退出码 0 不等于模块真的可导入。
                if not venv_has_module(python, _module_name(name)):
                    return _pip_failure(
                        "安装 %s 后仍无法导入模块 %s" % (name, _module_name(name)),
                        installed, output, skipped)
                installed.append(name)
    except RuntimeError as exc:
        return _pip_failure(str(exc), installed, "", skipped)

    return {"ok": True, "error": "", "output": "", "installed": installed,
            "skipped": skipped}


def _append_requirements(workspace, packages):
    """把自动安装成功的包追加到工作区 requirements.txt（按包名去重）。"""
    packages = [str(item).strip() for item in (packages or []) if str(item).strip()]
    if not packages:
        return ""
    path = os.path.join(os.path.abspath(workspace), "requirements.txt")
    lines = []
    if os.path.isfile(path):
        lines = [line.strip() for line in _read_text(path).splitlines() if line.strip()]
    have = {}
    for index, line in enumerate(lines):
        have[re.split(r"[=<>!~ ]", line, 1)[0].strip().lower()] = index
    for name in packages:
        key = re.split(r"[=<>!~ ]", name, 1)[0].strip().lower()
        if not key:
            continue
        if key in have:
            # 已记录过同名包：用新的版本约束覆盖旧行，保持位置不变。
            if lines[have[key]].strip() != name:
                lines[have[key]] = name
        else:
            have[key] = len(lines)
            lines.append(name)
    _write_text(path, "\n".join(lines).rstrip() + "\n")
    return path


_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]+")
_FRAME_RE = re.compile(r'File "([^"]+)"')
_COMPACT_FRAME_RE = re.compile(
    r"(?m)^\s*(.+?\.py):\d+(?::\s*in\b|\s+in\b|:)")


def normalize_signature(text, fallback=""):
    """把失败现场压成稳定的签名：首行异常 + 去掉内存地址，便于“同签名”判定。"""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    picked = ""
    for line in lines:
        clean = line[2:].strip() if line.startswith("E ") else line
        if re.search(r"[A-Za-z_]\w*(Error|Exception)\b", clean):
            picked = clean
            break
    if not picked and lines:
        picked = lines[0]
    picked = _ADDRESS_RE.sub("0x…", picked)
    picked = re.sub(r"\s+", " ", picked).strip()
    if not picked:
        picked = str(fallback or "未知失败").strip()
    return picked[:200]


def _src_symbols(workspace):
    """工作区 src/ 下的类名与顶层函数名，用于判断失败归属。"""
    names = set()
    root = os.path.join(workspace or "", "src")
    if not workspace or not os.path.isdir(root):
        return names
    for base, dirs, files in os.walk(root):
        dirs[:] = [item for item in dirs if item not in (".venv", ".autflow", "__pycache__")]
        for name in files:
            if not name.endswith(".py"):
                continue
            for line in _read_text(os.path.join(base, name)).splitlines():
                match = re.match(r"\s*(?:class|def)\s+([A-Za-z_]\w*)", line)
                if match:
                    names.add(match.group(1))
    return names


def _frame_owner(frame, workspace):
    normalized = str(frame or "").replace("\\", "/")
    parts = [part.lower() for part in normalized.split("/") if part]
    if any(part in (".venv", ".autflow", "site-packages", "__pycache__")
           for part in parts):
        return ""
    if "tests" in parts or os.path.basename(normalized).lower().startswith("test_"):
        return "test"
    if "src" in parts or "app" in parts:
        return "implementation"
    if not workspace:
        return ""
    root = os.path.abspath(workspace)
    path = (os.path.abspath(frame) if os.path.isabs(frame)
            else os.path.abspath(os.path.join(root, frame)))
    try:
        if os.path.commonpath((root, path)) == root and os.path.isfile(path):
            return "implementation"
    except ValueError:
        pass
    return ""


def failure_owner(detail, workspace=""):
    """按 traceback 帧与报错对象判断失败归属：implementation / test / 空串。

    判定顺序有讲究：先排除“只可能是测试写法问题”的报错（Flask 上下文、
    fixture 找不到），再按 DID NOT RAISE 判实现。traceback 同时包含测试
    调用帧和业务代码帧时，优先归属业务代码；只有测试帧而没有业务代码帧时
    才判为测试缺陷。否则导入业务模块时报错会被测试文件的导入帧掩盖。
    """
    text = str(detail or "")
    lowered = text.lower()
    # 测试环境/写法问题：Flask 应用上下文缺失、fixture 不存在。
    if "working outside of application context" in lowered:
        return "test"
    if re.search(r"fixture '[^']+' not found", lowered):
        return "test"
    # 期望抛异常但没抛：被调用方没有做校验，属实现缺陷。
    # （N10 那种“构造点放在 pytest.raises 外”的报错是 ValueError，不是 DID NOT RAISE。）
    if "did not raise" in lowered:
        return "implementation"
    frames = _FRAME_RE.findall(text) + _COMPACT_FRAME_RE.findall(text)
    frame_owners = [_frame_owner(frame, workspace) for frame in frames]
    if "implementation" in frame_owners:
        return "implementation"
    if "test" in frame_owners:
        return "test"
    # Pytest's compact failure summary uses tests/test_foo.py:LINE rather than
    # Python's `File "...", line ...` format; collection errors without a business
    # code frame are still test defects.
    if re.search(r"(?im)(?:^|[\\/])tests?[\\/][^:\n]+\.py:\d+(?::|\s|$)", text):
        return "test"
    symbols = _src_symbols(workspace)
    match = re.search(r"AttributeError:\s*'([A-Za-z_]\w*)' object has no attribute", text)
    if match and match.group(1) in symbols:
        return "implementation"
    if "AssertionError" in text or re.search(r"(?m)^E\s+assert ", text):
        # 断言表达式（含 where 子句）引用了 src/ 里的类或函数时，倾向实现缺陷。
        for name in re.findall(r"[A-Za-z_]\w*", text):
            if name in symbols:
                return "implementation"
    return ""


def _xml_cases(path, workspace=""):
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as stream:
            root = ET.parse(stream).getroot()
    except (ET.ParseError, OSError):
        return []
    cases = []
    for item in root.iter("testcase"):
        name = item.get("name") or "test_unknown"
        classname = item.get("classname") or ""
        file_name = item.get("file") or ""
        status = "passed"
        detail = ""
        trace = ""
        child = item.find("failure")
        if child is None:
            child = item.find("error")
        if child is not None:
            status = "failed"
            trace = (child.text or "").strip()
            detail = child.get("message") or (trace or "")[:1000]
        elif item.find("skipped") is not None:
            status = "skipped"
            detail = item.find("skipped").get("message") or ""
            child = item.find("skipped")
        acceptance_match = re.search(r"(?i)test_ac_?(\d+)(?:_|$)", name)
        owner = failure_owner((detail or "") + "\n" + (trace or ""), workspace) if status == "failed" else ""
        cases.append({
            "id": name if not classname else "%s::%s" % (classname, name),
            "case_id": name,
            "acceptance_id": ("AC-%d" % int(acceptance_match.group(1))
                              if acceptance_match else ""),
            "status": status,
            "file": file_name.replace("\\", "/"),
            "detail": detail,
            "traceback": trace,
            "owner": owner,
        })
    return cases


def _output_cases(output):
    cases = []
    pattern = re.compile(r"(?m)^(PASSED|FAILED|SKIPPED|ERROR)\s+([^\s]+)")
    for match in pattern.finditer(output or ""):
        nodeid = match.group(2)
        name = nodeid.rsplit("::", 1)[-1]
        file_name = nodeid.split("::", 1)[0]
        acceptance_match = re.search(r"(?i)test_ac_?(\d+)(?:_|$)", name)
        cases.append({
            "id": nodeid,
            "case_id": name,
            "acceptance_id": ("AC-%d" % int(acceptance_match.group(1))
                              if acceptance_match else ""),
            "status": {
                "PASSED": "passed", "FAILED": "failed",
                "SKIPPED": "skipped", "ERROR": "failed",
            }[match.group(1)],
            "file": file_name,
            "detail": "",
        })
    return cases


def build_report(task, cases, collect_errors=0, error_code="", extra=None):
    summary = {
        "passed": sum(item.get("status") == "passed" for item in cases),
        "failed": sum(item.get("status") == "failed" for item in cases),
        "skipped": sum(item.get("status") == "skipped" for item in cases),
        "collect_errors": int(collect_errors or 0),
    }
    coverage = []
    by_acceptance = {}
    for item in cases:
        acceptance_ids = item.get("acceptance_ids") or (
            [item.get("acceptance_id")] if item.get("acceptance_id") else [])
        for acceptance_id in acceptance_ids:
            if acceptance_id:
                by_acceptance.setdefault(acceptance_id, []).append(item)
    for item in acceptance_spec(task):
        linked = by_acceptance.get(item["id"]) or []
        coverage.append({
            "acceptance_id": item["id"],
            "status": "covered" if linked else "uncovered",
            "case_id": linked[0].get("case_id") if linked else "",
        })
    payload = {
        "summary": summary,
        "cases": cases,
        "coverage": coverage,
        "uncovered_acceptance": [
            item["acceptance_id"] for item in coverage
            if item["status"] != "covered"
        ],
    }
    failed = [item for item in cases if item.get("status") == "failed"]
    if failed:
        owners = [item.get("owner") for item in failed if item.get("owner")]
        # 只要有一条失败能定位到实现，就按实现缺陷处理，避免“实现 bug 反复重写测试”。
        if "implementation" in owners:
            payload["failure_owner"] = "implementation"
        else:
            # 归属不明时按测试缺陷处理，先重写测试，避免实现节点被空转回退；
            # 后端会对“同一签名连续两次仍失败”强制升级为一次实现回退。
            payload["failure_owner"] = "test"
            if not owners:
                payload["owner_uncertain"] = True
        payload["failure_signature"] = normalize_signature(
            failed[0].get("detail") or failed[0].get("traceback") or "")
    if error_code:
        payload["error_code"] = error_code
    if extra:
        payload.update(extra)
    return payload


def report_path(workspace, node=None):
    """每次测试报告的稳定落点；同时保留根目录 test_report.json 供通用查看。"""
    if node and node.get("id"):
        return os.path.join(workspace, ".autflow", "reports",
                            "%s.json" % _safe_name(node.get("id")))
    return os.path.join(workspace, REPORT_NAME)


def write_report(workspace, report, stage=None, node=None):
    target = os.path.join(workspace, REPORT_NAME)
    _write_json(target, report)
    if stage:
        _write_json(os.path.join(stage, REPORT_NAME), report)
    if node and node.get("id"):
        target = report_path(workspace, node)
        _write_json(target, report)
    return target


def _missing_module_text(output):
    match = re.search(
        r"(?:ModuleNotFoundError|ImportError):\s+No module named ['\"]([^'\"]+)['\"]",
        output or "",
    )
    return match.group(1).split(".")[0] if match else ""


def _env_runtime_package(output):
    """识别“运行期才发现缺包”的环境错误（如 starlette 的 TestClient）。

    2026-12-06 run 3986：pytest 收集成功，用例里 `fastapi.testclient`
    才抛 `RuntimeError: The starlette.testclient module requires the
    httpx2 package to be installed.`；退出码 4 被当测试缺陷反复重写。
    """
    text = output or ""
    match = re.search(r"requires the ([A-Za-z0-9_.\-]+) package", text)
    if match:
        return match.group(1)
    match = re.search(r"pip install ([A-Za-z0-9_.\-]+)", text)
    return match.group(1) if match else ""


def _test_error(output):
    if re.search(r"(?m)^E\s+(?:SyntaxError|IndentationError|NameError|AttributeError|"
                 r"ImportError|ModuleNotFoundError)\b", output or ""):
        return "FAILED_TEST"
    if re.search(r"(?m)^(?:SyntaxError|IndentationError|ImportError):", output or ""):
        return "FAILED_TEST"
    if re.search(r"(?im)^ERROR collecting|errors during collection|"
                 r"cannot import name|fixture ['\"].+['\"] not found", output or ""):
        return "FAILED_TEST"
    return ""


def _implementation_import_error(output):
    """识别错误发生在本地业务模块的导入阶段，而不是测试自身。"""
    text = output or ""
    error = re.search(r"(?m)^E\s+ImportError:\s+", text)
    if not error:
        return ""
    match = re.search(
        r"(?m)(?:^|[/\\])((?:src|app|lib)[/\\][^:\n]+):(\d+): "
        r"(?:in\s|ImportError|AttributeError|NameError)",
        text,
    )
    if match:
        return "%s 第 %s 行" % (match.group(1).replace("\\", "/"), match.group(2))
    return ""


def _env_result(workspace, stage, node, task, files, reason, extra=None):
    """环境类失败（缺包/建 venv 失败/装包失败）的统一返回：落报告、转人工。"""
    report = build_report(task or node, [], error_code="FAILED_ENV",
                          extra=extra or {})
    path = write_report(workspace, report, stage, node)
    return {
        "ok": False,
        "status": "FAILED_ENV",
        "error": {"code": "FAILED_ENV", "reason": reason, "retryable": False},
        "output": {
            "artifact": "test-v1", "passed": 0, "total": 0, "files": [],
            "test_files": files, "test_report": report,
            "test_report_path": path, "error_code": "FAILED_ENV",
            "env": extra or {},
        },
        "report": report,
    }


def execute_test_unit(workspace, stage, node, task=None, timeout=None):
    """落盘 staging 后执行 pytest，并无论成败都生成结构化报告。"""
    workspace = os.path.abspath(workspace)
    stage = os.path.abspath(stage)
    manifest = load_manifest(stage) or {}
    files = manifest.get("files") or []
    sources = {}
    for rel in files:
        try:
            full, _ = _relative_file(stage, rel)
        except ValueError:
            continue
        if os.path.isfile(full):
            sources[str(rel)] = _read_text(full)

    # 业务代码以工作区为准，待审测试以 staging 源码为准。
    preflight = environment_preflight(workspace, sources)
    if preflight["parse_errors"]:
        reason = "测试代码语法错误：%s 第 %s 行 %s" % (
            preflight["parse_errors"][0]["file"],
            preflight["parse_errors"][0]["line"],
            preflight["parse_errors"][0]["message"],
        )
        report = build_report(task or node, [],
                              collect_errors=len(preflight["parse_errors"]),
                              error_code="FAILED_TEST",
                              extra={"preflight": preflight})
        path = write_report(workspace, report, stage, node)
        return {
            "ok": False,
            "status": "FAILED_TEST",
            "error": {"code": "FAILED_TEST", "reason": reason, "retryable": False},
            "output": {
                "artifact": "test-v1", "passed": 0, "total": 0, "files": [],
                "test_files": files, "test_report": report,
                "test_report_path": path, "preflight": preflight,
                "error_code": "FAILED_TEST",
            },
            "report": report,
        }

    # 工作区级虚拟环境：每个运行一个 .venv，第三方依赖只装在这里，不污染宿主机。
    python_path, venv_created, venv_error = ensure_venv(workspace)
    env_info = {"venv": python_path, "created": venv_created,
                "installed": [], "requirements": ""}
    if venv_error:
        return _env_result(workspace, stage, node, task, files,
                           venv_error, {"preflight": preflight, "env": env_info})

    # preflight 用宿主机解释器扫描；只要 .venv 里已有同名包就不重复安装。
    missing = [
        name for name in preflight["missing_packages"]
        if not venv_has_module(python_path, name)
    ]
    if missing:
        install = pip_install(workspace, missing)
        env_info["installed"] = install.get("installed") or []
        env_info["skipped"] = install.get("skipped") or []
        if not install["ok"]:
            reason = "自动安装依赖失败：%s\n%s" % (
                install["error"], last_lines(install.get("output") or "", 12))
            return _env_result(workspace, stage, node, task, files, reason,
                               {"preflight": preflight, "env": env_info})
        env_info["requirements"] = _append_requirements(
            workspace, install["installed"]) or ""

    if not venv_has_module(python_path, "pytest"):
        install = pip_install(workspace, ["pytest"])
        env_info["installed"] = (env_info["installed"] or []) + (
            install.get("installed") or [])
        if not install["ok"]:
            reason = "在 .venv 中安装 pytest 失败：%s\n%s" % (
                install["error"], last_lines(install.get("output") or "", 12))
            return _env_result(workspace, stage, node, task, files, reason,
                               {"preflight": preflight, "env": env_info})
        env_info["requirements"] = _append_requirements(workspace, ["pytest"]) or ""

    try:
        copied = _materialize(stage, workspace, manifest)
    except (OSError, ValueError) as exc:
        report = build_report(task or node, [], collect_errors=1, error_code="FAILED_TEST")
        path = write_report(workspace, report, stage, node)
        return {
            "ok": False,
            "status": "FAILED_TEST",
            "error": {"code": "FAILED_TEST", "reason": str(exc), "retryable": False},
            "output": {
                "artifact": "test-v1", "passed": 0, "total": 0, "files": [],
                "test_files": files, "test_report": report,
                "test_report_path": path, "error_code": "FAILED_TEST",
            },
            "report": report,
        }

    timeout = int(timeout or node.get("test_timeout") or node.get("timeout")
                  or DEFAULT_TEST_TIMEOUT)
    junit_path = os.path.join(workspace, ".autflow", "junit-%s.xml" % _safe_name(node.get("id")))
    os.makedirs(os.path.dirname(junit_path), exist_ok=True)
    command = node.get("test_command") or ""
    runner = "pytest"
    source_mapping = scan_acceptance_map(sources, acceptance_spec(task or node))
    selected_tests = sorted({
        "%s::%s" % (file_name, entry.get("qualified_name") or entry["case_id"])
        for file_name, entries in source_mapping.items()
        for entry in entries
        if entry.get("acceptance_ids")
    })
    if command:
        argv = shlex.split(command) if isinstance(command, str) else list(command)
    else:
        # 强制用工作区 .venv 的解释器，保证依赖隔离、与 preflight 的判定一致。
        argv = [
            python_path, "-m", "pytest", "-q", "-rA",
            "--junitxml=" + junit_path,
        ]
        # 只运行明确映射到验收条款的用例；额外探索性测试不能反向拖垮验收节点。
        argv.extend(selected_tests or files)
    result = _run_process(argv, workspace, timeout)
    cases = _xml_cases(junit_path, workspace) or _output_cases(result["output"])
    by_case_id = {}
    for entries in source_mapping.values():
        for entry in entries:
            by_case_id.setdefault(entry["case_id"], list(entry["acceptance_ids"]))
    for case in cases:
        if not case.get("acceptance_id"):
            ids = by_case_id.get(case.get("case_id")) or []
            if ids:
                case["acceptance_id"] = ids[0]
                case["acceptance_ids"] = ids

    # 运行期才暴露的缺包错误：先自动安装一次再重跑；仍失败才判环境问题。
    env_package = _env_runtime_package(result["output"])
    if env_package and result["code"] in (1, 2, 4):
        install_error = ""
        try:
            pip_install(workspace, [env_package])
        except Exception as exc:
            install_error = str(exc)
        if not install_error:
            result = _run_process(argv, workspace, timeout)
            cases = _xml_cases(junit_path, workspace) or _output_cases(result["output"])
        else:
            result["output"] = (result["output"] or "") + (
                "\n[autflow] 自动安装 %s 失败：%s" % (env_package, install_error))

    code = result["code"]
    owner = ""
    if code == 1 and cases:
        owners = [case.get("owner") for case in cases
                  if case.get("status") == "failed" and case.get("owner")]
        if not owners:
            # junit 里没有可判定的帧时，用完整 pytest 输出兜底判一次。
            guess = failure_owner(result["output"], workspace)
            for case in cases:
                if case.get("status") == "failed":
                    case["owner"] = guess
            owners = [guess] if guess else []
        if "implementation" in owners:
            owner = "implementation"
        elif owners:
            owner = "test"
        else:
            # 归属不明时先按测试缺陷处理：宁可多写一次测试，
            # 也不要把实现节点拖进空转回退；后端会在同签名第二次失败时强制升级。
            owner = "test"
    error_code = ""
    reason = ""
    collect_errors = 0
    if result["timeout"]:
        error_code = "FAILED_TIMEOUT"
        reason = "测试执行超过 %d 秒，已强制终止进程树" % timeout
    elif code == 0 and not cases:
        error_code = "FAILED_TEST"
        reason = "pytest 退出码为 0，但没有收集到任何测试用例"
    elif code == 0:
        missing = uncovered_acceptance(task or node, cases)
        if missing:
            error_code = "FAILED_COVERAGE"
            reason = "有未验证的验收条款：%s" % "、".join(
                "%s（%s）" % (item["id"], item["text"]) for item in missing)
    elif _env_runtime_package(result["output"]):
        # 装过仍报运行时缺包：环境问题，转人工，绝不回退实现/重写测试。
        error_code = "FAILED_ENV"
        reason = "测试运行环境缺少 %s（已尝试自动安装）；%s" % (
            _env_runtime_package(result["output"]),
            last_lines(result["output"], 6),
        )
    elif code == 2:
        missing_module = _missing_module_text(result["output"])
        if missing_module:
            # 只有 pytest 的“收集阶段失败（退出码 2）+ 缺模块”才算环境问题；
            # 退出码 1 是断言/用例失败，绝不能当成环境阻断。
            error_code = "FAILED_ENV"
            reason = "缺少第三方包：%s（自动安装后仍导入失败，请检查包名或网络）" % missing_module
            collect_errors = max(
                len(re.findall(r"(?im)^ERROR collecting", result["output"])),
                1,
            )
        else:
            collect_errors = max(
                len(re.findall(r"(?im)^ERROR collecting", result["output"])),
                1,
            )
            implementation_error = _implementation_import_error(result["output"])
            if implementation_error:
                error_code = "FAILED_IMPORT"
                reason = "实现代码导入失败：%s；%s" % (
                    implementation_error, last_lines(result["output"], 6))
            else:
                error_code = _test_error(result["output"]) or "FAILED_TEST"
                reason = "测试收集失败：%s" % last_lines(result["output"], 6)
    elif code == 1 and _implementation_import_error(result["output"]):
        implementation_error = _implementation_import_error(result["output"])
        error_code = "FAILED_IMPORT"
        reason = "实现代码导入失败：%s；%s" % (
            implementation_error, last_lines(result["output"], 6))
    elif code == 1 and owner == "implementation":
        detail = next((case.get("detail") or case.get("traceback") or ""
                       for case in cases if case.get("status") == "failed"), "")
        error_code = "FAILED_ASSERTION"
        reason = "实现代码不满足验收（%s）：%s" % (
            "实现侧缺少字段/返回值不符合契约",
            normalize_signature(detail or result["output"]),
        )
    elif code == 1 and _test_error(result["output"]):
        error_code = "FAILED_TEST"
        reason = "测试代码自身错误：%s" % last_lines(result["output"], 6)
    elif code == 1 and owner == "test":
        # 断言红但归属是测试：不能回退实现，交给后端重写测试。
        detail = next((case.get("detail") or case.get("traceback") or ""
                       for case in cases if case.get("status") == "failed"), "")
        error_code = "FAILED_TEST"
        reason = "测试代码不满足实现契约（%s）：%s" % (
            "实现自身的校验/返回已改变，测试断言需同步",
            normalize_signature(detail or result["output"]),
        )
    elif code == 1:
        error_code = "FAILED_ASSERTION"
        reason = "测试断言失败（pytest 退出码 1）"
    else:
        error_code = "FAILED_TEST"
        reason = "pytest 异常退出（退出码 %s）" % code

    report = build_report(
        task or node, cases, collect_errors=collect_errors, error_code=error_code,
        extra={
            "command": " ".join(shlex.quote(part) for part in argv),
            "exit_code": code,
            "duration_ms": result["duration_ms"],
            "timeout": timeout,
            "runner": runner,
            "env": env_info,
            "selected_tests": selected_tests,
            "output_tail": last_lines(result["output"], REWORK_LINES),
            "uncovered_acceptance": [
                item["id"] for item in uncovered_acceptance(task or node, cases)
            ],
        },
    )
    path = write_report(workspace, report, stage, node)
    output = {
        "artifact": "test-v1",
        "summary": ("测试通过 %d/%d" % (report["summary"]["passed"],
                                         len(report["cases"]))
                    if not error_code else reason),
        "passed": report["summary"]["passed"],
        "total": len(report["cases"]),
        "failed": report["summary"]["failed"],
        "skipped": report["summary"]["skipped"],
        "collect_errors": report["summary"]["collect_errors"],
        "duration_ms": result["duration_ms"],
        "command": " ".join(argv),
        "output_tail": last_lines(result["output"], REWORK_LINES),
        "test_files": copied,
        "test_report": report,
        "test_report_path": path,
        "uncovered_acceptance": report["uncovered_acceptance"],
        "error_code": error_code,
    }
    return {
        "ok": not error_code,
        "status": "SUCCESS" if not error_code else error_code,
        "error": ({"code": error_code, "reason": reason, "retryable": False}
                  if error_code else None),
        "output": output,
        "report": report,
    }


def review_report(workspace, task=None, report_path=""):
    """阶段 4 评审入口：只读取 test_report.json 判断是否放行。"""
    path = report_path or os.path.join(workspace, REPORT_NAME)
    try:
        with open(path, "r", encoding="utf-8") as stream:
            report = json.load(stream)
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "output": {
                "artifact": "verify-v1",
                "merged": False,
                "summary": "无法读取结构化测试报告",
                "test_report_path": path,
                "blocking": [str(exc)],
            },
            "error": {"code": "E-REVIEW", "reason": "缺少可解析的 test_report.json：%s" % exc,
                      "retryable": False},
        }
    summary = report.get("summary") or {}
    failures = []
    if int(summary.get("failed") or 0):
        failures.append("存在 %d 条失败用例" % int(summary["failed"]))
    if int(summary.get("collect_errors") or 0):
        failures.append("存在 %d 条收集错误" % int(summary["collect_errors"]))
    uncovered = report.get("uncovered_acceptance") or []
    if not uncovered:
        uncovered = [
            item.get("acceptance_id") for item in (report.get("coverage") or [])
            if item.get("status") == "uncovered"
        ]
    expected_ids = acceptance_ids(task or {})
    covered_ids = {
        item.get("acceptance_id") for item in (report.get("coverage") or [])
        if item.get("status") == "covered"
    }
    missing_expected = [
        acceptance_id for acceptance_id in expected_ids
        if acceptance_id not in covered_ids
    ]
    uncovered = sorted(
        set(str(item) for item in (uncovered + missing_expected) if item),
        key=lambda value: (
            int(value.split("-")[1]) if re.fullmatch(r"AC-\d+", value) else 10 ** 9,
            value,
        ),
    )
    if uncovered:
        failures.append("有未验证的验收条款：" + "、".join(str(x) for x in uncovered))
    failed_cases = [
        item.get("id") or item.get("case_id")
        for item in (report.get("cases") or [])
        if item.get("status") == "failed"
    ]
    if failed_cases:
        failures.append("失败用例：" + "、".join(str(x) for x in failed_cases[:8]))
    if not (report.get("cases") or []) and not int(summary.get("passed") or 0):
        failures.append("结构化报告没有任何测试用例")
    passed = not failures
    output = {
        "artifact": "verify-v1",
        "merged": passed,
        "regression": "pass" if passed else "fail",
        "summary": "结构化测试报告通过，可以进入交付评审" if passed else "；".join(failures),
        "test_report_path": path,
        "report_summary": summary,
        "coverage": report.get("coverage") or [],
        "uncovered_acceptance": uncovered,
        "blocking": failures,
    }
    return {
        "ok": passed,
        "output": output,
        "error": None if passed else {
            "code": "E-REVIEW", "reason": "；".join(failures), "retryable": False,
        },
    }


_TEST_GEN_TOOLS = [
    {
        "name": "list_files",
        "description": "列出工作区文件。先读业务代码和现有测试，再生成测试。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "相对目录，默认根目录"},
        }, "required": []},
    },
    {
        "name": "read_file",
        "description": "读取工作区里的业务代码或已有测试。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
        }, "required": ["path"]},
    },
    {
        "name": "write_file",
        "description": "只写测试文件到 staging；完整可运行，不写业务代码。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"},
        }, "required": ["path", "content"]},
    },
    {
        "name": "finish",
        "description": "测试生成完成。files 只列真正写过的测试文件。",
        "parameters": {"type": "object", "properties": {
            "summary": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"}},
            "notes": {"type": "string"},
        }, "required": ["summary"]},
    },
]


_TEXT_LIMIT = 20000


def _business_context(workspace, limit=None):
    """把工作区 src/ 下的真实业务代码拼成 prompt 片段（带文件头，超长截断）。"""
    limit = int(limit or _TEXT_LIMIT)
    root = os.path.abspath(workspace)
    src = os.path.join(root, "src")
    if not os.path.isdir(src):
        return ""
    blocks, total = [], 0
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in ("__pycache__", ".git", ".autflow"))
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace("\\", "/")
            text = _read_text(full)
            if not text.strip():
                continue
            remain = limit - total
            if remain < 400:
                return "\n\n".join(blocks)
            if len(text) > remain - 200:
                text = text[:max(200, remain - 260)].rstrip() + "\n# …（内容过长已截断）"
            block = "### %s\n```python\n%s\n```" % (rel, text.rstrip())
            blocks.append(block)
            total += len(block)
            if total >= limit:
                return "\n\n".join(blocks)
    return "\n\n".join(blocks)


def _allowed_test_rel(rel):
    """落盘白名单：tests/ 或根目录下的 test_*.py；src/ 下的一律拒绝。"""
    rel = str(rel or "").replace("\\", "/").strip("/")
    if not rel or rel.startswith("src/") or "/../" in "/" + rel:
        return False
    name = rel.rsplit("/", 1)[-1]
    if not (name.startswith("test_") and name.endswith(".py")):
        return False
    return rel.startswith("tests/") or "/" not in rel


def _test_file_problem(text):
    """检查生成的测试文件是否可用；空串表示通过，否则返回原因。"""
    body = str(text or "")
    if len(body.strip()) < 40:
        return "内容过短"
    low = body.lower()
    if "placeholder" in low or "will be replaced" in low:
        return "包含 placeholder 占位内容"
    if "def test_" not in body:
        return "没有 def test_ 用例"
    if "__wrapped__" in body or ".__dict__" in body:
        return "包含违规写法 __wrapped__/__dict__（路由函数没有装饰器属性，必须按真实签名直调）"
    if "assert" not in body and "pytest.raises" not in body:
        return "没有断言"
    return ""


def _prune_foreign_files(stage, changed):
    """把 staging 里非 tests/test_*.py 的新增/改动文件删掉，返回被丢弃列表。"""
    rejected = []
    for path in sorted(changed or []):
        rel = str(path or "").replace("\\", "/")
        if not rel or _allowed_test_rel(rel):
            continue
        rejected.append(rel)
        try:
            full, _ = _relative_file(stage, rel)
        except ValueError:
            continue
        if os.path.isfile(full):
            try:
                os.remove(full)
            except OSError:
                pass
    return rejected


class TestGenAgent:
    """只生成测试到 staging，不跑 pytest、不改业务代码。"""

    name = "test-gen"

    def __init__(self, client, settings, workspace, log=None, ai_id=None):
        self.client = client
        self.settings = dict(settings or {})
        self.workspace = os.path.abspath(workspace)
        self.log = log or (lambda *_: None)
        self.ai_id = ai_id or None

    def _prompt(self, node, task, rework="", previous=""):
        criteria = acceptance_spec(task or node)
        code = _business_context(self.workspace)
        lines = [
            "你是 TestGenAgent，任务是为下面这段真实业务代码编写可执行的 pytest 单元测试。",
            "",
            "【被测业务代码全文】",
            code or "（工作区没有可读的业务代码；只能测标准库逻辑，不要臆造模块）",
            "",
            "【验收条件（AC）全文】",
        ]
        lines.extend("- %s：%s（出处：%s）" % (item["id"], item["text"], item["source"])
                     for item in criteria)
        lines.extend([
            "",
            "【强制要求】",
            "1. 必须生成完整、可执行的 pytest 代码；禁止输出 placeholder、TODO、"
            "空文件或只有 docstring 的文件。",
            "2. 每条验收至少一个测试函数：函数名写成 test_ac1_xxx，"
            "或在上方单独一行写 # acceptance: AC-1。",
            "3. 只能 import 上面业务代码里真实出现的模块、类名、函数名；"
            "严禁 import 未出现的 src.services.* 之类模块，也不要臆造函数。",
            "4. 只允许写入 tests/test_*.py（文件名以 test_ 开头、以 .py 结尾）；"
            "其它任何文件（README.md、__placeholder.txt 等）都会被直接丢弃。",
            "5. 一个用例只断言一个行为，覆盖正常、边界或异常路径；断言必须具体。",
            "6. 不得调用 run_command，不要修改 src/ 或业务代码；写完测试文件后调用 finish。",
            "7. 只使用标准库、pytest 和上面代码已经用到的依赖。",
            "8. 严禁使用 __wrapped__、__dict__、__globals__ 等装饰器/运行时属性；"
            "FastAPI 路由函数按真实签名直调（如 create_user(payload)），"
            "禁止假设 router.post 会包一层。",
            "9. 调用前先检查业务函数定义：若是 async def，调用会返回 coroutine，"
            "必须先 await 再断言；同步 pytest 用例使用 asyncio.run(async_func(...))，"
            "不能直接对 coroutine 做下标、比较或属性访问。",
            "10. 如果给出了“上一轮你写的测试代码”，本轮必须针对失败点改写，禁止原样重复。",
            "11. 禁止直接调用下划线开头的内部函数（如 _error、_ok、_respond）；"
            "要测响应就走公开入口。确实必须调用时，测试里要用 "
            "Flask 的 app.test_request_context() 或 app.app_context() 包住，"
            "否则会抛 Working outside of application context。",
            "12. 需要 pytest.raises 校验的构造/调用必须写在 with 块内部，"
            "不能先构造对象再断言——实现可能在构造时就抛异常，"
            "写在外面会让测试报错而不是断言。",
            "13. 验收条款是图片/占位、没有可执行语义时（含 ![..](..)、"
            "page-..-image、只有图注或“满足某职责”的句子），"
            "不得自行发明字段名或校验规则；该用例写成 "
            "@pytest.mark.skip(reason=\"AC 待明确\") 并原样保留该 AC 的标题。",
        ])
        if previous:
            lines.extend([
                "",
                "## 上一轮你写的测试代码（禁止原样重复，必须修正）",
                "```python",
                previous[:8000],
                "```",
            ])
        if rework:
            lines.extend(["", "## 上一轮真实失败现场（只含失败段，必须针对性修正）", rework])
        lines.append("")
        lines.append("任务类型：verification；节点：%s；任务：%s"
                     % (node.get("name") or node.get("id"),
                        task.get("title") or node.get("name")))
        return "\n".join(lines)

    def _previous_test_code(self, node, attempt):
        """读取上一轮 staging 里的测试文件，作为“禁止原样重复”的对照。"""
        if attempt <= 1:
            return ""
        prev = stage_dir(self.workspace, node.get("id"), attempt - 1)
        if not os.path.isdir(prev):
            return ""
        best = ""
        for folder in ("tests", ""):
            base = os.path.join(prev, folder) if folder else prev
            if not os.path.isdir(base):
                continue
            for name in sorted(os.listdir(base)):
                full = os.path.join(base, name)
                if os.path.isfile(full) and name.startswith("test_") and name.endswith(".py"):
                    text = _read_text(full)
                    if len(text) > len(best):
                        best = text
        return best

    def generate(self, node, ctx):
        attempt = int(ctx.get("attempt") or 1)
        previous = self._previous_test_code(node, attempt)
        stage = stage_dir(self.workspace, node.get("id"), attempt)
        if os.path.isdir(stage):
            shutil.rmtree(stage)
        _copy_workspace(self.workspace, stage)
        staged_ws = _WorkspaceAdapter(stage)
        task = ctx.get("task") or {}
        rework = ctx.get("rework_context") or ""
        tool = _ToolGenAdapter(
            self.client, self.settings, staged_ws, log=self.log, ai_id=self.ai_id,
            tools=_TEST_GEN_TOOLS,
            system_prompt=self._prompt(node, task, rework, previous),
            allow_commands=False, run_tests=False, temperature=0.7,
        )
        before = staged_ws.snapshot()
        raw = tool.run(node, ctx)
        after = staged_ws.snapshot()
        changed = [
            path for path, meta in after.items()
            if before.get(path, {}).get("sha256") != meta.get("sha256")
        ]
        files = []
        rejected = []
        allowed = {str(item).replace("\\", "/") for item in (task.get("files") or [])}
        reported = {
            str(path).replace("\\", "/")
            for path in ((raw.get("output") or {}).get("files") or [])
        }
        # 白名单：只接受 tests/test_*.py。模型顺手写的其它文件从 staging 里删掉，
        # 既不进 manifest，也不会被 materialize 到工作区。
        rejected = _prune_foreign_files(stage, changed)
        if rejected:
            self.log("丢弃非测试文件：%s" % "、".join(rejected[:6]))
        # 模型可能原样重写工作区里已有的测试文件。staging 是隔离副本，只要 finish
        # 明确列出了该测试文件且副本存在，就应当可审查，不能因内容未变而当作空产出。
        candidates = set(changed) | reported | allowed
        for candidate in sorted(candidates):
            try:
                full, rel = _relative_file(stage, candidate)
            except ValueError:
                continue
            if not _allowed_test_rel(rel) or not os.path.isfile(full):
                continue
            problem = _test_file_problem(_read_text(full))
            if problem:
                rejected.append("%s（%s）" % (rel, problem))
                continue
            files.append(rel)
        if not files:
            raw_output = raw.get("output") or {}
            details = []
            if raw_output.get("steps"):
                details.append("模型执行 %s 步" % raw_output["steps"])
            if rejected:
                details.append("丢弃/不合格：%s" % "、".join(rejected[:6]))
            if raw_output.get("missing_files"):
                details.append("缺少 %s" % "、".join(raw_output["missing_files"]))
            elif raw_output.get("summary"):
                details.append(str(raw_output["summary"])[:240])
            return {
                "ok": False,
                "output": {
                    "artifact": "test-v1", "passed": 0, "total": 0,
                    "files": [], "test_files": [],
                    "steps": raw_output.get("steps") or 0,
                    "missing_files": raw_output.get("missing_files") or [],
                    "model_message": raw_output.get("model_message") or "",
                    "transcript": raw_output.get("transcript") or [],
                },
                "error": {
                    "code": "FAILED_TEST",
                    "reason": raw.get("error", {}).get("reason")
                    or "TestGenAgent 没有写入任何测试文件"
                    + ("（%s）" % "；".join(details) if details else ""),
                    "retryable": False,
                },
            }
        manifest = _write_manifest(stage, files, task, node)
        sources = {}
        for rel in files:
            full, normalized = _relative_file(stage, rel)
            sources[normalized] = _read_text(full)
        mapping = scan_acceptance_map(sources, acceptance_spec(task or node))
        cases = []
        for rel, entries in mapping.items():
            for entry in entries:
                for acceptance_id in entry["acceptance_ids"]:
                    cases.append({
                        "acceptance_id": acceptance_id,
                        "case_id": entry["case_id"],
                        "file": rel,
                    })
        staged_code = [
            {"path": rel, "code": sources[rel][:120000]}
            for rel in files[:12]
        ]
        missing = uncovered_acceptance(task or node, cases)
        if missing:
            missing_ids = [item["id"] for item in missing]
            return {
                "ok": False,
                "output": {
                    "artifact": "test-v1",
                    "summary": "测试代码缺少验收映射",
                    "passed": 0,
                    "total": len(cases),
                    "files": [],
                    "test_files": files,
                    "test_stage": stage,
                    "staged_code": staged_code,
                    "acceptance_map": mapping,
                    "acceptance": manifest.get("acceptance") or [],
                    "uncovered_acceptance": missing_ids,
                },
                "error": {
                    "code": "FAILED_COVERAGE",
                    "reason": "有未验证的验收条款：%s。测试函数名必须包含 test_acN_，"
                              "或在函数上方写 # acceptance: AC-N"
                              % "、".join(missing_ids),
                    "retryable": False,
                },
            }
        output = {
            "artifact": "test-v1",
            "summary": "已生成 %d 个测试文件，等待人工审查" % len(files),
            "passed": 0,
            "total": len(cases),
            "files": [],
            "test_files": files,
            "test_stage": stage,
            "staged_code": staged_code,
            "acceptance_map": mapping,
            "acceptance": manifest.get("acceptance") or [],
            "uncovered_acceptance": [item["id"] for item in missing],
            "generation_notes": (raw.get("output") or {}).get("summary") or "",
        }
        return {"ok": True, "output": output, "error": None}

    def run(self, node, ctx):
        return self.generate(node, ctx)


class TestRunnerAgent:
    """人工放行后，把 staging 落盘并调用独立 pytest 子进程。"""

    name = "test-runner"

    def __init__(self, workspace, log=None):
        self.workspace = os.path.abspath(workspace)
        self.log = log or (lambda *_: None)

    def run(self, node, ctx):
        stage = ctx.get("test_stage") or (node.get("output") or {}).get("test_stage")
        if not stage or not os.path.isdir(stage):
            return {
                "ok": False,
                "output": {"artifact": "test-v1", "passed": 0, "total": 0, "files": []},
                "error": {"code": "FAILED_TEST", "reason": "找不到已审查的测试 staging",
                          "retryable": False},
            }
        self.log("执行经人工放行的测试 staging：%s" % stage)
        return execute_test_unit(
            self.workspace, stage, node, ctx.get("task") or {},
            timeout=ctx.get("test_timeout"),
        )


class TestReviewAgent:
    """评审节点的结构化报告门。"""

    name = "test-review"

    def __init__(self, workspace):
        self.workspace = os.path.abspath(workspace)

    def run(self, node, ctx):
        path = ctx.get("test_report_path") or ""
        return review_report(self.workspace, ctx.get("task") or node, path)


class _WorkspaceAdapter:
    """staging 工作区适配层，复用 ToolAgent 的文件工具但限制在 staging 根内。"""

    def __init__(self, root):
        from tool_agent import Workspace
        self._workspace = Workspace(root)
        self.root = self._workspace.root

    def ensure(self):
        self._workspace.ensure()
        return self

    def safe_path(self, rel):
        return self._workspace.safe_path(rel)

    def write(self, rel, content):
        return self._workspace.write(rel, content)

    def read(self, rel, limit=400 * 1024):
        return self._workspace.read(rel, limit)

    def list(self, base="", depth=2):
        return self._workspace.list(base, depth)

    def snapshot(self):
        return self._workspace.snapshot()

    def run(self, command, timeout=60):
        raise ValueError("TestGenAgent 阶段禁止执行命令")


class _ToolGenAdapter:
    """按需导入 ToolAgent，避免 test_unit 与 server 之间形成循环依赖。"""

    def __new__(cls, *args, **kwargs):
        from tool_agent import ToolAgent
        return ToolAgent(*args, **kwargs)
