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
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

try:
    import contract as _contract_mod
except Exception:  # pragma: no cover - 单文件加载时允许无契约模块
    _contract_mod = None


DEFAULT_TEST_TIMEOUT = 60
# Python modules expose these attributes through the interpreter rather than
# declaring them in source. They must not be rejected as invented interfaces.
_MODULE_INTRINSIC_ATTRS = {
    "__file__", "__name__", "__package__", "__path__", "__spec__",
    "__loader__", "__cached__", "__doc__", "__dict__", "__builtins__",
    "__annotations__",
}
# 第 N 次失败时熔断，因此 3 表示允许两轮真实实现修复，第三次仍失败再转人工。
DEFAULT_MAX_ROLLBACKS = 3
# 放宽档：允许最多 40% 的验收条款暂时没有"非跳过"的执行用例。
# 0 表示严格（一条没覆盖就判失败）；0.4 意味着 2 条 AC 仍严格，5 条 AC 允许 2 条缺口，
# 10 条 AC 允许 4 条缺口。目的是先让项目跑通，覆盖缺口以报告的 uncovered_acceptance 留痕。
COVERAGE_GAP_TOLERANCE = 0.4
# 这些字样的跳过用例不算"没覆盖"：浏览器/DOM/人工验证类验收在 Node/无头环境里
# 本来就没法自动执行，要求它必须有非跳过用例只会让所有前端项目永远失败。
MANUAL_VERIFY_HINTS = ("人工验证", "浏览器人工", "browser-only", "browser only",
                       "manual verification", "manual verify")
# 整次依赖安装的总时限。默认 120 秒：每个镜像最多尝试 PIP_ATTEMPT_TIMEOUT 秒，
# 失败就快速换下一个镜像，避免坏掉的源（例如 files.pythonhosted.org 连接卡死）
# 把一次测试自测硬卡 5 分钟。可用 AUTFLOW_PIP_TIMEOUT 覆盖。
PIP_TIMEOUT = int(os.environ.get("AUTFLOW_PIP_TIMEOUT") or 120)
PIP_ATTEMPT_TIMEOUT = 40
PIP_RETRY_LOCK = 3
# 镜像顺序：先用国内镜像，最后回退默认 PyPI。可用 AUTFLOW_PIP_INDEX_URLS 覆盖，
# 逗号分隔；环境里已有 PIP_INDEX_URL 时优先使用它后面再跟默认兜底。
PIP_INDEX_URLS = (
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple",
    "https://pypi.org/simple",
)
REWORK_LINES = 50
STAGE_DIRNAME = ".autflow/test_staging"

# 同一进程内并发跑多个测试节点时，pip 会同时改同一个 .venv，Windows 下直接
# [WinError 32]。进程内用线程锁串行化，跨进程再用 .venv/.installing.lock 兜底。
_PIP_LOCK = threading.Lock()
# 装包总时限现在是 PIP_TIMEOUT（默认 120 秒），锁文件超过 3 分钟未释放
# 基本就是上一次进程异常退出留下的，不必再等满 15 分钟。
_PIP_LOCK_STALE = 180
_ATOMIC_REPLACE_LOCK = threading.Lock()

# 命中这些字样时说明是“文件被占用/杀软扫描中”的瞬时冲突，值得重试而不是直接判失败。
_PIP_BUSY_MARKS = (
    "winerror 32",
    "being used by another process",
    "另一个程序正在使用此文件",
    "permission denied",
    "access is denied",
)

# pip 在失败/超时后会在临时目录留下这些半成品；绝不能把它们当项目源码扫描或复制。
_PIP_TEMP_PREFIXES = (
    "pip-install-",
    "pip-build-",
    "pip-unpack-",
    "pip-ephem-wheel-cache-",
    "pip-req-build-",
    "pip-modern-metadata-",
)


def _is_pip_temp_name(name):
    return str(name or "").startswith(_PIP_TEMP_PREFIXES)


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


# 人工/浏览器验证类跳过：不假装“通过”，但也不按“未覆盖”把节点判死，
# 而是在报告与交付页里显式标成 manual（待人工验证），由人确认。
MANUAL_SKIP_HINTS = MANUAL_VERIFY_HINTS + (
    "浏览器", "browser", "devtools", "playwright", "selenium",
    "viewport", "视口", "人工验收", "人工检查", "待人工", "人工确认", "manual",
)


def _norm_rel_path(value):
    rel = str(value or "").replace("\\", "/").strip()
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def _task_test_files(task):
    files = []
    for item in ((task or {}).get("files") or []):
        rel = _norm_rel_path(item)
        if rel and rel not in files:
            files.append(rel)
    return files


def _file_matches_task_files(rel, task):
    """判断一个测试文件是否属于任务的声明范围。

    task.files 为空或 rel 缺失时返回 True（保持旧的全量行为）。
    支持精确路径、同名文件以及 `tests/test_m7.py` 覆盖
    `tests/test_m7_ac1.py`、`tests/m7.test.mjs` 覆盖 `tests/m7.ac1.test.mjs`
    这类按模块派生的文件名。
    """
    declared = _task_test_files(task)
    if not declared:
        return True
    rel = _norm_rel_path(rel)
    if not rel:
        return True
    low = rel.lower()
    base = low.rsplit("/", 1)[-1]
    for item in declared:
        item_low = item.lower()
        item_base = item_low.rsplit("/", 1)[-1]
        if low == item_low or low.endswith("/" + item_low):
            return True
        if base == item_base:
            return True
        stem = re.sub(r"\.(?:test|spec)$", "", re.sub(
            r"\.(?:py|js|mjs|cjs|ts|mts|cts)$", "", item_base))
        if not stem:
            continue
        if base == stem + ".py" or base == stem + ".mjs" or base == stem + ".js":
            return True
        if base.startswith(stem + "_") or base.startswith(stem + "."):
            return True
    return False


def _case_matches_task_files(case, task):
    return _file_matches_task_files((case or {}).get("file"), task)


def _task_scoped_cases(cases, task):
    return [case for case in (cases or []) if _case_matches_task_files(case, task)]


def _task_scoped_sources(sources, task):
    """只保留属于本任务声明测试文件的源码；没有任何匹配时回退全量。"""
    items = list((sources or {}).items())
    scoped = [(rel, text) for rel, text in items
              if _file_matches_task_files(rel, task)]
    return dict(scoped or items)


def is_manual_verification_case(case):
    if not isinstance(case, dict) or case.get("status") != "skipped":
        return False
    text = " ".join(str(case.get(key) or "") for key in (
        "case_id", "name", "id", "detail", "traceback"))
    low = text.lower()
    return any(hint in text or hint in low for hint in MANUAL_SKIP_HINTS)


def last_lines(text, limit=REWORK_LINES):
    lines = str(text or "").splitlines()
    return "\n".join(lines[-limit:])


_ERROR_LINE = re.compile(r"^(\w*(Error|Exception))\s*:\s*(.*)$")
_FAILED_LINE = re.compile(r"^(FAILED|ERROR)\s+(\S+)")


_LOCATION_RE = re.compile(
    r"(?<![\w])((?:file:///)?(?:[A-Za-z]:[\\/])?[^\"'\s()<>]+?\.(?:py|mjs|js|ts|mts|cts)):(\d+)(?::\d+)?")


def _failing_test_source(workspace, text):
    """从失败堆栈里找到指向测试文件的 (绝对路径, 相对路径, 行号)；找不到返回 None。"""
    root = os.path.abspath(str(workspace or ""))
    if not root:
        return None
    for match in reversed(list(_LOCATION_RE.finditer(str(text or "")))):
        name = match.group(1)
        line = int(match.group(2))
        if name.startswith("file:///"):
            name = name[len("file:///"):]
        name = name.replace("\\", "/")
        path = (name if os.path.isabs(name) or re.match(r"^[A-Za-z]:", name)
                else os.path.join(root, name))
        try:
            if not os.path.isfile(path):
                continue
            rel = os.path.relpath(path, root).replace("\\", "/")
        except (OSError, ValueError):
            continue
        if "test" not in rel.lower():
            continue
        return path, rel, line
    return None


def _source_window(path, line, radius=10, limit=4000):
    """截取失败行的上下文源码，带行号，便于模型精确定位。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            lines = [item.rstrip("\r\n") for item in stream]
    except OSError:
        return ""
    start = max(1, line - radius)
    end = min(len(lines), line + radius)
    body = "\n".join("%4d| %s" % (i, lines[i - 1]) for i in range(start, end + 1))
    return body[:limit]


def failure_excerpts(workspace, text, radius=10, limit=4000):
    """失败堆栈指向的测试源码片段（断言行上下文），供实现节点定向修复。"""
    found = _failing_test_source(workspace, text)
    if not found:
        return ""
    path, rel, line = found
    window = _source_window(path, line, radius=radius, limit=limit)
    if not window:
        return ""
    return "【失败测试源码】%s:%d\n%s" % (rel, line, window)


def failure_context(output, workspace=None, limit=40):
    """只截“失败现场”，不截尾部 N 行。

    pytest ``-q -rA`` 的尾部是大段 ``PASSED`` 摘要，真正的 traceback 在上面；
    只取 FAILURES 段里的 ``File "...", line N``、``E   ...``、``>`` 源码行，
    再补 ``FAILED`` 摘要行和最后一行统计。这样模型看到的是错在哪，而不是一片绿。

    给了 ``workspace`` 时再附上失败堆栈指向的测试源码片段：实现节点返工时
    只看到报错尾部，不知道测试断言了什么，容易按设计文档整篇重生成、
    把同一个错误原样写回来。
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
    context = "\n".join(head)
    excerpt = failure_excerpts(workspace, text) if workspace else ""
    if excerpt:
        context = context + "\n\n" + excerpt
    return context[:6000]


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
        return [
            name for name in names
            if name in ignored or _is_pip_temp_name(name) or name.endswith(".pyc")
        ]

    os.makedirs(os.path.dirname(destination), exist_ok=True)
    shutil.copytree(source, destination, ignore=ignore)


def _read_text(path):
    with open(path, "r", encoding="utf-8", errors="replace") as stream:
        return stream.read()


def _write_text(path, text):
    """原子写文本，避免 Windows 上覆盖正在读的文件时报 EIO。"""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".%s-" % os.path.basename(path),
                               suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        with _ATOMIC_REPLACE_LOCK:
            os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass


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
    folder = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".%s-" % os.path.basename(path),
                               suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        with _ATOMIC_REPLACE_LOCK:
            os.replace(tmp, path)
    finally:
        try:
            os.remove(tmp)
        except FileNotFoundError:
            pass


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


FROZEN_TESTS_REL = ".autflow/frozen_tests.json"


def _frozen_registry_path(workspace):
    return os.path.join(os.path.abspath(workspace), *FROZEN_TESTS_REL.split("/"))


def _load_frozen_registry(workspace):
    path = _frozen_registry_path(workspace)
    if not os.path.isfile(path):
        return {"files": {}}
    try:
        with open(path, "r", encoding="utf-8") as stream:
            value = json.load(stream)
        if isinstance(value, dict) and isinstance(value.get("files"), dict):
            return value
    except (OSError, ValueError):
        pass
    return {"files": {}}


def _frozen_task_paths(registry, task, fallback=True):
    """按任务声明的测试文件，找出冻结记录中实际对应的文件。

    一个验收任务常声明 ``tests/test_m4.py``，而冻结时 TestGenAgent 会按
    验收条款拆成 ``tests/test_m4_ac1.py``、``tests/test_m4_ac2.py``。
    直接用声明路径查 registry 会误报“测试未冻结”，导致后续实现无论怎么
    修都过不了测试节点。找不到任何匹配时才保留声明路径，让“真的未冻结”
    仍然能被报告出来。
    """
    entries = (registry or {}).get("files") or {}
    declared = _task_test_files(task)
    if declared:
        matched = sorted(rel for rel in entries
                         if _file_matches_task_files(rel, task))
        if matched:
            return matched
        return declared if fallback else []
    return sorted(entries)


def frozen_task_files(workspace, task):
    """返回任务对应的冻结测试相对路径列表（没有匹配时为空）。"""
    registry = _load_frozen_registry(workspace)
    return _frozen_task_paths(registry, task, fallback=False)


def freeze_test_files(workspace, stage, node):
    """把测试从 staging 落到工作区，并记录不可静默修改的哈希。"""
    manifest = load_manifest(stage) or {}
    files = [str(rel) for rel in (manifest.get("files") or []) if str(rel).strip()]
    if not files:
        raise ValueError("测试 staging 没有登记任何测试文件")
    _materialize(stage, workspace, manifest)
    registry = _load_frozen_registry(workspace)
    new_paths = set()
    for rel in files:
        _full, clean = _relative_file(workspace, rel)
        new_paths.add(clean)
    # 同一任务重新冻结时，旧的按 AC 派生测试（如 test_m2_ac1.py 被重命名为
    # test_m2.py）如果还留在 registry/工作区里，下游会继续运行已经作废的文件。
    # 只清理同 task_id 且不在本次落盘清单中的条目与文件。
    task_id = str(node.get("task_id") or "")
    if task_id:
        for old_rel in list(registry["files"]):
            entry = registry["files"].get(old_rel) or {}
            if str(entry.get("task_id") or "") != task_id:
                continue
            try:
                old_full, old_clean = _relative_file(workspace, old_rel)
            except ValueError:
                continue
            if old_clean in new_paths:
                continue
            registry["files"].pop(old_rel, None)
            try:
                if os.path.isfile(old_full):
                    os.remove(old_full)
            except OSError:
                pass
    recorded = []
    for rel in files:
        full, clean = _relative_file(workspace, rel)
        if not os.path.isfile(full):
            raise ValueError("冻结测试未写入工作区：%s" % rel)
        text = _read_text(full)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        registry["files"][clean] = {
            "sha256": digest,
            "node_id": node.get("id"),
            "task_id": node.get("task_id"),
            "frozen_at": round(time.time(), 6),
            "lines": text.count("\n") + 1,
        }
        recorded.append({"path": clean, "sha256": digest,
                         "lines": text.count("\n") + 1})
    registry["updated_at"] = round(time.time(), 6)
    _write_json(_frozen_registry_path(workspace), registry)
    return {"ok": True, "files": recorded, "registry": FROZEN_TESTS_REL}


def discard_task_frozen_tests(workspace, task):
    """作废某个任务的冻结测试：删除旧文件与登记项，供实现后重新生成。

    删除范围只限于该任务声明/登记的测试，不会碰实现源码，也不会碰其它任务
    的冻结测试；新测试生成并再次 freeze_test_files 后恢复不可静默修改约束。
    """
    registry = _load_frozen_registry(workspace)
    entries = registry.get("files") or {}
    removed = []
    task_id = str((task or {}).get("id") or "")
    for rel in list(entries):
        same_task = _file_matches_task_files(rel, task or {})
        same_id = task_id and str((entries.get(rel) or {}).get("task_id") or "") == task_id
        if not (same_task or same_id):
            continue
        entries.pop(rel, None)
        removed.append(rel)
        try:
            full, _clean = _relative_file(workspace, rel)
            if os.path.isfile(full):
                os.remove(full)
        except (OSError, ValueError):
            pass
    if removed:
        registry["updated_at"] = round(time.time(), 6)
        _write_json(_frozen_registry_path(workspace), registry)
    return removed


def frozen_test_changes(workspace, task, registry_workspace=None):
    """返回给定目录与冻结记录不一致的测试文件；无冻结记录时不做断言。"""
    registry = _load_frozen_registry(registry_workspace or workspace)
    if not registry.get("files"):
        return []
    paths = _frozen_task_paths(registry, task, fallback=True)
    paths = [path for path in paths if path.lower().endswith(
        (".py", ".js", ".mjs", ".cjs"))] or list(registry["files"].keys())
    changed = []
    for rel in paths:
        try:
            full, clean = _relative_file(workspace, rel)
        except ValueError:
            changed.append({"path": rel, "reason": "路径非法"})
            continue
        expected = registry["files"].get(clean)
        if not expected:
            changed.append({"path": clean, "reason": "测试未冻结"})
            continue
        if not os.path.isfile(full):
            changed.append({"path": clean, "reason": "冻结测试被删除"})
            continue
        actual = hashlib.sha256(_read_text(full).encode("utf-8")).hexdigest()
        if actual != expected.get("sha256"):
            changed.append({"path": clean, "reason": "冻结测试被修改"})
    return changed


def prepare_frozen_test_stage(workspace, node, task, source_root=None):
    """为冻结测试创建执行 staging：源码来自候选快照，测试只来自冻结记录。"""
    workspace = os.path.abspath(workspace)
    source = os.path.abspath(source_root or workspace)
    files = frozen_task_files(workspace, task)
    if not files:
        raise ValueError("任务没有可执行的冻结测试文件")
    available = []
    for path in files:
        if os.path.isfile(os.path.join(source, *path.split("/"))):
            available.append(path)
            continue
        # 候选快照通常包含完整工作区；个别旧候选没有带测试文件时，至少从
        # 活工作区补齐冻结测试，否则代码节点修复后测试永远无法执行。
        if os.path.isfile(os.path.join(workspace, *path.split("/"))):
            available.append(path)
    if not available:
        raise ValueError("任务没有可执行的冻结测试文件")
    stamp = int(time.time() * 1000)
    stage = stage_dir(workspace, "frozen-%s" % node.get("id", "node"), stamp)
    while os.path.exists(stage):
        stamp += 1
        stage = stage_dir(workspace, "frozen-%s" % node.get("id", "node"), stamp)
    _copy_workspace(source, stage)
    # 冻结测试以登记时的活工作区版本为准：代码候选快照可能是在重新冻结之前
    # 创建的，里面还留着旧测试；用旧测试比对新的冻结哈希必然误报“被修改”。
    # 因此这里总是用活工作区的冻结测试覆盖 staging。
    for path in available:
        target, _ = _relative_file(stage, path)
        origin, _ = _relative_file(workspace, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(origin, target)
    _write_manifest(stage, available, task or {}, node)
    return stage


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
        if str(file_name).lower().endswith((".js", ".mjs", ".cjs")):
            lines = str(code or "").splitlines()
            pattern = re.compile(
                r"(?m)^\s*(?:test|it)(?:\.[A-Za-z_]+)?\s*\(\s*(['\"`])(.+?)\1\s*,"
            )
            for match in pattern.finditer(str(code or "")):
                title = match.group(2).strip()
                line_no = str(code or "")[:match.start()].count("\n") + 1
                context = title
                for prior in lines[max(0, line_no - 4):max(0, line_no - 1)]:
                    if prior.strip().startswith("//"):
                        context += " " + prior.strip()
                ids = _acceptance_ids_from_text(context)
                for item in acceptance:
                    if item.get("text") and item.get("text") in context:
                        ids.add(item.get("id"))
                ids = sorted(ids, key=lambda value: int(value.split("-")[1]))
                if ids:
                    mapping.setdefault(file_name, []).append({
                        "case_id": title,
                        "qualified_name": title,
                        "acceptance_ids": ids,
                        "line": line_no,
                    })
            continue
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


def uncovered_acceptance(task, cases, criteria=None):
    """返回没有被任何用例提及的验收条款。

    规则：
    - 只看属于本任务声明文件范围的用例（避免其它模块同名 AC-1 串号）；
    - passed / failed 都算“已覆盖”；
    - skipped 只有明确属于人工/浏览器验证（is_manual_verification_case）才
      算已覆盖（由报告标成 manual 待人工确认）；其它跳过（例如“还没实现”）
      必须算未覆盖。
    criteria 给定时只看这份清单（逐子步骤写用例时只校验当前 AC）。
    """
    covered = set()
    for item in _task_scoped_cases(cases, task):
        status = item.get("status")
        if status == "skipped" and not is_manual_verification_case(item):
            continue
        ids = item.get("acceptance_ids") or (
            [item.get("acceptance_id")] if item.get("acceptance_id") else [])
        covered.update(str(value) for value in ids if value)
    items = criteria if criteria is not None else acceptance_spec(task)
    return [
        item for item in items
        if item["id"] not in covered
    ]


def coverage_within_tolerance(task, missing, total=None):
    """覆盖缺口是否在放宽容忍范围内（按验收条款总数取比例）。"""
    total = (int(total) if total is not None
             else len(acceptance_spec(task) or []))
    if not missing or total <= 0:
        return False
    try:
        ratio = float(COVERAGE_GAP_TOLERANCE)
    except (TypeError, ValueError):
        ratio = 0.0
    if ratio <= 0:
        return False
    return len(missing) <= int(total * ratio)


def _python_files(root, limit=240):
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name for name in dirnames
            if name not in {".git", ".autflow", "__pycache__", "node_modules", ".venv", "venv"}
            and not _is_pip_temp_name(name)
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


def _optional_import_nodes(tree):
    """遍历导入节点，并标记它是否位于捕获 ImportError 的 try 中。"""
    def handler_names(handler):
        if handler.type is None:
            return {"Exception"}
        names = set()
        for part in ast.walk(handler.type):
            if isinstance(part, ast.Name):
                names.add(part.id)
            elif isinstance(part, ast.Attribute):
                names.add(part.attr)
        return names

    def visit(node, optional=False):
        try_star = getattr(ast, "TryStar", None)
        is_try = isinstance(node, ast.Try) or (try_star is not None and isinstance(node, try_star))
        if is_try:
            optional_body = any(
                handler_names(handler) & {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}
                for handler in node.handlers
            )
            for child in node.body:
                yield from visit(child, optional or optional_body)
            for handler in node.handlers:
                yield from visit(handler, optional)
            for child in node.orelse:
                yield from visit(child, optional)
            for child in node.finalbody:
                yield from visit(child, optional)
            return
        if isinstance(node, ast.Import):
            yield node, [alias.name for alias in node.names], optional
            return
        if isinstance(node, ast.ImportFrom):
            if not node.level and node.module:
                yield node, [node.module], optional
            return
        for child in ast.iter_child_nodes(node):
            yield from visit(child, optional)

    yield from visit(tree)


def _is_test_source_path(rel_path):
    rel = str(rel_path or "").replace("\\", "/").strip("/")
    name = rel.rsplit("/", 1)[-1]
    return rel.startswith("tests/") or "/tests/" in ("/" + rel) or name.startswith("test_")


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
        if any(_is_pip_temp_name(part) for part in rel.replace("\\", "/").split("/")):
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
        for _node, names, optional in _optional_import_nodes(tree):
            for name in names:
                top = name.split(".")[0]
                imports.append({"file": rel, "module": name, "optional": optional})
                if optional or not top or top == "__future__" or top in stdlib:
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


def _execution_copy(workspace, stage, manifest, base_workspace=None):
    """把工作区业务代码和 staging 测试合并成一次执行的冻结目录。

    运行目录放在 base_workspace/.autflow/test_exec/ 下（默认就是被复制的
    工作区；候选快照执行时传入活工作区，保证候选目录只读）；复制时排除
    .autflow、.venv 等运行产物，避免递归。staging 里的测试文件最后覆盖
    进去，保证执行的就是本次生成的测试，而不是工作区里其它版本的测试。
    """
    workspace = os.path.abspath(workspace)
    base_workspace = os.path.abspath(base_workspace or workspace)
    base = os.path.join(base_workspace, ".autflow", "test_exec")
    os.makedirs(base, exist_ok=True)
    run_dir = tempfile.mkdtemp(prefix="exec-", dir=base)
    ignore = shutil.ignore_patterns(
        ".autflow", ".venv", ".git", "node_modules", "__pycache__",
        ".pytest_cache", ".mypy_cache",
        "pip-install-*", "pip-build-*", "pip-unpack-*",
        "pip-ephem-wheel-cache-*", "pip-req-build-*", "pip-modern-metadata-*")
    shutil.copytree(workspace, run_dir, dirs_exist_ok=True, ignore=ignore)
    for rel in (manifest.get("files") or []):
        source, normalized = _relative_file(stage, rel)
        if not os.path.isfile(source):
            raise ValueError("staging 文件不存在：%s" % rel)
        target, _ = _relative_file(run_dir, normalized)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(source, target)
    return run_dir


def _snapshot_test_files(workspace, files):

    """记录工作区里这些测试文件当前的内容（不存在记 None）。

    生成后先在 staging 自测会临时把测试文件拷进工作区；自测失败时必须
    原样撤回，不能让没通过审查的测试残留在工作区污染下一次生成。
    """
    snapshot = {}
    for rel in files or []:
        try:
            target, normalized = _relative_file(workspace, rel)
        except ValueError:
            continue
        if os.path.isfile(target):
            try:
                with open(target, "rb") as handle:
                    snapshot[normalized] = handle.read()
            except OSError:
                snapshot[normalized] = None
        else:
            snapshot[normalized] = None
    return snapshot


def _restore_test_files(workspace, snapshot):
    """把工作区里的测试文件恢复到 _snapshot_test_files 时的状态。"""
    for rel, data in (snapshot or {}).items():
        try:
            target, _ = _relative_file(workspace, rel)
        except ValueError:
            continue
        try:
            if data is None:
                if os.path.isfile(target):
                    os.remove(target)
                parent = os.path.dirname(target)
                if os.path.isdir(parent) and not os.listdir(parent):
                    os.rmdir(parent)
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as handle:
                    handle.write(data)
        except OSError:
            continue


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


def _start_job_for_process(proc):
    """在 Windows 上把命令进程放进 Job Object，命令结束后整棵子进程树一起退出。

    仅对超时调用 ``_kill_tree`` 不够：命令自身正常退出、但它的子进程仍在后台
    运行（例如测试启动了服务）时，子进程会继续占用端口并持有输出管道，让父进程
    的 ``communicate`` 一直等不到 EOF。Job Object 关闭时自动终止所有成员进程。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", ctypes.c_ulong),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_ulong),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_ulong),
                ("SchedulingClass", ctypes.c_ulong),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        kernel32.CreateJobObjectW.restype = ctypes.c_void_p
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
        ]
        kernel32.SetInformationJobObject.restype = ctypes.c_int
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        kernel32.AssignProcessToJobObject.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(info), ctypes.sizeof(info)
        ):
            kernel32.CloseHandle(job)
            return None
        if not kernel32.AssignProcessToJobObject(job, ctypes.c_void_p(int(proc._handle))):
            kernel32.CloseHandle(job)
            return None
        return (kernel32, job)
    except Exception:
        return None


def _close_job(job):
    if not job:
        return
    try:
        kernel32, handle = job
        kernel32.CloseHandle(handle)
    except Exception:
        pass


def _find_windows_git_bash(env):
    """Windows 下查找可用的 Git Bash（System32 的 bash.exe 是 WSL 启动器）。"""
    candidates = []
    git = shutil.which("git", path=env.get("PATH"))
    if git:
        root = os.path.dirname(os.path.dirname(os.path.abspath(git)))
        candidates.extend([
            os.path.join(root, "bin", "bash.exe"),
            os.path.join(root, "usr", "bin", "bash.exe"),
        ])
    for base in (env.get("ProgramFiles"), env.get("ProgramFiles(x86)")):
        if base:
            candidates.extend([
                os.path.join(base, "Git", "bin", "bash.exe"),
                os.path.join(base, "Git", "usr", "bin", "bash.exe"),
            ])
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return ""


_BASH_SHIM_SOURCE = '''\
import os
import subprocess

_bash = os.environ.get("AUTFLOW_POSIX_BASH")
if os.name == "nt" and _bash:
    _real_popen = subprocess.Popen

    class _PosixPopen(_real_popen):
        def __init__(self, args, *a, **kw):
            if isinstance(args, (list, tuple)) and args:
                name = str(args[0]).strip('"').lower()
                if name in ("bash", "bash.exe", "sh", "sh.exe"):
                    args = [_bash] + list(args[1:])
            super().__init__(args, *a, **kw)

    subprocess.Popen = _PosixPopen
'''


def _bash_shim_dir():
    """写一个 sitecustomize，把 Windows 上裸的 bash/sh 指向真实 Git Bash。"""
    path = os.path.join(tempfile.gettempdir(), "autflow-bash-compat")
    try:
        os.makedirs(path, exist_ok=True)
        target = os.path.join(path, "sitecustomize.py")
        existing = ""
        if os.path.isfile(target):
            with open(target, encoding="utf-8") as handle:
                existing = handle.read()
        if existing != _BASH_SHIM_SOURCE:
            with open(target, "w", encoding="utf-8") as handle:
                handle.write(_BASH_SHIM_SOURCE)
        return path
    except OSError:
        return ""


def _ensure_posix_bash(env):
    """让需要 bash 的测试/命令在 Windows 上落到 Git Bash，而不是 WSL 占位器。"""
    if os.name != "nt":
        return env
    current = shutil.which("bash", path=env.get("PATH"))
    if current and "system32" not in os.path.normcase(os.path.abspath(current)):
        bash = current
    else:
        bash = _find_windows_git_bash(env)
        if bash:
            env["PATH"] = os.path.dirname(bash) + os.pathsep + env.get("PATH", "")
    if not bash:
        return env
    env["AUTFLOW_POSIX_BASH"] = os.path.abspath(bash)
    shim_dir = _bash_shim_dir()
    if shim_dir:
        env["PYTHONPATH"] = shim_dir + os.pathsep + env.get("PYTHONPATH", "")
    return env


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
    temp_root = os.path.join(tempfile.gettempdir(), "autflow-tmp")
    try:
        os.makedirs(temp_root, exist_ok=True)
    except OSError:
        temp_root = tempfile.gettempdir()
    for key in ("TEMP", "TMP", "TMPDIR"):
        env[key] = temp_root
    env["PIP_CACHE_DIR"] = os.path.join(temp_root, "pip-cache")
    return _ensure_posix_bash(env)


def _run_process(argv, cwd, timeout):
    env = _proc_env()
    started = time.time()
    timed_out = False
    with tempfile.TemporaryFile() as output_file:
        kwargs = {
            "cwd": cwd,
            "env": env,
            "stdout": output_file,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        proc = subprocess.Popen(argv, **kwargs)
        job = _start_job_for_process(proc)
        try:
            proc.wait(timeout=max(1, int(timeout)))
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_tree(proc)
            _close_job(job)
            job = None
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        finally:
            _close_job(job)
        output_file.seek(0)
        output = output_file.read().decode("utf-8", "replace")
    return {
        "code": proc.returncode,
        "output": output,
        "timeout": timed_out,
        "duration_ms": int((time.time() - started) * 1000),
    }


def venv_dir(workspace):
    """工作区级虚拟环境目录；跨平台统一放在工作区根下。"""
    return os.path.join(os.path.abspath(workspace), ".venv")


def venv_python(workspace):
    """返回工作区 .venv 的解释器路径；不存在返回空串。"""
    return _venv_python_in(venv_dir(workspace))


# 运行级虚拟环境模板：第一次建好的 .venv 会快照到这里，后续运行直接复制，
# 不再重复执行 python -m venv + pip install。可用 AUTFLOW_VENV_TEMPLATE 覆盖位置。
VENV_TEMPLATE_ENV = "AUTFLOW_VENV_TEMPLATE"


def venv_template_dir():
    """模板目录：按 Python 主次版本分目录，避免不同解释器混用。"""
    root = os.environ.get(VENV_TEMPLATE_ENV) or os.path.join(
        os.path.expanduser("~"), ".autflow-venv")
    return os.path.join(root, "%d.%d" % sys.version_info[:2])


def _venv_python_in(root):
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


def _copy_venv(src, dst):
    """把模板目录复制成目标 venv；目标已存在或复制失败时返回 False。"""
    if os.path.isdir(dst):
        return False
    try:
        shutil.copytree(src, dst, symlinks=False,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        return True
    except OSError:
        shutil.rmtree(dst, ignore_errors=True)
        return False


def snapshot_venv_template(workspace):
    """把工作区 .venv 快照成可复用的模板；模板已存在时直接返回它的路径。"""
    src = venv_dir(workspace)
    if not _venv_python_in(src):
        return ""
    dst = venv_template_dir()
    if _venv_python_in(dst):
        return dst
    tmp = dst + ".tmp"
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(src, tmp, symlinks=False,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        os.replace(tmp, dst)
        return dst
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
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
    # 有模板就复制，省掉 python -m venv 和 pip 安装；复制失败再退回新建。
    template = venv_template_dir()
    if _venv_python_in(template):
        try:
            with _pip_guard(workspace, timeout):
                python = venv_python(workspace)
                if python:
                    return python, False, ""
                if _copy_venv(template, root):
                    python = venv_python(workspace)
                    if python:
                        return python, True, ""
        except (OSError, RuntimeError):
            pass
    try:
        os.makedirs(os.path.dirname(root), exist_ok=True)
        # 并发节点可能同时触发创建：同一时刻只允许一个线程/进程建 venv。
        with _pip_guard(workspace, timeout):
            python = venv_python(workspace)
            if python:
                return python, False, ""
            # 复用宿主机已装的测试工具（pytest 等），避免每个新 .venv 都要
            # 先联网装一遍 pytest；项目自己的第三方依赖仍装进 .venv。
            proc = subprocess.run(
                [sys.executable, "-m", "venv", "--system-site-packages", root],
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
    name = re.split(
        r"[=<>!~\[\] ]", str(package or "").strip(), maxsplit=1
    )[0].strip()
    return name.replace("-", "_")


def _busy_text(text):
    low = str(text or "").lower()
    return any(mark in low for mark in _PIP_BUSY_MARKS)


def _pip_failure(error, installed, output="", skipped=None):
    return {"ok": False, "error": error, "output": output or "",
            "installed": installed, "skipped": skipped or []}


def _pip_indexes():
    """返回本次装包依次尝试的索引地址：显式配置优先，最后回退默认源。"""
    items = []
    env = os.environ.get("AUTFLOW_PIP_INDEX_URLS") or ""
    if env.strip():
        items = [part.strip() for part in env.split(",") if part.strip()]
    else:
        current = os.environ.get("PIP_INDEX_URL") or ""
        if current.strip():
            items.append(current.strip())
        items.extend(PIP_INDEX_URLS)
    seen, out = set(), []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _pip_index_label(index):
    host = str(index or "").split("//")[-1].split("/")[0]
    return host or str(index or "")


def pip_install(workspace, packages, timeout=PIP_TIMEOUT):
    """在 工作区 .venv 里静默安装包，返回 ``{ok, error, output, installed, skipped}``。

    并发安全：线程锁保证同一进程内只有一个装包动作，``.venv.lock`` 兜底跨进程；
    拿到锁后会重新探测，已经装上的包直接跳过，不重复装。

    装包时镜像源逐个尝试（可用 AUTFLOW_PIP_INDEX_URLS 覆盖），单个源最多等
    PIP_ATTEMPT_TIMEOUT 秒；超时会杀掉整个 pip 进程树，避免坏源把整次自测
    拖到几分钟并留下后台 pip 进程。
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
    deadline = time.time() + max(30, int(timeout))
    attempt_timeout = min(PIP_ATTEMPT_TIMEOUT, max(15, int(timeout) // 2))
    indexes = _pip_indexes()
    try:
        with _pip_guard(workspace, timeout):
            # 抢到锁后再探测一次：别的节点可能刚刚装完。
            todo = [name for name in pending
                    if not venv_has_module(python, _module_name(name))]
            skipped.extend(name for name in pending if name not in todo)
            for name in todo:
                output = ""
                error = ""
                ok = False
                busy_retry = 0
                for index in indexes:
                    while True:
                        remaining = int(deadline - time.time())
                        if remaining < 5:
                            error = error or (
                                "安装 %s 超过 %d 秒未完成" % (name, timeout))
                            break
                        per_try = min(attempt_timeout, remaining)
                        argv = [
                            python, "-m", "pip", "install", "--no-input", "-q",
                            "--disable-pip-version-check", "--timeout", "10",
                            "--retries", "1", "--index-url", index, name,
                        ]
                        try:
                            res = _run_process(argv, workspace, per_try)
                        except OSError as exc:
                            error = "安装 %s 失败：%s" % (name, exc)
                            break
                        output = res.get("output") or ""
                        if res.get("timeout"):
                            error = "安装 %s 超过 %d 秒未完成（来源 %s）" % (
                                name, per_try, _pip_index_label(index))
                            break
                        if res.get("code") == 0:
                            ok = True
                            break
                        if _busy_text(output) and busy_retry < PIP_RETRY_LOCK - 1:
                            # 文件被占用/杀软扫描：等一会儿重试，而不是立刻换源。
                            busy_retry += 1
                            time.sleep(1.5 * busy_retry)
                            continue
                        error = "安装 %s 失败（pip 退出码 %s，来源 %s）" % (
                            name, res.get("code"), _pip_index_label(index))
                        break
                    if ok or time.time() >= deadline:
                        break
                if not ok:
                    return _pip_failure(error or ("安装 %s 失败" % name),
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
        have[re.split(r"[=<>!~ ]", line, maxsplit=1)[0].strip().lower()] = index
    for name in packages:
        key = re.split(r"[=<>!~ ]", name, maxsplit=1)[0].strip().lower()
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


_ENTRYPOINT_REPAIR_PATTERNS = (
    r"cannot import name ['\"][^'\"]+['\"] from ['\"]src\.",
    r"未暴露\s*app\s*或\s*client",
    r"无法通过真实\s*HTTP\s*入口",
    r"未找到一键启动(?:脚本|入口)",
    r"module ['\"]src\.[^'\"]+['\"] has no attribute",
    # 测试按设计稿 public_api 导入了从未落地的模块（如 src.m2.auth）；
    # 实现完成后重建测试时应改用真实实现模块，而不是继续卡在 ImportError。
    r"No module named ['\"]src\.",
    r"has no attribute ['\"](?:app|client|create_app)['\"]",
    # Python 测试调用真实函数但参数名/数量、返回值解包形状猜错。只会在
    # failure_owner 已判为 test 时进入受控重建，不会覆盖实现缺陷。
    r"got an unexpected keyword argument",
    r"got multiple values for argument",
    r"missing \d+ required (?:positional |keyword-only )?arguments?",
    r"positional arguments? but \d+ (?:was|were) given",
    r"too many values to unpack",
    r"not enough values to unpack",
    r"cannot unpack non-iterable",
    r"python test call interface mismatch",
    r"返回值被解包为 \d+ 个值",
    r"传入了真实签名没有的关键字参数",
    r"参数被重复赋值",
)


def is_entrypoint_failure_repairable(code, signature="", context=""):
    """判断冻结验收测试是否只是“猜错了公开入口/调用接口”。

    这类失败属于测试生成错误（例如测试假设 src/api/m1 暴露 app/client，
    而真实模块只暴露 handler/create_api，或测试用错了函数的参数名/返回值形状），
    不是验收断言本身；允许 TestGenAgent 按真实公开接口重写一次测试并重新冻结。
    实现缺陷产生的断言失败不会被匹配到这里。
    """
    if code not in ("FAILED_TEST", "FAILED_IMPORT"):
        return False
    text = "%s\n%s" % (signature or "", context or "")
    return any(re.search(pattern, text, re.I | re.S)
               for pattern in _ENTRYPOINT_REPAIR_PATTERNS)


def _src_symbols(workspace):
    """工作区源码的类名与顶层函数名，用于判断失败归属。

    单文件项目（如根目录 notes.py）的业务代码不在 src/ 下，同样需要收集，
    否则断言里引用入口脚本的符号时会被误判为测试问题。
    """
    names = set()
    if not workspace:
        return names
    root = os.path.join(workspace, "src")
    files = []
    if os.path.isdir(root):
        for base, dirs, names_in_dir in os.walk(root):
            dirs[:] = [item for item in dirs
                       if item not in (".venv", ".autflow", "__pycache__")]
            for name in names_in_dir:
                if name.endswith(".py"):
                    files.append(os.path.join(base, name))
    try:
        for name in os.listdir(workspace):
            if (name.endswith(".py") and not name.startswith("test_")
                    and name not in ("conftest.py", "setup.py")):
                files.append(os.path.join(workspace, name))
    except OSError:
        pass
    for path in files:
        for line in _read_text(path).splitlines():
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
    # 测试按规格检查“交付物是否存在/可用”时，异常往往只在测试帧内抛出
    # （例如断言里调用 helper 检查入口脚本），但根因是实现节点没交付规格要求的
    # 入口/文件。这类失败必须先判实现，否则会反复重写本来正确的测试。
    if ("实现缺口" in text
            or re.search(r"规格要求[^\n]{0,30}(?:未找到|找不到|缺少|缺失|不存在|未提供|改为)", text)
            or re.search(r"(?:未找到|找不到|缺少|缺失|不存在)[^\n]{0,30}"
                         r"(?:入口脚本|入口文件|规格要求的?(?:文件|入口|交付物|脚本))", text)):
        return "implementation"
    # 入口在就绪前退出、端口起不来、缺少真正的启动入口：traceback 通常只
    # 落在测试的 _start_server 断言里，但根因是交付物没有可运行入口，必须
    # 归责实现，否则测试会被反复重写直到转人工。
    if re.search(
            r"(?:在就绪前已退出|未能在[^\n]{0,60}启动服务|"
            r"缺少真正的[^\n]{0,20}启动入口|没有真正的[^\n]{0,20}启动入口|"
            r"serve_forever\s*\(\)?\s*启动入口|"
            r"启动后立即退出|启动即退出|启动入口缺失|"
            r"未监听[^\n]{0,30}端口|端口未就绪)", text):
        return "implementation"
    # 业务代码的编译/导入错误发生在测试收集阶段时，traceback 往往同时列出
    # tests/test_x.py 的导入帧和 src/api/x.py 的 File 行；必须归因到实现，
    # 不能因为测试帧而误判成测试代码错误。
    if re.search(r'(?im)File\s+"[^"]*[\\/](?:src|app)[\\/][^"]+\.py",\s*line\s+\d+',
                 text) and re.search(
            r"\b(?:SyntaxError|IndentationError|ImportError|ModuleNotFoundError)\b",
            text):
        return "implementation"
    # 标准库 HTTP 服务返回 501 / 405 等“未实现”状态，说明路由缺失或未实现。
    if re.search(r"\bassert\s+(?:501|405)\s*==\s*(?:200|201|202|204)\b", text):
        return "implementation"
    # 规格要求“未知路径/非法 id 返回 404”，实现却返回 405（方法未实现）：
    # 405 说明路由/方法处理不完整，不能反过来把测试改松。
    if re.search(r"\bassert\s+(?:405|501)\s*==\s*(?:400|401|403|404|409|422)\b", text):
        return "implementation"
    # 测试环境/写法问题：Flask 应用上下文缺失、fixture 不存在。
    if "working outside of application context" in lowered:
        return "test"
    if re.search(r"fixture '[^']+' not found", lowered):
        return "test"
    # 登录测试没有准备白名单数据（工作区里不存在 data/db.json），断言 200
    # 却收到 202 NOT_IN_WHITELIST：这是测试夹具缺失，不是白名单实现回归。
    if "NOT_IN_WHITELIST" in text or "学号不在白名单" in text:
        if workspace:
            db_file = os.path.join(os.path.abspath(workspace), "data", "db.json")
            if not os.path.isfile(db_file):
                return "test"
    # 测试手写 session-xxx 假令牌（没有通过正式登录入口创建会话）却在
    # 需要登录态的接口上断言 200，返回 401 属于测试夹具问题。
    if (re.search(r"X-Session-(?:Id|Token)", text)
            and re.search(r"session-[A-Za-z0-9_-]+", text)
            and ("401" in text or "UNAUTHORIZED" in text or "请先登录" in text)):
        return "test"
    # API dispatchers commonly catch application exceptions and return HTTP 500,
    # so pytest's traceback only contains the test assertion frame. A 500 response
    # where a normal/validation status was expected is still an implementation fault.
    if re.search(r"\bassert\s+500\s*==\s*(?:200|201|202|204|400|401|403|404|409|422)\b",
                 text):
        return "implementation"
    # 规格要求 2xx（创建/查询成功），实现返回 4xx/5xx（路由缺失、未实现）也是实现缺陷。
    if re.search(r"\bassert\s+(?:200|201|202|204)\s*==\s*(?:4\d\d|5\d\d)\b", text):
        return "implementation"
    if re.search(r"\bassert\s+(?:4\d\d|5\d\d)\s*==\s*(?:200|201|202|204)\b", text):
        return "implementation"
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


_ASSERT_LITERAL_RE = re.compile(
    r"""('(?:\\.|[^'\\])*')|("(?:\\.|[^"\\])*")""")


def _assertion_literals(text):
    """提取断言期望值中的字符串字面量（解码常见转义）。"""
    values = []
    for match in _ASSERT_LITERAL_RE.finditer(str(text or "")):
        raw = match.group(1) or match.group(2) or ""
        if len(raw) < 2:
            continue
        try:
            value = ast.literal_eval(raw)
        except (SyntaxError, ValueError):
            value = raw[1:-1]
        if len(value.strip()) >= 2:
            values.append(value)
    return values


def _spec_string_assertion(failed_cases, task):
    """失败断言是否在比较“规格条款里明确要求出现的字符串”。

    典型现场：`AssertionError: assert '已归还' in '该借阅记录已于 ... 归还'`。
    这种断言只有测试帧，按 traceback 会被判成归属不明；但期望字符串逐字
    出现在验收条款里，说明测试是在检查业务输出，失败根因是实现没满足规格。
    这类失败应归因实现并回退编码，不能反复重写正确的冻结测试。

    只检查断言行比较符左侧的期望值，且字面量必须出现在本任务的验收条款中，
    避免把测试自己构造 fixture 的普通断言也误判成实现缺陷。
    """
    criteria = [str(item.get("text") or "")
                for item in acceptance_spec(task or {})]
    if not criteria:
        return ""
    spec_text = "\n".join(criteria)
    for case in failed_cases or []:
        if not isinstance(case, dict):
            continue
        blob = "%s\n%s" % (case.get("detail") or "", case.get("traceback") or "")
        for line in blob.splitlines():
            if not re.search(r"(?:^|\bE\s+)assert\b|AssertionError", line):
                continue
            match = re.search(
                r"assert\s+(.+?)\s*(?:==|!=|\bin\b|\bnot in\b)\s*", line)
            expected_part = match.group(1) if match else line
            for value in _assertion_literals(expected_part):
                if value in spec_text:
                    return value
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
    cases = list(cases or [])
    summary = {
        "passed": sum(item.get("status") == "passed" for item in cases),
        "failed": sum(item.get("status") == "failed" for item in cases),
        "skipped": sum(item.get("status") == "skipped" for item in cases),
        "collect_errors": int(collect_errors or 0),
    }
    coverage = []
    manual_pending = []
    by_acceptance = {}
    # 只按本任务声明范围内的用例统计覆盖率，避免别的模块里的 AC-1 被算进来。
    scoped_cases = _task_scoped_cases(cases, task)
    for item in scoped_cases:
        acceptance_ids = item.get("acceptance_ids") or (
            [item.get("acceptance_id")] if item.get("acceptance_id") else [])
        for acceptance_id in acceptance_ids:
            if acceptance_id:
                by_acceptance.setdefault(acceptance_id, []).append(item)
    for item in acceptance_spec(task):
        linked = by_acceptance.get(item["id"]) or []
        # 只有真正 passed 的用例才算覆盖；失败的用例必须继续暴露为未覆盖，
        # 跳过/未执行的占位测试也不能算验收证据（人工验收项除外）。
        passed_cases = [case for case in linked
                        if case.get("status") == "passed"]
        failed_cases = [case for case in linked
                        if case.get("status") == "failed"]
        manual = [case for case in linked if is_manual_verification_case(case)]
        if passed_cases:
            status = "covered"
            case_id = passed_cases[0].get("case_id") or ""
        elif failed_cases:
            status = "uncovered"
            case_id = failed_cases[0].get("case_id") or ""
        elif manual:
            status = "manual"
            case_id = manual[0].get("case_id") or ""
        else:
            status = "uncovered"
            case_id = ""
        entry = {
            "acceptance_id": item["id"],
            "status": status,
            "case_id": case_id,
        }
        if failed_cases:
            entry["failed"] = True
        if manual:
            entry["manual_pending"] = True
            manual_pending.append({
                "acceptance_id": item["id"],
                "case_id": manual[0].get("case_id") or "",
                "file": manual[0].get("file") or "",
                "detail": str(manual[0].get("detail") or "")[:300],
            })
        coverage.append(entry)
    payload = {
        "summary": summary,
        "cases": cases,
        "coverage": coverage,
        "uncovered_acceptance": [
            item["acceptance_id"] for item in coverage
            if item["status"] == "uncovered"
        ],
        "manual_pending": manual_pending,
    }
    failed = [item for item in cases if item.get("status") == "failed"]
    if failed:
        owners = [item.get("owner") for item in failed if item.get("owner")]
        spec_literal = _spec_string_assertion(failed, task)
        # 只要有一条失败能定位到实现，就按实现缺陷处理，避免“实现 bug 反复重写测试”。
        if "implementation" in owners:
            payload["failure_owner"] = "implementation"
        elif spec_literal:
            # 断言在检查验收条款明确要求的字符串（只有测试帧、没有 src 帧）。
            # 这是规格驱动的行为断言，归因实现，避免 owner_uncertain 直接转人工。
            payload["failure_owner"] = "implementation"
            payload["owner_uncertain"] = False
            payload["attribution"] = "spec_assertion"
            payload["spec_assertion"] = {"expected": spec_literal}
        else:
            # 归属不明时按测试缺陷处理，先重写测试，避免实现节点被空转回退；
            # 连续 3 次测试自愈仍失败后转人工。
            payload["failure_owner"] = "test"
            if not owners:
                payload["owner_uncertain"] = True
        payload["failure_signature"] = normalize_signature(
            failed[0].get("detail") or failed[0].get("traceback") or "")
    if error_code:
        payload["error_code"] = error_code
    if extra:
        payload.update(extra)
    # 报告必须明确区分真实 pytest/node 执行、模拟执行（mock）和演示数据。
    # 只有真实执行且确实跑出用例时才允许标记 runtime_verified。
    execution = payload.get("execution")
    if not isinstance(execution, dict):
        execution = {}
    runner = str(execution.get("runner") or payload.get("runner") or "")
    kind = str(execution.get("kind") or "").strip().lower()
    is_mock = bool(execution.get("mock") or payload.get("mock")
                   or (task or {}).get("mock"))
    is_demo = bool(execution.get("demo") or payload.get("demo"))
    if not kind:
        if is_mock:
            kind = "mock"
        elif is_demo:
            kind = "demo"
        elif runner in ("pytest", "node"):
            kind = "real"
        else:
            kind = "unknown"
    ran = bool((cases or []) and not is_mock and kind == "real")
    execution.update({
        "kind": kind,
        "runner": runner,
        "mock": is_mock,
        "demo": is_demo,
        "real_tests": bool(kind == "real" and not is_mock),
        "runtime_verified": ran,
        "executed_cases": len(cases or []) if ran else 0,
    })
    payload["execution"] = execution
    payload["runtime_verified"] = ran
    payload["mock"] = is_mock
    payload["demo"] = is_demo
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
    return match.group(1) if match else ""


def _local_missing_module(name, workspace, source_root=None):
    """缺失模块的顶层是否属于当前工作区（src/app/lib/项目目录）。

    这类错误是导入/实现/测试与项目路径不一致，不是缺第三方包，
    不能报“测试环境不可用”然后卡在人工处理。
    """
    top = str(name or "").split(".")[0]
    if not top:
        return False
    if top in ("src", "app", "lib", "tests"):
        return True
    for root in (workspace, source_root):
        if root and os.path.isdir(os.path.join(root, top)):
            return True
    return False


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


_FAILURE_CLASSES = {
    "TRUNCATED_OUTPUT": (
        "测试文件被截断（输出预算不足）",
        "模型输出达到 token 上限，文件写到一半就结束，测试框架无法解析整个模块",
        "提高输出预算、把测试拆成多个小文件后重写；不要在一轮里写完整份大文件",
    ),
    "SYNTAX_ERROR": (
        "测试代码语法错误",
        "生成的文件不符合语法（括号、模板字符串或缩进未闭合）",
        "按报错行修正语法后重写；单文件保持简短",
    ),
    "MISSING_DEPENDENCY": (
        "运行环境缺依赖",
        "测试/实现用到的第三方包在当前环境里不存在",
        "把依赖写进 requirements.txt/package.json，执行前自动安装",
    ),
    "IMPORT_CONTRACT": (
        "测试与实现的接口不匹配",
        "测试导入了业务代码没有公开的模块/函数/类/常量，或构造函数签名不符",
        "按实现真实导出重写测试；若验收要求的能力确实缺失，转回实现补齐接口",
    ),
    "CONTRACT_MISMATCH": (
        "测试臆造了不存在的接口",
        "测试断言某个方法/属性存在，但实现没有提供（且不在约定契约里）",
        "只断言设计文档与验收条款约定的接口；不要猜私有方法",
    ),
    "INTERFACE_MISMATCH": (
        "测试调用与实现接口不一致",
        "测试使用的关键字参数、参数数量、返回值解包形状或模块属性与真实接口不符",
        "按真实函数签名和返回值结构重写测试，不要猜测接口；冻结测试只允许一次受控重建",
    ),
    "ASSERTION_MISMATCH": (
        "实现不满足验收断言",
        "测试本身可执行，但断言比较的结果与实现返回不一致",
        "把失败用例的期望与实现真实返回对照，决定改实现还是改测试期望",
    ),
    "COVERAGE_GAP": (
        "验收条款覆盖不足",
        "有验收条款没有对应的非跳过用例（或全部用例被跳过）",
        "为每条 AC 至少补一个真实执行的用例",
    ),
    "NO_TESTS": (
        "没有识别到可执行用例",
        "测试进程退出但没有收集到任何用例（文件为空或命名不符合约定）",
        "确认用例命名包含 AC-N、文件在 tests/ 下且能被测试框架发现",
    ),
    "ENVIRONMENT": (
        "测试环境不可用",
        "创建虚拟环境、安装依赖或运行器本身失败",
        "检查 Python/.venv、Node 版本与依赖安装记录",
    ),
    "TIMEOUT": (
        "测试执行超时",
        "用例执行超过节点配置的 test_timeout",
        "缩小用例范围或调大 test_timeout；排查死循环/等待",
    ),
    "UNKNOWN": (
        "未归类失败",
        "输出里没有可识别的错误特征",
        "查看结构化报告与完整输出定位",
    ),
}


def _first_error_line(text, limit=260):
    """从输出里挑出第一条真正的失败行。

    node --test 的输出里通过用例也用相同格式，且用例名可能包含 TypeError /
    assert 等字样；不能按关键词直接扫，否则会把 ✔ 行当证据。这里先找失败标记
    （✖/✗/not ok/FAILED/AssertionError 开头），跳过通过（✔/✓）和跳过（﹣）行。
    """
    lines = str(text or "").splitlines()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("at ", "✔", "✓", "﹣")):
            continue
        if "# SKIP" in stripped:
            continue
        if re.match(r"^(?:✖|✗|not ok|FAILED|E\s|AssertionError)", stripped):
            return stripped[:limit]
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("at ", "✔", "✓", "﹣")):
            continue
        if "# SKIP" in stripped:
            continue
        if re.search(r"(?i)\b(?:SyntaxError|IndentationError|ModuleNotFoundError|ImportError|"
                     r"AssertionError|TypeError|ReferenceError|NameError|AttributeError|"
                     r"RuntimeError|ERR_[A-Z_]+)\b", stripped):
            return stripped[:limit]
    for line in lines:
        if line.strip():
            return line.strip()[:limit]
    return ""


def _short_evidence(text, limit=260):
    """证据里去掉本机绝对路径（file:///C:/.../workspaces/X/tests/m2.test.mjs → tests/m2.test.mjs）。"""
    def repl(match):
        path = match.group(1).replace("\\", "/")
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 2:
            return "/".join(parts[-2:])
        return path
    return re.sub(r"file:///([^\s)]+)", repl, str(text or "")).strip()[:limit]


def diagnose_failure(code="", output="", reason="", report=None):
    """把失败输出归类成「问题类型 + 直接原因 + 建议」，供日志和报告展示。

    分类顺序按"信息量大的先判"：真实的失败用例优先于覆盖缺口——用例跑挂了
    是断言问题，不是覆盖不足；只有一条失败用例都没有、却有条款没覆盖时才谈覆盖率。
    证据优先取报告里失败用例的 traceback 末行，避免把 ✔ 通过行当证据。
    """
    text = "\n".join(str(part or "") for part in (output, reason))
    report = report or {}
    signature = str(report.get("failure_signature") or "")
    if signature:
        text += "\n" + signature
    uncovered = list(report.get("uncovered_acceptance") or [])
    cases = list(report.get("cases") or [])
    failed_cases = [c for c in cases if str(c.get("status") or "") == "failed"]
    for case in failed_cases:
        text += "\n%s\n%s" % (case.get("traceback") or "", case.get("detail") or "")
    code = str(code or "")

    def found(*patterns):
        return any(re.search(pattern, text, re.I | re.S) for pattern in patterns)

    if code == "FAILED_TIMEOUT" or found(r"\btimed out\b", r"执行超过.*秒"):
        key = "TIMEOUT"
    elif code == "FAILED_ENV":
        key = "ENVIRONMENT"
    elif found(r"Unexpected end of input", r"Unterminated string",
               r"unexpected end of file"):
        key = "TRUNCATED_OUTPUT"
    elif found(r"SyntaxError", r"IndentationError"):
        key = "SYNTAX_ERROR"
    elif code == "FAILED_IMPORT" or found(
            r"(?:Cannot find module|No module named) [^\n]*(?:src|tests|app|lib)[/\\]?",
            r"does not provide an export named", r"cannot import name",
            r"contract test scope", r"test import outside module scope",
            r"未声明(?:的)?(?:入口|模块|实现)", r"不属于.*本模块",
            r"本模块.*实现文件"):
        key = "IMPORT_CONTRACT"
    elif found(r"Cannot find module", r"Cannot find package", r"ERR_MODULE_NOT_FOUND",
               r"No module named", r"requires the .* package"):
        key = "MISSING_DEPENDENCY"
    elif found(r"expected:\s*['\"]function['\"]", r"is not a function",
               r"undefined is not"):
        key = "CONTRACT_MISMATCH"
    elif found(
            r"got an unexpected keyword argument",
            r"got multiple values for argument",
            r"missing \d+ required (?:positional |keyword-only )?arguments?",
            r"positional arguments? but \d+ (?:was|were) given",
            r"too many values to unpack",
            r"not enough values to unpack",
            r"cannot unpack non-iterable",
            r"python test call interface mismatch",
            r"返回值被解包为 \d+ 个值",
            r"传入了真实签名没有的关键字参数",
            r"参数被重复赋值",
            r"module ['\"](?:src|app|lib)(?:\.[^'\"]+)?['\"] has no attribute",
            r"AttributeError:\s*'[^']+' object has no attribute"):
        key = "INTERFACE_MISMATCH"
    elif failed_cases or code == "FAILED_ASSERTION" or found(
            r"AssertionError", r"\bexpected\b.*\b(?:actual|received)\b"):
        key = "ASSERTION_MISMATCH"
    elif uncovered or code == "FAILED_COVERAGE":
        key = "COVERAGE_GAP"
    elif found(r"没有识别到带 AC-N", r"没有收集到任何测试用例", r"tests 0"):
        key = "NO_TESTS"
    else:
        key = "UNKNOWN"
    title, cause, advice = _FAILURE_CLASSES[key]
    if key == "COVERAGE_GAP" and uncovered:
        cause = "有验收条款没有对应的非跳过用例：%s" % "、".join(uncovered)
    if key == "ASSERTION_MISMATCH" and (r"\r\n" in text or "\r\n" in text):
        # Windows 子进程输出带 \r\n，测试拿原始输出与 \n 全等比较 → 断言必挂。
        advice = ("失败现场含 Windows 换行（\\r\\n）：测试比较子进程输出前必须归一化"
                  "（splitlines()[0] 或 strip()），不要与含 \\n 的字符串直接全等。")
    evidence = ""
    for case in failed_cases:
        blob = "%s\n%s" % (case.get("traceback") or "", case.get("detail") or "")
        actual = re.search(r"actual:\s*([^,\n]+)", blob)
        expected = re.search(r"expected:\s*([^,\n]+)", blob)
        where = re.search(r"([\w./\\-]+\.\w+:\d+:\d+)", blob)
        if actual and expected:
            evidence = _short_evidence(
                "断言不成立：actual=%s，expected=%s%s"
                % (actual.group(1).strip(), expected.group(1).strip(),
                   ("（%s）" % where.group(1).replace("\\", "/").split("/")[-1])
                   if where else ""))
            break
        lines = [line.strip() for line in blob.splitlines() if line.strip()]
        picked = next((line for line in lines
                       if re.search(r"AssertionError|expected|actual|Error:", line)), "")
        evidence = _short_evidence(picked or (lines[0] if lines else ""))
        if evidence:
            break
    if not evidence:
        evidence = _short_evidence(_first_error_line(text))
    return {
        "class": key,
        "title": title,
        "cause": cause,
        "advice": advice,
        "evidence": evidence,
    }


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
            "env": extra or {}, "reason": str(reason or ""),
        },
        "report": report,
    }


def _node_output_statuses(text):
    """解析 Node test runner 的 spec/TAP 输出为 {用例标题: 状态}。"""
    statuses = {}
    for line in str(text or "").splitlines():
        stripped = line.strip()
        match = re.match(r"^[✔✓]\s+(.+?)(?:\s+\([\d.]+ms\)|$)", stripped)
        if match:
            statuses[match.group(1).strip()] = "passed"
            continue
        match = re.match(r"^[✖✗]\s+(.+?)(?:\s+\([\d.]+ms\)|$)", stripped)
        if match:
            title = match.group(1).strip()
            # spec reporter 的 “✖ failing tests:” 只是分组标题，不是用例。
            if title.rstrip(":").strip().lower() != "failing tests":
                statuses[title] = "failed"
            continue
        # Node 默认 spec reporter 用 U+FE63「﹣」标记跳过用例；若不识别，
        # 执行器在退出码非 0 时会把这些未失败的用例误记成 failed。
        match = re.match(r"^[﹣−–]\s+(.+)$", stripped)
        if match:
            title = match.group(1).strip()
            title = re.sub(r"\s+#\s*SKIP.*$", "", title, flags=re.I)
            title = re.sub(r"\s+\([\d.]+ms\).*$", "", title)
            statuses[title.strip()] = "skipped"
            continue
        match = re.match(r"^not ok\s+\d+\s+-\s+(.+)$", stripped)
        if match:
            statuses[match.group(1).strip()] = "failed"
            continue
        match = re.match(r"^ok\s+\d+\s+-\s+(.+?)(?:\s+#\s+SKIP.*)?$", stripped)
        if match:
            statuses[match.group(1).strip()] = (
                "skipped" if "# SKIP" in stripped.upper() else "passed")
    return statuses


def _unmapped_failed_titles(statuses, cases):
    """返回报告里没有对应 AC 用例、但实际失败的用例标题（如“回归：…”）。

    Node 报告只枚举带 AC 映射的用例；像“回归：…”这类纯回归用例失败时，
    summary.failed 会是 0，日志却显示“6/9 通过”，人工很难判断到底哪里失败。
    """
    mapped = set(str(case.get("case_id") or "") for case in cases)
    return [title for title, status in statuses.items()
            if status == "failed" and title not in mapped]


def _test_file_hint(workspace, text, fallback="tests"):
    found = _failing_test_source(workspace, text)
    if found:
        return found[1]
    match = re.search(r"([\w./\\-]*tests?[/\\][\w./\\-]+\.(?:py|mjs|js|ts))",
                      str(text or ""))
    return match.group(1).replace("\\", "/") if match else fallback


def ensure_node_modules(workspace, timeout=180):
    """工作区有 package.json 但缺 node_modules 时执行一次 npm install。"""
    package = os.path.join(workspace, "package.json")
    if not os.path.isfile(package):
        return {"ok": True, "skipped": True}
    modules = os.path.join(workspace, "node_modules")
    marker = os.path.join(workspace, ".autflow", "npm-installed.json")
    if os.path.isfile(marker):
        return {"ok": True, "skipped": True}
    if os.path.isdir(modules) and os.listdir(modules):
        return {"ok": True, "skipped": True}
    if not shutil.which("npm"):
        return {"ok": False, "error": "本机未安装 npm，无法安装前端依赖"}
    try:
        proc = subprocess.run(
            "npm install --no-audit --no-fund",
            cwd=workspace, env=_proc_env(), shell=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            timeout=max(30, int(timeout)),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": "npm install 失败：%s" % exc}
    output = proc.stdout or ""
    if proc.returncode != 0:
        return {"ok": False, "error": "npm install 退出码 %s" % proc.returncode,
                "output": last_lines(output, 12)}
    try:
        os.makedirs(os.path.dirname(marker), exist_ok=True)
        with open(marker, "w", encoding="utf-8") as stream:
            json.dump({"ok": True}, stream)
    except OSError:
        pass
    return {"ok": True, "output": last_lines(output, 6)}


def _execute_node_test_unit(workspace, stage, node, task, timeout, manifest, sources,
                            source_root=None):
    """执行 Node 内置测试并生成与 pytest 相同的结构化 test-v1 报告。"""
    source_root = os.path.abspath(source_root or workspace)
    files = manifest.get("files") or []
    try:
        copied = _materialize(stage, workspace, manifest)
    except (OSError, ValueError) as exc:
        report = build_report(task or node, [], collect_errors=1,
                              error_code="FAILED_TEST")
        path = write_report(workspace, report, stage, node)
        return {
            "ok": False, "status": "FAILED_TEST",
            "error": {"code": "FAILED_TEST", "reason": str(exc), "retryable": False},
            "output": {"artifact": "test-v1", "passed": 0, "total": 0,
                       "files": [], "test_files": files, "test_report": report,
                       "test_report_path": path, "error_code": "FAILED_TEST"},
            "report": report,
        }

    node_env = ensure_node_modules(workspace)
    if not node_env.get("ok"):
        return _env_result(workspace, stage, node, task, files,
                           "前端依赖安装失败：%s\n%s" % (
                               node_env.get("error", ""),
                               last_lines(node_env.get("output") or "", 12)),
                           {"env": {"runner": "npm"}})

    source_mapping = scan_acceptance_map(sources, acceptance_spec(task or node))
    command = (node.get("test_command") or (task or {}).get("test_command") or "").strip()
    if command:
        argv = shlex.split(command, posix=(os.name != "nt"))
    else:
        argv = ["node", "--test"] + list(copied)
    program = os.path.basename(str(argv[0])).lower() if argv else ""
    if program not in ("node", "node.exe") or "--test" not in argv:
        reason = "Node 测试命令必须以 node --test 开头"
        report = build_report(task or node, [], collect_errors=1,
                              error_code="FAILED_TEST", extra={"command": command})
        path = write_report(workspace, report, stage, node)
        return {
            "ok": False, "status": "FAILED_TEST",
            "error": {"code": "FAILED_TEST", "reason": reason, "retryable": False},
            "output": {"artifact": "test-v1", "passed": 0, "total": 0,
                       "files": copied, "test_files": copied, "test_report": report,
                       "test_report_path": path, "error_code": "FAILED_TEST"},
            "report": report,
        }

    # 业务源码与测试同样在冻结副本中执行；node_modules 不复制，Node 会沿
    # 目录向上解析到工作区的 node_modules。
    try:
        run_dir = _execution_copy(source_root, stage, manifest,
                                  base_workspace=workspace)
    except (OSError, ValueError):
        run_dir = source_root
    result = _run_process(argv, run_dir, timeout)
    statuses = _node_output_statuses(result["output"])
    output_text = result["output"] or ""
    # 业务源码堆栈通常表示实现运行时异常；仅有 tests/*.mjs 断言帧时，
    # 无法证明是实现错还是测试前置状态/预期写错，先交测试重写或人工判断。
    business_frame = bool(re.search(
            r"(?im)(?:file:///)?[^\r\n]*[/\\](?:src|app|lib)[/\\][^\r\n]+:\d+(?::\d+)?",
            output_text,
        ))
    invalid_test_state = bool(re.search(r"\bE_INVALID_STATE\b", output_text))
    # Node 的 AssertionError 通常只把测试文件列入堆栈，即使断言比较的是
    # 业务函数的返回值（函数正常返回时不会留下业务源码异常帧）。把这类失败
    # 当作测试代码错误会反复重写同一断言，最后熔断。将明确的断言不匹配视作
    # 实现验收失败；显式非法状态迁移仍保留为测试问题，避免测试前置条件错误
    # 把实现节点带入无效回退。语法、导入和收集错误仍属于测试代码问题。
    assertion_failure = bool(re.search(
        r"\bAssertionError(?:\s+\[ERR_ASSERTION\])?|\bERR_ASSERTION\b",
        output_text,
    ))
    # typeof someMethod === "function" 的失败常见于生成测试臆造了未约定的
    # 辅助 API（实际 undefined、预期 function）。没有业务异常帧时先让测试
    # 生成器修正这类接口假设，避免为了测试私有/未约定方法而改业务实现。
    missing_api_assertion = bool(re.search(
        r"(?:actual:\s*['\"]undefined['\"].{0,200}?expected:\s*['\"]function['\"]"
        r"|expected:\s*['\"]function['\"].{0,200}?actual:\s*['\"]undefined['\"])",
        output_text,
        re.DOTALL,
    ))
    implementation_failure = bool(
        not invalid_test_state
        and (business_frame or (assertion_failure and not missing_api_assertion))
    )
    cases = []
    for file_name, entries in source_mapping.items():
        for entry in entries:
            title = entry.get("case_id") or "node-test"
            status = statuses.get(title)
            if not status:
                status = "passed" if result["code"] == 0 else "failed"
            ids = list(entry.get("acceptance_ids") or [])
            cases.append({
                "id": "%s::%s" % (file_name, title),
                "case_id": title,
                "acceptance_id": ids[0] if ids else "",
                "acceptance_ids": ids,
                "status": status,
                "file": file_name,
                "detail": "" if status != "failed" else last_lines(result["output"], 12),
                "traceback": "",
                "owner": ("implementation"
                          if status == "failed" and implementation_failure
                          else "test" if status == "failed" else ""),
            })

    for title in _unmapped_failed_titles(statuses, cases):
        file_hint = _test_file_hint(workspace, result["output"])
        cases.append({
            "id": "%s::%s" % (file_hint, title),
            "case_id": title,
            "acceptance_id": "",
            "acceptance_ids": [],
            "status": "failed",
            "file": file_hint,
            "detail": last_lines(result["output"], 12),
            "traceback": "",
            "owner": "implementation" if implementation_failure else "test",
        })

    error_code = ""
    reason = ""
    if result["timeout"]:
        error_code = "FAILED_TIMEOUT"
        reason = "Node 测试执行超过 %d 秒，已强制终止" % timeout
    elif result["code"] != 0:
        error_code = "FAILED_ASSERTION" if implementation_failure else "FAILED_TEST"
        head = _first_error_line(result["output"])
        reason = "Node 测试失败（退出码 %s）：%s" % (
            result["code"],
            head or last_lines(result["output"], 8))
    elif not cases:
        error_code = "FAILED_TEST"
        reason = "Node 测试退出码为 0，但没有识别到带 AC-N 的测试用例"
    elif not any(case.get("status") == "passed" for case in cases):
        scoped_cases = _task_scoped_cases(cases, task or node)
        all_manual = bool(scoped_cases) and all(
            is_manual_verification_case(case) for case in scoped_cases)
        missing = uncovered_acceptance(task or node, cases)
        if not all_manual:
            error_code = "FAILED_COVERAGE"
            reason = "Node 测试退出码为 0，但所有用例均已跳过，没有可验证的通过用例"
        elif missing and not coverage_within_tolerance(task or node, missing):
            error_code = "FAILED_COVERAGE"
            reason = "有未验证的验收条款：%s" % "、".join(
                item["id"] for item in missing)
    else:
        missing = uncovered_acceptance(task or node, cases)
        if missing and not coverage_within_tolerance(task or node, missing):
            error_code = "FAILED_COVERAGE"
            reason = "有未验证的验收条款：%s" % "、".join(
                item["id"] for item in missing)

    report = build_report(
        task or node, cases, error_code=error_code,
        extra={
            "command": " ".join(shlex.quote(str(part)) for part in argv),
            "exit_code": result["code"],
            "duration_ms": result["duration_ms"],
            "timeout": timeout,
            "runner": "node",
            "selected_tests": list(copied),
            "output_tail": last_lines(result["output"], REWORK_LINES),
        },
    )
    path = write_report(workspace, report, stage, node)
    output = {
        "artifact": "test-v1",
        "summary": ("测试通过 %d/%d" % (report["summary"]["passed"], len(cases))
                    if not error_code and report["summary"]["passed"]
                    else ("等待人工验证 %d 条" % len(report.get("manual_pending") or [])
                          if not error_code else reason)),
        "passed": report["summary"]["passed"],
        "total": len(cases),
        "failed": report["summary"]["failed"],
        "skipped": report["summary"]["skipped"],
        "collect_errors": 0,
        "duration_ms": result["duration_ms"],
        "command": " ".join(str(part) for part in argv),
        "output_tail": last_lines(result["output"], REWORK_LINES),
        "test_files": copied,
        "test_report": report,
        "test_report_path": path,
        "uncovered_acceptance": report["uncovered_acceptance"],
        "manual_pending": report.get("manual_pending") or [],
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


def execute_test_unit(workspace, stage, node, task=None, timeout=None,
                      source_root=None):
    """落盘 staging 后执行 pytest，并无论成败都生成结构化报告。

    workspace 是活工作区（放报告与虚拟环境）；source_root 是要被测试的
    代码根（通常是冻结候选快照）。缺省时两者相同，保持旧行为。
    """
    workspace = os.path.abspath(workspace)
    source_root = os.path.abspath(source_root or workspace)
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
    # 只选中属于本任务声明测试文件的用例：staging 常从整个工作区复制而来，
    # 里面可能残留其它模块的 tests/test_m*.py；按全量扫描会按 AC 编号串号。
    sources = _task_scoped_sources(sources, task)

    timeout = int(timeout or node.get("test_timeout") or node.get("timeout")
                  or DEFAULT_TEST_TIMEOUT)
    node_test = (str((task or {}).get("test_runner") or "").lower() == "node"
                 or any(str(path).lower().endswith((".js", ".mjs", ".cjs"))
                        for path in files)
                 or str(node.get("test_command") or "").strip().lower().startswith("node --test"))
    if node_test:
        return _execute_node_test_unit(
            workspace, stage, node, task or {}, timeout, manifest, sources,
            source_root=source_root)

    # 业务代码与测试都使用 staging 的冻结副本执行：staging 在测试生成时
    # 已从工作区复制，运行期不再受其它并发节点写文件或测试副作用影响。
    # 有候选快照时，preflight 与执行副本都以候选为源码根。
    preflight = environment_preflight(source_root, sources)
    if preflight["parse_errors"]:
        parse_errors = preflight["parse_errors"]
        source_errors = [item for item in parse_errors
                         if not _is_test_source_path(item.get("file"))]
        test_errors = [item for item in parse_errors
                       if _is_test_source_path(item.get("file"))]
        primary = source_errors[0] if source_errors else test_errors[0]
        implementation_defect = bool(source_errors)
        error_code = "FAILED_IMPORT" if implementation_defect else "FAILED_TEST"
        owner = "implementation" if implementation_defect else "test"
        reason = ("业务源码语法错误：" if implementation_defect
                  else "测试代码语法错误：") + "%s 第 %s 行 %s" % (
            primary["file"], primary["line"], primary["message"])
        report = build_report(task or node, [],
                              collect_errors=len(parse_errors),
                              error_code=error_code,
                              extra={"preflight": preflight,
                                     "failure_owner": owner,
                                     "failure_signature": reason})
        path = write_report(workspace, report, stage, node)
        return {
            "ok": False,
            "status": error_code,
            "error": {"code": error_code, "reason": reason, "retryable": False},
            "output": {
                "artifact": "test-v1", "passed": 0, "total": 0, "files": [],
                "test_files": files, "test_report": report,
                "test_report_path": path, "preflight": preflight,
                "error_code": error_code, "failure_owner": owner,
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
            # 没有项目第三方依赖缺失时，允许复用服务解释器中已安装的
            # pytest。很多内网/离线环境无法访问 PyPI；这时不应因为新建的
            # 空 .venv 没有 pytest，就把可运行的测试流程卡成 FAILED_ENV。
            # 若项目依赖有缺失则不回退，避免用不完整环境假绿。
            host_python = os.path.abspath(sys.executable)
            if (not preflight["missing_packages"]
                    and venv_has_module(host_python, "pytest")):
                python_path = host_python
                env_info["runner"] = "host-python-fallback"
                env_info["fallback_reason"] = (
                    "离线环境无法在 .venv 安装 pytest，复用宿主解释器中已安装的 pytest")
                env_info["venv"] = python_path
            else:
                reason = "在 .venv 中安装 pytest 失败：%s\n%s" % (
                    install["error"], last_lines(install.get("output") or "", 12))
                return _env_result(workspace, stage, node, task, files, reason,
                                   {"preflight": preflight, "env": env_info})
        env_info["requirements"] = _append_requirements(workspace, ["pytest"]) or ""

    # 首次建好的 .venv（含 pytest）快照成模板，后续运行复制即可。
    try:
        env_info["template"] = snapshot_venv_template(workspace)
    except OSError:
        env_info["template"] = ""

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

    try:
        run_dir = _execution_copy(source_root, stage, manifest,
                                  base_workspace=workspace)
    except (OSError, ValueError) as exc:
        report = build_report(task or node, [], collect_errors=1, error_code="FAILED_TEST")
        path = write_report(workspace, report, stage, node)
        return {
            "ok": False, "status": "FAILED_TEST",
            "error": {"code": "FAILED_TEST", "reason": str(exc), "retryable": False},
            "output": {"artifact": "test-v1", "passed": 0, "total": 0,
                       "files": [], "test_files": files, "test_report": report,
                       "test_report_path": path, "error_code": "FAILED_TEST"},
            "report": report,
        }

    # 执行前按真实实现再核对一遍直接函数调用。冻结测试是在实现前生成的，
    # 参数名/返回值解包形状可能与最终实现不一致；提前给出明确测试缺陷，
    # 避免 pytest 先报含糊的 TypeError，或把这类问题误归因到实现。
    call_problems = _python_test_call_problems(run_dir, copied)
    if call_problems:
        failure = ("ParamError: 测试调用实现接口时，参数或返回值形状与真实函数不一致。"
                   "应按真实签名重写测试，不是回退实现。\n")
        failure += "\n".join(call_problems[:30])
        if len(call_problems) > 30:
            failure += "\n另有 %d 项接口不一致，请整体按真实接口重写。" % (
                len(call_problems) - 30)
        report = build_report(
            task or node, [], collect_errors=1, error_code="FAILED_TEST",
            extra={"failure_owner": "test",
                   "failure_signature": "python test call interface mismatch",
                   "output_tail": failure, "test_repairable": True})
        path = write_report(workspace, report, stage, node)
        return {
            "ok": False, "status": "FAILED_TEST",
            "error": {"code": "FAILED_TEST", "reason": failure, "retryable": False},
            "output": {"artifact": "test-v1",
                       "summary": "测试调用接口与实现不一致，已退回重写",
                       "passed": 0, "total": 0, "failed": 0, "skipped": 0,
                       "collect_errors": 1, "duration_ms": 0, "command": "",
                       "output_tail": failure, "test_files": copied,
                       "test_report": report, "test_report_path": path,
                       "error_code": "FAILED_TEST"},
            "report": report,
        }

    junit_path = os.path.join(run_dir, ".autflow", "junit-%s.xml" % _safe_name(node.get("id")))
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
    result = _run_process(argv, run_dir, timeout)
    cases = _xml_cases(junit_path, run_dir) or _output_cases(result["output"])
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
            result = _run_process(argv, stage, timeout)
            cases = _xml_cases(junit_path, stage) or _output_cases(result["output"])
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
            guess = failure_owner(result["output"], run_dir)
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
    local_import_missing = False
    implementation_import_missing = False
    if result["timeout"]:
        error_code = "FAILED_TIMEOUT"
        reason = "测试执行超过 %d 秒，已强制终止进程树" % timeout
    elif code == 0 and not cases:
        error_code = "FAILED_TEST"
        reason = "pytest 退出码为 0，但没有收集到任何测试用例"
    elif code == 0 and not any(case.get("status") == "passed" for case in cases):
        scoped_cases = _task_scoped_cases(cases, task or node)
        all_manual = bool(scoped_cases) and all(
            is_manual_verification_case(case) for case in scoped_cases)
        missing = uncovered_acceptance(task or node, cases)
        if not all_manual:
            error_code = "FAILED_COVERAGE"
            reason = "pytest 退出码为 0，但所有用例均已跳过，没有可验证的通过用例"
        elif missing and not coverage_within_tolerance(task or node, missing):
            error_code = "FAILED_COVERAGE"
            reason = "有未验证的验收条款：%s" % "、".join(
                "%s（%s）" % (item["id"], item["text"]) for item in missing)
    elif code == 0:
        missing = uncovered_acceptance(task or node, cases)
        if missing and not coverage_within_tolerance(task or node, missing):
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
    elif code in (1, 2, 4) and _missing_module_text(result["output"]):
        # pytest 的收集错误在不同入口/版本可能返回 2 或 4；不能只按退出码
        # 判断。缺第三方包是环境阻断；缺本地模块是导入/实现/测试路径问题，
        # 绝不能笼统判成 FAILED_ENV 后卡人工。
        missing_module = _missing_module_text(result["output"])
        if _local_missing_module(missing_module, workspace, source_root):
            error_code = "FAILED_IMPORT"
            reason = "测试/实现导入了本地不存在的模块：%s；%s" % (
                missing_module, last_lines(result["output"], 6))
            local_import_missing = True
        else:
            error_code = "FAILED_ENV"
            reason = "执行测试时缺少模块：%s；请检查项目依赖声明和测试环境" % missing_module
        collect_errors = max(
            len(re.findall(r"(?im)^ERROR collecting", result["output"])),
            1,
        )
    elif code in (1, 2, 4) and _implementation_import_error(result["output"]):
        # pytest may report a collection ImportError as exit 4 when a generated
        # test file fails during import. If the traceback reaches src/app/lib,
        # this is an implementation failure and must trigger implementation repair.
        collect_errors = max(
            len(re.findall(r"(?im)^ERROR collecting", result["output"])),
            1,
        )
        implementation_error = _implementation_import_error(result["output"])
        implementation_import_missing = True
        error_code = "FAILED_IMPORT"
        reason = "实现代码导入失败：%s；%s" % (
            implementation_error, last_lines(result["output"], 6))
    elif code == 2:
        collect_errors = max(
            len(re.findall(r"(?im)^ERROR collecting", result["output"])),
            1,
        )
        implementation_error = _implementation_import_error(result["output"])
        if implementation_error:
            implementation_import_missing = True
            error_code = "FAILED_IMPORT"
            reason = "实现代码导入失败：%s；%s" % (
                implementation_error, last_lines(result["output"], 6))
        else:
            error_code = _test_error(result["output"]) or "FAILED_TEST"
            reason = "测试收集失败：%s" % last_lines(result["output"], 6)
    elif code == 1 and _implementation_import_error(result["output"]):
        implementation_error = _implementation_import_error(result["output"])
        implementation_import_missing = True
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

    report_extra = {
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
    }
    if local_import_missing:
        report_extra.update({
            "failure_owner": "test",
            "owner_uncertain": True,
            "test_repairable": True,
        })
    if implementation_import_missing:
        report_extra.update({
            "failure_owner": "implementation",
            "test_repairable": False,
        })
    report = build_report(
        task or node, cases, collect_errors=collect_errors, error_code=error_code,
        extra=report_extra,
    )
    path = write_report(workspace, report, stage, node)
    output = {
        "artifact": "test-v1",
        "summary": ("测试通过 %d/%d" % (report["summary"]["passed"],
                                         len(report["cases"]))
                    if not error_code and report["summary"]["passed"]
                    else ("等待人工验证 %d 条" % len(report.get("manual_pending") or [])
                          if not error_code else reason)),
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
        "manual_pending": report.get("manual_pending") or [],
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
        "description": "读取工作区里的业务代码或已有测试。可只读片段（start_line/limit）。",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "description": "从第几行开始（1 起），默认 1"},
            "limit": {"type": "integer", "description": "最多读多少行，默认整文件"},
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


def _design_docs_context(workspace, task, limit=6000):
    """读取与本任务模块相关的设计文档契约（枚举值/错误码/字段名/接口以此为准）。"""
    root = os.path.abspath(workspace)
    task = task or {}
    ids = []

    def add(value):
        value = str(value or "").strip().lower()
        if re.fullmatch(r"m\d+", value) and value not in ids:
            ids.append(value)

    add(task.get("module_id"))
    for path in (task.get("files") or []):
        match = re.search(r"(?:^|[/\\])(m\d+)(?:[/\\]|$)", str(path or "").lower())
        if match:
            add(match.group(1))
    for source in (task.get("acceptance_sources") or []):
        for part in re.split(r"[/\s]+", str(source or "").lower()):
            add(part)
    blocks, total = [], 0
    for module in ids[:2]:
        for name in ("design-%s.md" % module, "design-%s.md" % module.upper()):
            full = os.path.join(root, "docs", name)
            if not os.path.isfile(full):
                continue
            text = _read_text(full).strip()
            if not text:
                continue
            remain = limit - total
            if remain < 300:
                break
            if len(text) > remain:
                text = text[:max(200, remain - 60)].rstrip() + "\n…（设计文档过长已截断）"
            blocks.append("### docs/%s\n%s" % (name, text))
            total += len(text) + len(name) + 20
            break
    return "\n\n".join(blocks)


def _interface_manifest_entries(workspace, module_id=None):
    """Read the platform-frozen module interface manifest, if present.

    Design nodes write this file after their document is generated; it is the
    single machine-readable source for implementation and test interfaces.
    Returns ``(module_id, raw_entry)`` pairs.  ``module_id=None`` returns all
    modules (used by project-wide/integration tests).
    """
    path = os.path.join(os.path.abspath(workspace),
                        ".autflow", "interface-manifest.json")
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    modules = data.get("modules") or {}
    if not isinstance(modules, dict):
        return []
    wanted = str(module_id or "").strip().lower()
    rows = []
    for mid, item in sorted(modules.items()):
        if wanted and str(mid).strip().lower() != wanted:
            continue
        if not isinstance(item, dict):
            continue
        for entry in item.get("public_api") or []:
            text = str(entry or "").strip()
            if text:
                rows.append((str(mid), text))
    return rows


def _design_interface_manifest(workspace, task, limit=3200, actual_only=False):
    """从设计文档的 JSON 契约里提取本模块的公开接口清单。

    测试生成器此前只能看到“当前实现里的函数”或自己猜内部 handler 名。
    实现前冻结测试时还没有实现可看，最终测试又必须使用规格明确声明的入口。
    这里把设计文档里已声明的 HTTP 路由、公开函数签名和模块契约 public_api
    汇总成一份确定清单，供 TestGenAgent 直接引用。

    actual_only=True 用于实现完成后的测试重建：只保留当前工作区真实存在
    模块的 public_api 入口，避免把设计稿里从未落地的模块名继续写进测试。
    """
    root = os.path.abspath(workspace)
    task = task or {}

    def entry_module_exists(value):
        match = re.match(r"([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)", str(value or ""))
        if not match:
            return True
        parts = match.group(1).split(".")
        for names in (parts, parts[:-1]):
            if len(names) < 2:
                continue
            stem = os.path.join(root, *names)
            if (os.path.isfile(stem + ".py")
                    or os.path.isfile(os.path.join(stem, "__init__.py"))):
                return True
        return False

    doc_dir = os.path.join(root, "docs")
    if not os.path.isdir(doc_dir):
        return ""
    try:
        docs = sorted(name for name in os.listdir(doc_dir)
                      if re.match(r"design.*\.md$", name, re.I))
    except OSError:
        return ""
    module_id = str(task.get("module_id") or "").strip().lower()
    whole_project = module_id in ("", "app", "int")
    if not whole_project:
        pattern = re.compile(r"(?:^|[-_])%s(?:[-_.]|$)" % re.escape(module_id))
        docs = [name for name in docs if pattern.search(name.lower()) or
                module_id in _read_text(os.path.join(doc_dir, name)).lower()[:4000]]
    lines = []
    seen = set()
    public_api = [str(item).strip() for item in (task.get("public_api") or [])
                  if str(item).strip()]
    missing_public = []
    if actual_only:
        kept = []
        for item in public_api:
            if entry_module_exists(item):
                kept.append(item)
            else:
                missing_public.append(item)
        public_api = kept
    if public_api:
        lines.append(
            "实现中存在的模块公开入口（已按当前工作区校验）："
            if actual_only else "契约登记的模块公开入口（必须优先使用）：")
        lines.extend("- " + item for item in public_api)
    blocks_total = 0
    manifest_rows = _interface_manifest_entries(
        root, None if whole_project else module_id)
    for mid, value in manifest_rows:
        if actual_only and not entry_module_exists(value):
            missing_public.append(value)
            continue
        key = "api " + value
        if key in seen:
            continue
        seen.add(key)
        lines.append(
            "- 冻结接口清单：%s（模块 %s；来源 .autflow/interface-manifest.json）"
            % (value, mid))
        blocks_total += 1
        if blocks_total >= 28:
            break
    for name in docs:
        text = _read_text(os.path.join(doc_dir, name))
        for match in re.finditer(r"```json\s*(\{.*?\})\s*```", text, re.S):
            try:
                data = json.loads(match.group(1))
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            public_entries = data.get("public_api") or []
            if isinstance(public_entries, list):
                for item in public_entries:
                    value = str(item or "").strip()
                    if not value:
                        continue
                    if actual_only and not entry_module_exists(value):
                        missing_public.append(value)
                        continue
                    key = "api " + value
                    if key in seen:
                        continue
                    seen.add(key)
                    lines.append(
                        "- Python 公开入口：%s（完整点路径，可直接 import；来源 docs/%s）"
                        % (value, name))
                    blocks_total += 1
                    if blocks_total >= 28:
                        break
            if blocks_total >= 28:
                break
            endpoints = data.get("endpoints") or data.get("interfaces") or []
            if isinstance(endpoints, dict):
                endpoints = list(endpoints.values())
            if not isinstance(endpoints, list):
                continue
            for item in endpoints:
                if not isinstance(item, dict):
                    continue
                method = str(item.get("method") or "").strip().upper()
                path = str(item.get("path") or "").strip()
                signature = str(item.get("signature") or "").strip()
                name_text = str(item.get("name") or item.get("id") or "").strip()
                if method and path:
                    key = "http " + method + " " + path
                    text_line = "%s %s" % (method, path)
                elif signature:
                    key = "sig " + signature
                    text_line = signature
                elif name_text:
                    key = "name " + name_text
                    text_line = name_text
                else:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                detail = []
                if name_text and name_text not in text_line:
                    detail.append(name_text)
                kind = str(item.get("kind") or "").strip()
                if kind:
                    detail.append(kind)
                summary = str(item.get("summary") or "").strip()
                if summary:
                    detail.append(summary[:80])
                lines.append("- %s（%s；来源 docs/%s）" % (
                    text_line, "；".join(detail) or "设计契约", name))
                blocks_total += 1
                if blocks_total >= 28:
                    break
            if blocks_total >= 28:
                break
        if blocks_total >= 28:
            break
    if not lines:
        return ""
    lines.insert(0, "【设计公开接口清单（只能用清单内入口，禁止猜内部 handler 名）】")
    while len("\n".join(lines)) > limit and lines:
        lines.pop()
    if len(lines) > 11:
        lines = lines[:11]
        lines.append("- …（清单过长已截断，请用 read_file 读取设计文档核对）")
    if missing_public:
        lines.append("（以下设计 public_api 在当前实现中不存在，测试禁止引用：%s）"
                     % "、".join(dict.fromkeys(missing_public)))
    return "\n".join(lines)


def _design_docs_for_module(workspace, task):
    """Return design document names that belong to the task's module."""
    root = os.path.abspath(workspace)
    doc_dir = os.path.join(root, "docs")
    if not os.path.isdir(doc_dir):
        return []
    try:
        docs = sorted(name for name in os.listdir(doc_dir)
                      if re.match(r"design.*\.md$", name, re.I))
    except OSError:
        return []
    module_id = str((task or {}).get("module_id") or "").strip().lower()
    if module_id in ("", "app", "int"):
        return docs
    pattern = re.compile(r"(?:^|[-_])%s(?:[-_.]|$)" % re.escape(module_id))
    return [name for name in docs if pattern.search(name.lower()) or
            module_id in _read_text(os.path.join(doc_dir, name)).lower()[:4000]]


def _api_entry_symbol(value):
    """Extract a normalised final symbol name from a declared API entry.

    Accepts ``src.m2.healthcheck.handle_request``, ``handle_request(...)``,
    ``src/m2/healthcheck.py:handle_request`` and camelCase JS-style exports.
    Returns ``(module_dotted, symbol_snake)``; module may be empty.
    """
    text = str(value or "").strip()
    if not text or text.startswith(("GET ", "POST ", "PUT ", "PATCH ", "DELETE ")):
        return "", ""
    text = text.split("(", 1)[0].strip()
    if "::" in text:
        text = text.rsplit("::", 1)[-1]
    if ":" in text:
        text = text.rsplit(":", 1)[-1]
    text = text.replace("\\", "/")
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
        if text.endswith(".py"):
            text = text[:-3]
    parts = [part for part in re.split(r"[.\s]+", text) if part]
    if not parts:
        return "", ""
    name = parts[-1]
    normalized = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name).lower()
    normalized = re.sub(r"[^a-z0-9_]+", "_", normalized).strip("_")
    module = ".".join(parts[:-1])
    return module, normalized


def _declared_python_api(workspace, task):
    """Read exact ``public_api`` declarations from design docs and task.

    Returns ``(declared_modules, declared_globals)`` where the first maps a
    dotted module path to allowed symbol names, and the second is a fallback
    for older docs whose design_notes.moduleExports lack module paths.
    Normalisation handles camelCase -> snake_case, so old drafts still catch
    invented REST handlers while allowing the documented business functions.
    """
    modules = {}
    globals_ = set()
    task = task or {}
    for item in (task.get("public_api") or []):
        module, symbol = _api_entry_symbol(item)
        if not symbol:
            continue
        if module:
            modules.setdefault(module, set()).add(symbol)
        else:
            globals_.add(symbol)
    module_id = str(task.get("module_id") or "").strip().lower()
    for _mid, item in _interface_manifest_entries(
            workspace, None if module_id in ("", "app", "int") else module_id):
        module, symbol = _api_entry_symbol(item)
        if not symbol:
            continue
        if module:
            modules.setdefault(module, set()).add(symbol)
        else:
            globals_.add(symbol)
    for name in _design_docs_for_module(workspace, task):
        text = _read_text(os.path.join(os.path.abspath(workspace), "docs", name))
        for match in re.finditer(r"```json\s*(\{.*?\})\s*```", text, re.S):
            try:
                data = json.loads(match.group(1))
            except (ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            entries = data.get("public_api") or []
            if isinstance(entries, list):
                for item in entries:
                    module, symbol = _api_entry_symbol(item)
                    if not symbol:
                        continue
                    if module:
                        modules.setdefault(module, set()).add(symbol)
                    else:
                        globals_.add(symbol)
            notes = data.get("design_notes") or []
            if isinstance(notes, list):
                for note in notes:
                    if not isinstance(note, dict):
                        continue
                    exports = note.get("moduleExports") or []
                    if isinstance(exports, str):
                        exports = [exports]
                    if not isinstance(exports, list):
                        continue
                    for item in exports:
                        _, symbol = _api_entry_symbol(item)
                        if symbol:
                            globals_.add(symbol)
    return modules, globals_


def declared_interface_problems(workspace, stage, test_files, task, module_files=None,
                                require_actual=False):
    """Find local imports in tests that no design/implementation declares.

    Only imports into this task's own implementation files are checked. When a
    design or task declares public_api (or at least moduleExports), that
    declaration is the test-call boundary: names that merely happen to be
    exported by the implementation remain undeclared and are rejected before
    a test can be frozen. Modules with no declaration at all fall back to the
    actual exports (the legacy behavior).
    """
    declared_modules, declared_globals = _declared_python_api(workspace, task)
    if not declared_modules and not declared_globals and not require_actual:
        return []
    root = os.path.abspath(stage)
    module_set = {str(path).replace("\\", "/") for path in (module_files or [])}
    problems = []
    for rel in test_files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        try:
            test_path, normalized = _relative_file(root, rel)
            tree = ast.parse(_read_text(test_path), filename=normalized)
        except (OSError, SyntaxError, ValueError):
            continue
        for item in ast.walk(tree):
            if not isinstance(item, ast.ImportFrom):
                continue
            target, resolved = _python_import_target(
                root, test_path, item.module or "", item.level)
            if not resolved:
                continue
            module_rel = resolved.replace(".", "/")
            if not any(module_rel + suffix in module_set
                       for suffix in (".py", "/__init__.py")):
                continue
            if target and os.path.isdir(target):
                target_file = os.path.join(target, "__init__.py")
            else:
                target_file = target
            actual = (_python_module_exports(target_file)
                      if target_file and os.path.isfile(target_file) else None)
            allowed = declared_modules.get(resolved, set())
            for alias in item.names:
                name = alias.name
                if name == "*":
                    continue
                child, _ = _python_import_target(
                    root, test_path, resolved + "." + name, 0)
                if child:
                    continue
                _, normalized_name = _api_entry_symbol(name)
                declared = (normalized_name in allowed
                            or normalized_name in declared_globals)
                has_declaration = bool(declared_modules or declared_globals)
                if actual is not None and require_actual and name not in actual:
                    problems.append(
                        "%s 导入了当前实现未导出的入口：%s.%s"
                        % (normalized, resolved, name))
                    continue
                if declared:
                    continue
                if has_declaration:
                    problems.append(
                        "%s 导入了设计/契约未声明的入口：%s.%s"
                        % (normalized, resolved, name))
    return sorted(set(problems))


def declared_public_api_entries(workspace, task):
    """Return raw design/task public_api dotted entries for a module task."""
    root = os.path.abspath(workspace)
    task = task or {}
    entries = []

    def collect(values):
        for item in values or []:
            text = str(item or "").strip()
            if not text or text.startswith(("GET ", "POST ", "PUT ", "PATCH ", "DELETE ")):
                continue
            text = re.sub(r"\(.*$", "", text).strip()
            if "::" in text:
                text = text.rsplit("::", 1)[-1]
            if ":" in text:
                text = text.rsplit(":", 1)[-1]
            match = re.match(
                r"^([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)\.([A-Za-z_]\w*)$", text)
            if not match:
                continue
            entry = "%s.%s" % match.groups()
            if entry not in entries:
                entries.append(entry)

    collect(task.get("public_api") or [])
    module_id = str(task.get("module_id") or
                    (task.get("source") or {}).get("module_id") or "").strip().lower()
    doc_dir = os.path.join(root, "docs")
    names = []
    if os.path.isdir(doc_dir):
        try:
            for name in sorted(os.listdir(doc_dir)):
                if not re.match(r"design.*\.md$", name, re.I):
                    continue
                if module_id and re.search(
                        r"(?:^|[-_])%s(?:[-_.]|$)" % re.escape(module_id),
                        name.lower()):
                    names.append(name)
        except OSError:
            names = []
    if not names:
        names = _design_docs_for_module(root, task)
    for name in names:
        text = _read_text(os.path.join(doc_dir, name))
        for match in re.finditer(r"```json\s*(\{.*?\})\s*```", text, re.S):
            try:
                data = json.loads(match.group(1))
            except (ValueError, TypeError):
                continue
            if isinstance(data, dict):
                collect(data.get("public_api") or [])
    for _mid, raw in _interface_manifest_entries(
            root, None if not module_id or module_id in ("app", "int") else module_id):
        collect([raw])
    return entries


def task_public_api_entries(workspace, task):
    """Return declared public_api entries owned by the current task's files."""
    entries = declared_public_api_entries(workspace, task)
    task = task or {}
    files = []
    for key in ("allowed_write", "files"):
        for path in task.get(key) or []:
            path = str(path or "").replace("\\", "/").strip()
            if path:
                files.append(path)
    if not files:
        return entries
    owned = []
    for entry in entries:
        module = entry.rsplit(".", 1)[0].replace(".", "/")
        candidates = (module + ".py", module + "/__init__.py")
        if any(path in candidates for path in files):
            owned.append(entry)
    return owned


def task_public_api_prompt_entries(workspace, task):
    """Return owned public_api entries for codegen prompts, keeping signatures."""
    names = task_public_api_entries(workspace, task)
    raw = _task_public_api_raw(workspace, task)
    by_name = {}
    for entry in raw:
        module, symbol = _api_entry_symbol(entry)
        if module and symbol:
            by_name[module + "." + symbol] = entry
    return [by_name.get(entry, entry) for entry in names]


def _declared_public_api_raw(workspace, task):
    """Return raw public_api declarations, preserving call signatures."""
    root = os.path.abspath(workspace)
    task = task or {}
    entries = []

    def add(value):
        text = str(value or "").strip()
        if not text or "(" not in text:
            return
        if text.startswith(("GET ", "POST ", "PUT ", "PATCH ", "DELETE ")):
            return
        if text not in entries:
            entries.append(text)

    for item in (task.get("public_api") or []):
        add(item)
    module_id = str(task.get("module_id") or "").strip().lower()
    whole_project = module_id in ("", "app", "int")
    for _mid, item in _interface_manifest_entries(
            root, None if whole_project else module_id):
        add(item)
    for name in _design_docs_for_module(root, task):
        text = _read_text(os.path.join(root, "docs", name))
        for match in re.finditer(r"```json\s*(\{.*?\})\s*```", text, re.S):
            try:
                data = json.loads(match.group(1))
            except (ValueError, TypeError):
                continue
            if isinstance(data, dict):
                for item in (data.get("public_api") or []):
                    add(item)
    return entries


def _task_public_api_raw(workspace, task):
    """Raw signatures owned by the current task's implementation files."""
    task = task or {}
    files = []
    for key in ("allowed_write", "files"):
        for path in (task.get(key) or []):
            path = str(path or "").replace("\\", "/").strip()
            if path:
                files.append(path)
    entries = _declared_public_api_raw(workspace, task)
    if not files:
        return entries
    owned = []
    for entry in entries:
        module, symbol = _api_entry_symbol(entry)
        if not module or not symbol:
            continue
        module_path = module.replace(".", "/")
        if any(path in (module_path + ".py", module_path + "/__init__.py")
               for path in files):
            owned.append(entry)
    return owned


def _parse_public_api_signature(entry):
    """Parse ``pkg.module.func(args) -> Return`` into an AST signature."""
    text = str(entry or "").strip()
    first = text.find("(")
    if first < 0:
        return None
    head = text[:first].strip()
    if not re.match(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$", head):
        return None
    depth = 0
    end = -1
    for index in range(first, len(text)):
        char = text[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                end = index
                break
    if end < 0:
        return None
    args_text = text[first + 1:end]
    tail = text[end + 1:].strip()
    ret_text = ""
    if tail:
        if not tail.startswith("->"):
            return None
        ret_text = tail[2:].strip()
    try:
        parsed = ast.parse("def _f(%s): pass" % args_text)
    except (SyntaxError, ValueError):
        return None
    func = parsed.body[0]
    if ret_text:
        try:
            ast.parse(ret_text, mode="eval")
        except (SyntaxError, ValueError):
            return None
    module, symbol = head.rsplit(".", 1)
    return {"module": module, "symbol": symbol,
            "args": func.args, "ret": ret_text}


def _signature_arg_items(args):
    items = []
    for arg in args.posonlyargs:
        items.append((arg.arg, "posonly", False))
    defaults = [None] * (len(args.args) - len(args.defaults)) + list(args.defaults)
    for arg, default in zip(args.args, defaults):
        items.append((arg.arg, "pos", default is not None))
    if args.vararg:
        items.append((args.vararg.arg, "vararg", False))
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        items.append((arg.arg, "kwonly", default is not None))
    if args.kwarg:
        items.append((args.kwarg.arg, "kwarg", False))
    return items


def _annotation_import_aliases(tree, module):
    """Map simple annotation names to the fully qualified names they refer to."""
    aliases = {}
    module = str(module or "")
    parts = module.split(".") if module else []
    for item in tree.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            aliases.setdefault(item.name, module + "." + item.name if module else item.name)
        elif isinstance(item, ast.Assign):
            for target in item.targets:
                if isinstance(target, ast.Name):
                    aliases.setdefault(target.id, module + "." + target.id if module else target.id)
        elif isinstance(item, ast.ImportFrom):
            base = item.module or ""
            if item.level:
                base = ".".join(parts[:-item.level])
                if item.module:
                    base = (base + "." if base else "") + item.module
            for alias in item.names:
                if alias.name == "*":
                    continue
                aliases[alias.asname or alias.name] = (
                    (base + "." if base else "") + alias.name)
        elif isinstance(item, ast.Import):
            for alias in item.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
                else:
                    aliases[alias.name.split(".")[0]] = alias.name
    return aliases


def _split_annotation_top(text, separator):
    parts = []
    depth = 0
    start = 0
    for index, char in enumerate(text):
        if char in "[(":
            depth += 1
        elif char in "])":
            depth = max(0, depth - 1)
        elif char == separator and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _annotation_parts(text):
    if "[" in text and text.endswith("]"):
        base = text.split("[", 1)[0]
        inner = text[len(base) + 1:-1]
        return base, _split_annotation_top(inner, ",")
    return text, []


def _normalize_annotation_text(node, module="", aliases=None):
    aliases = aliases or {}
    builtin = {"List": "list", "Dict": "dict", "Tuple": "tuple",
               "Set": "set", "FrozenSet": "frozenset", "Type": "type"}

    def canonical(text):
        text = str(text or "").replace(" ", "")
        changed = True
        while changed:
            changed = False
            for prefix in ("typing.", "datetime.", "pathlib.",
                           "collections.abc."):
                if text.startswith(prefix) and len(text) > len(prefix):
                    text = text[len(prefix):]
                    changed = True
        return builtin.get(text, text)

    def render(item):
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            try:
                return render(ast.parse(item.value, mode="eval").body)
            except (SyntaxError, ValueError):
                return item.value.replace(" ", "")
        if isinstance(item, ast.Name):
            if item.id in builtin:
                return builtin[item.id]
            target = aliases.get(item.id, item.id)
            return canonical(target)
        if isinstance(item, ast.Attribute):
            return canonical(ast.unparse(item))
        if isinstance(item, ast.Subscript):
            base = render(item.value)
            args = (item.slice.elts if isinstance(item.slice, ast.Tuple)
                    else [item.slice])
            parts = [render(arg) for arg in args]
            if base == "Optional":
                return "|".join(parts + ["None"])
            if base == "Union":
                return "|".join(parts)
            return base + "[" + ",".join(parts) + "]"
        if isinstance(item, ast.BinOp) and isinstance(item.op, ast.BitOr):
            return render(item.left) + "|" + render(item.right)
        return canonical(ast.unparse(item))

    return render(node)


def _annotations_compatible(design, implementation):
    """Compare annotations by structure: unions, bare containers and typing aliases."""
    if design == implementation:
        return True
    design_parts = _split_annotation_top(design, "|")
    impl_parts = _split_annotation_top(implementation, "|")
    if len(design_parts) > 1 or len(impl_parts) > 1:
        if len(design_parts) != len(impl_parts):
            return False
        remaining = list(impl_parts)
        for part in design_parts:
            found = next((item for item in remaining
                          if _annotations_compatible(part, item)), None)
            if found is None:
                return False
            remaining.remove(found)
        return not remaining
    d_base, d_args = _annotation_parts(design)
    i_base, i_args = _annotation_parts(implementation)
    if d_base != i_base:
        return False
    if not d_args or not i_args:
        return not d_args or not i_args
    if len(d_args) != len(i_args):
        return False
    return all(_annotations_compatible(d, i) for d, i in zip(d_args, i_args))


def _public_api_signature_problem(declared, impl_node, module="", aliases=None,
                                  known_models=None):
    """Compare a design signature with the actual top-level implementation."""
    if impl_node is None:
        return "公开入口不存在"
    design_args = _signature_arg_items(declared["args"])
    impl_args = _signature_arg_items(impl_node.args)
    if design_args and design_args[0][0] in ("self", "cls"):
        design_args = design_args[1:]
    if impl_args and impl_args[0][0] in ("self", "cls"):
        impl_args = impl_args[1:]
    impl_by_name = {name: (kind, has_default)
                    for name, kind, has_default in impl_args}
    design_names = {name for name, _kind, _default in design_args}
    for name, kind, has_default in design_args:
        if name not in impl_by_name:
            return "缺少参数 %s" % name
        impl_kind, impl_has_default = impl_by_name[name]
        if kind == "vararg" and impl_kind != "vararg":
            return "参数 %s 应为 *args" % name
        if kind == "kwarg" and impl_kind != "kwarg":
            return "参数 %s 应为 **kwargs" % name
        if kind in ("pos", "posonly") and impl_kind not in ("pos", "posonly"):
            return "参数 %s 应为位置参数" % name
        if kind == "kwonly" and impl_kind != "kwonly":
            return "参数 %s 应为仅关键字参数" % name
        if has_default and not impl_has_default:
            return "参数 %s 应有默认值" % name
    for name, kind, has_default in impl_args:
        if (name not in design_names and not has_default
                and kind in ("pos", "posonly", "kwonly")):
            return "实现额外要求参数 %s" % name
    if declared["ret"] and impl_node.returns is not None:
        try:
            design_ret = ast.parse(declared["ret"], mode="eval").body
        except (SyntaxError, ValueError):
            design_ret = None
        if design_ret is not None:
            design_text = _normalize_annotation_text(
                design_ret, module, aliases)
            implementation_text = _normalize_annotation_text(
                impl_node.returns, module, aliases)
            if not _annotations_compatible(design_text, implementation_text):
                returns_public_model = (
                    design_text in ("dict", "dict[str,Any]")
                    and implementation_text in set(known_models or ())
                )
                if not returns_public_model:
                    return "返回类型不一致（设计 %s，实现 %s）" % (
                        declared["ret"], ast.unparse(impl_node.returns))
    return ""


def design_public_api_problems(workspace, task):
    """Find design public_api entries the current implementation does not export."""
    root = os.path.abspath(workspace)
    task = task or {}
    if not str(task.get("module_id") or "").strip():
        return []
    problems = []
    entries = task_public_api_entries(root, task)
    known_models = {entry for entry in entries if ".models." in entry}
    for entry in entries:
        module, symbol = entry.rsplit(".", 1)
        stem = os.path.join(root, *module.split("."))
        target = stem + ".py"
        if not os.path.isfile(target):
            target = os.path.join(stem, "__init__.py")
        if not os.path.isfile(target):
            problems.append("%s 的模块不存在" % entry)
            continue
        exports = _python_module_exports(target)
        if exports is not None and symbol not in exports:
            problems.append("%s 未导出 %s" % (entry, symbol))
    for raw in _task_public_api_raw(root, task):
        parsed = _parse_public_api_signature(raw)
        if not parsed:
            continue
        module, symbol = parsed["module"], parsed["symbol"]
        stem = os.path.join(root, *module.split("."))
        target = stem + ".py"
        if not os.path.isfile(target):
            target = os.path.join(stem, "__init__.py")
        if not os.path.isfile(target):
            continue
        try:
            tree = ast.parse(_read_text(target), filename=target)
        except (SyntaxError, ValueError):
            continue
        impl = None
        for item in tree.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == symbol:
                impl = item
                break
            if isinstance(item, ast.ClassDef) and item.name == symbol:
                for sub in item.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) and sub.name == "__init__":
                        impl = sub
                        break
                break
        aliases = _annotation_import_aliases(tree, module)
        siblings = os.path.join(root, *module.split(".")[:-1], "models.py")
        if os.path.isfile(siblings):
            try:
                sibling_tree = ast.parse(_read_text(siblings), filename=siblings)
                for item in sibling_tree.body:
                    if isinstance(item, (ast.ClassDef, ast.FunctionDef,
                                         ast.AsyncFunctionDef)):
                        aliases.setdefault(
                            item.name,
                            module.rsplit(".", 1)[0] + ".models." + item.name)
            except (SyntaxError, ValueError):
                pass
        problem = _public_api_signature_problem(
            parsed, impl, module, aliases, known_models=known_models)
        if problem:
            problems.append("%s 签名与设计不一致：%s" % (raw, problem))
    return sorted(set(problems))


def startup_smoke_problems(workspace, task, contract=None):
    """应用装配完成后检查公开运行入口可导入、可调用，启动脚本真实存在。"""
    task = task or {}
    if str(task.get("part") or "") != "integrate":
        return []
    root = os.path.abspath(workspace)
    contract = contract if isinstance(contract, dict) else {}
    integration = contract.get("integration") or {}
    runtime = ((contract.get("global") or {}).get("runtime") or {})
    start_command = str(integration.get("start_command")
                        or runtime.get("start_command") or "").strip()
    entry = str(integration.get("entry") or runtime.get("entry") or "").strip()
    problems = []
    if start_command and "start.sh" in start_command and not os.path.isfile(
            os.path.join(root, "start.sh")):
        problems.append("启动命令声明了 start.sh，但项目根没有该文件")
    if start_command:
        match = re.search(r"python(?:\d+(?:\.\d+)?)?\s+-m\s+([\w.]+)", start_command)
        if match:
            module = match.group(1)
            stem = os.path.join(root, *module.split("."))
            if not os.path.isfile(stem + ".py") and not os.path.isfile(
                    os.path.join(stem, "__init__.py")):
                problems.append("启动命令模块不存在：%s" % module)
    if entry:
        module, _, attr = entry.partition(":")
        module = module.strip().replace("\\", "/").replace("/", ".")
        if module.endswith(".py"):
            module = module[:-3]
        stem = os.path.join(root, *module.split("."))
        if not os.path.isfile(stem + ".py") and not os.path.isfile(
                os.path.join(stem, "__init__.py")):
            problems.append("运行入口模块不存在：%s" % entry)
        else:
            script = (
                "import importlib, sys\n"
                "module = importlib.import_module(sys.argv[1])\n"
                "attr = sys.argv[2]\n"
                "if attr and not callable(getattr(module, attr, None)):\n"
                "    raise SystemExit('入口属性不存在或不可调用: ' + attr)\n"
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
            env.setdefault("PYTHONIOENCODING", "utf-8")
            # 与测试执行、工具代理使用同一个工作区解释器；第三方依赖只装在
            # 工作区 .venv 里，用宿主解释器做导入冒烟会把依赖误判成入口错误。
            python_exe = venv_python(root) or sys.executable
            try:
                done = subprocess.run(
                    [python_exe, "-c", script, module, attr],
                    cwd=root, env=env, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=30)
            except (OSError, subprocess.TimeoutExpired) as exc:
                problems.append("运行入口导入失败：%s" % exc)
            else:
                if done.returncode != 0:
                    detail = (done.stderr or done.stdout or "").strip().splitlines()
                    problems.append("运行入口导入失败：%s" % (
                        detail[-1] if detail else "退出码 %s" % done.returncode))
    return sorted(set(problems))


def _business_context(workspace, limit=None, priority_files=None):
    """把工作区真实业务代码拼成 prompt 片段（带文件头，超长截断）。

    除 src/ 外也收根目录脚本（如规格要求的单文件入口 notes.py），否则
    单文件项目的测试生成器看不到任何实现代码，只能凭规格臆造导入路径。
    """
    limit = int(limit or _TEXT_LIMIT)
    root = os.path.abspath(workspace)
    src = os.path.join(root, "src")
    blocks, total = [], 0
    priority = {
        str(path or "").replace("\\", "/").lower(): index
        for index, path in enumerate(priority_files or [])
        if str(path or "").strip()
    }
    source_files = []
    if os.path.isdir(src):
        for dirpath, dirnames, filenames in os.walk(src):
            dirnames[:] = sorted(d for d in dirnames
                                 if d not in ("__pycache__", ".git", ".autflow"))
            for name in sorted(filenames):
                if not name.endswith((".py", ".js", ".mjs", ".cjs", ".html", ".css")):
                    continue
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, root).replace("\\", "/")
                source_files.append((rel, full, name))
    try:
        for name in sorted(os.listdir(root)):
            full = os.path.join(root, name)
            if not os.path.isfile(full):
                continue
            if not name.endswith((".py", ".js", ".mjs", ".cjs")):
                continue
            if name.startswith("test_") or name in ("conftest.py", "setup.py"):
                continue
            source_files.append((name, full, name))
    except OSError:
        pass
    if not source_files:
        return ""
    source_files.sort(key=lambda item: (
        priority.get(item[0].lower(), len(priority) + 1), item[0].lower()))
    def hidden_note(remaining):
        names = [rel for rel, _full, _name in remaining if rel]
        if not names:
            return ""
        shown = "、".join(names[:8])
        if len(names) > 8:
            shown += " 等 %d 个文件" % len(names)
        return ("\n\n# 内容过长已截断；以下文件未完整展示，写测试前请用 read_file "
                "读取真实源码：%s" % shown)

    for index, (rel, full, name) in enumerate(source_files):
        text = _read_text(full)
        if not text.strip():
            continue
        remain = limit - total
        if remain < 400:
            return "\n\n".join(blocks) + hidden_note(source_files[index:])
        partial = len(text) > remain - 200
        if partial:
            text = text[:max(200, remain - 260)].rstrip() + "\n# …（内容过长已截断）"
        ext = os.path.splitext(name)[1].lower()
        lang = {".py": "python", ".js": "javascript", ".mjs": "javascript",
                ".cjs": "javascript", ".html": "html", ".css": "css"}.get(ext, "text")
        block = "### %s\n```%s\n%s\n```" % (rel, lang, text.rstrip())
        blocks.append(block)
        total += len(block)
        if partial or total >= limit:
            return "\n\n".join(blocks) + hidden_note(source_files[index:])
    return "\n\n".join(blocks)


def _py_signature(args):
    """"def 参数表 -> 可读签名"，只用于 prompt 里的接口清单。"""
    parts = []
    positional = list(args.posonlyargs) + list(args.args)
    defaults = [None] * (len(positional) - len(args.defaults)) + list(args.defaults)
    for arg, default in zip(positional, defaults):
        text = arg.arg
        if default is not None:
            text += "=" + ast.unparse(default)
        parts.append(text)
    if args.vararg:
        parts.append("*" + args.vararg.arg)
    elif args.kwonlyargs:
        parts.append("*")
    for arg, default in zip(args.kwonlyargs, args.kw_defaults):
        text = arg.arg
        if default is not None:
            text += "=" + ast.unparse(default)
        parts.append(text)
    if args.kwarg:
        parts.append("**" + args.kwarg.arg)
    return "(" + ", ".join(parts) + ")"


def _py_literal_text(node, limit=80):
    """把 AST 常量节点渲染成接口清单里的值（超长截断）。"""
    if node is None:
        return ""
    try:
        text = repr(ast.literal_eval(node))
    except Exception:
        try:
            text = ast.unparse(node)
        except Exception:
            return ""
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    return text


def _python_api_surface(workspace, rels, limit=5000):
    """把真实公开接口压成签名清单，防止测试模型臆造 add_*/get_* 之类方法。

    除函数签名外还列出类/模块级公开常量（如 STATUS_*）、枚举取值和 dataclass
    字段默认值——测试模型最常猜错的正是这些值。
    """
    root = os.path.abspath(workspace)
    blocks, total = [], 0
    cap = int(limit or 5000)
    for rel in rels or []:
        rel = str(rel or "").replace("\\", "/")
        if not rel.lower().endswith(".py"):
            continue
        full = os.path.join(root, rel)
        if not os.path.isfile(full):
            continue
        try:
            tree = ast.parse(_read_text(full), filename=rel)
        except SyntaxError:
            continue
        rows = []
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                bases = ", ".join(ast.unparse(base) for base in node.bases)[:60]
                rows.append("class %s%s:" % (node.name, "(%s)" % bases if bases else ""))
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                            item.name == "__init__"):
                        rows.append("    __init__%s" % _py_signature(item.args))
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                            item.name != "__init__" and not item.name.startswith("_")):
                        rows.append("    %s%s" % (item.name, _py_signature(item.args)))
                for item in node.body:
                    if isinstance(item, ast.AnnAssign) and isinstance(
                            item.target, ast.Name):
                        default = _py_literal_text(item.value)
                        rows.append("    %s: %s%s" % (
                            item.target.id, ast.unparse(item.annotation),
                            (" = " + default) if default else ""))
                    elif isinstance(item, ast.Assign):
                        for target in item.targets:
                            if isinstance(target, ast.Name):
                                value = _py_literal_text(item.value)
                                rows.append("    %s%s" % (
                                    target.id, (" = " + value) if value else ""))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                    not node.name.startswith("_")):
                rows.append("%s%s" % (node.name, _py_signature(node.args)))
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and not target.id.startswith("_"):
                        value = _py_literal_text(node.value)
                        rows.append("%s%s" % (target.id, (" = " + value) if value else ""))
            elif isinstance(node, ast.AnnAssign) and isinstance(
                    node.target, ast.Name) and not node.target.id.startswith("_"):
                value = _py_literal_text(node.value)
                rows.append("%s: %s%s" % (
                    node.target.id, ast.unparse(node.annotation),
                    (" = " + value) if value else ""))
        if not rows:
            continue
        block = "### %s\n%s" % (rel, "\n".join(rows))
        if total + len(block) > cap:
            blocks.append(block[:max(0, cap - total)])
            break
        blocks.append(block)
        total += len(block)
    return "\n".join(blocks)


def _allowed_test_rel(rel):
    """落盘白名单：Python pytest 或 Node 内置测试文件；src/ 下一律拒绝。"""
    rel = str(rel or "").replace("\\", "/").strip("/")
    if not rel or rel.startswith("src/") or "/../" in "/" + rel:
        return False
    name = rel.rsplit("/", 1)[-1]
    python_test = name.startswith("test_") and name.endswith(".py")
    node_test = bool(re.search(r"\.(?:test|spec)\.(?:js|mjs|cjs)$", name, re.I))
    if not (python_test or node_test):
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
    node_test = bool(re.search(r"\b(?:test|it)\s*\(", body))
    if "def test_" not in body and not node_test:
        return "没有可识别的测试用例"
    if "__wrapped__" in body or ".__dict__" in body:
        return "包含违规写法 __wrapped__/__dict__（路由函数没有装饰器属性，必须按真实签名直调）"
    if re.search(r"\bexec\s*\(", body) and "src." in body:
        return "测试禁止用 exec 动态改写/加载业务代码；业务代码报错应让测试真实失败"
    if "assert" not in body and "pytest.raises" not in body:
        return "没有断言"
    # 测试只能调用真实业务入口，不能把 HTTP 路由/字段校验/持久化逻辑
    # 复制进测试再自己验证自己（例如在测试里实现 _apply_put/_handle_post）。
    fake_entry = re.search(
        r"(?mi)^\s*def\s+_(?:apply|handle|route|dispatch|serve|process)_"
        r"(?:get|post|put|delete|patch|request|http)\b", body)
    if fake_entry:
        return ("测试内实现了 HTTP 路由/业务处理 helper（%s）；"
                "测试必须调用产品真实入口，禁止复制业务逻辑或自造请求-响应"
                % fake_entry.group(0).strip())
    handler_base = re.search(
        r"(?mi)^\s*class\s+\w+\s*\([^)]*"
        r"(?:BaseHTTPRequestHandler|SimpleHTTPRequestHandler|HTTPServer)[^)]*\)",
        body)
    if handler_base:
        return ("测试文件自定义了 HTTP 服务端处理类；"
                "必须通过 subprocess 启动真实产品入口或调用真实应用入口，"
                "禁止在测试里模拟路由和响应")
    if re.search(r"(?mi)^\s*def\s+do_(?:GET|POST|PUT|DELETE|PATCH|HEAD)\b", body):
        return "测试文件实现了 do_GET/do_POST 之类的 HTTP 处理器，属于伪造产品服务"
    if re.search(r"\b(?:HTTPServer|ThreadingHTTPServer|serve_forever)\s*\(", body):
        return "测试文件自行启动/实现 HTTP 服务器，必须启动真实产品入口"
    hardcoded = re.search(
        r"(?i)https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0):(\d+)", body)
    if hardcoded and int(hardcoded.group(1) or 0) not in (0, 8000):
        return ("测试写死了端口 %s；必须使用由 OS 分配的临时端口"
                "（规格明确固定 8000 的单文件脚本除外）" % hardcoded.group(1))
    direct_db = re.search(
        r"(?mi)\b(?:sqlite3\.connect|connect)\s*\(\s*['\"](?:\./|src/|data/)?"
        r"(?:notes|app|main|prod|production|development)\.(?:db|sqlite3?)['\"]",
        body)
    if direct_db:
        return ("测试直接打开共享数据库文件；必须把数据库指向 tmp_path/临时目录，"
                "避免污染开发数据或依赖已有数据")
    # 只有 assert True / self.assertTrue(True) 的测试文件不能算验收证据。
    # 即使带产品 import 也必须拦截，避免“导入过产品”却只写恒真空壳。
    assert_lines = re.findall(
        r"(?mi)^\s*(?:assert\b[^\n]*|self\.assert\w*\([^\n]*\))\s*$", body)
    if assert_lines and all(_trivial_test_assertion(line) for line in assert_lines):
        return ("所有断言都是恒真占位（如 assert True / assert 1 == 1），"
                "没有验证任何真实产品行为")
    # 测试不能在文件里自己造返回值再断言自己的 helper。识别没有任何产品
    # 依赖（导入/子进程/HTTP/协议调用）却定义本地 helper 并被断言的文件。
    product_markers = bool(re.search(
        r"(?mi)(?:^\s*(?:from|import)\s+(?!pytest\b|os\b|sys\b|json\b|re\b|"
        r"pathlib\b|tempfile\b|shutil\b|subprocess\b|datetime\b|sqlite3\b|"
        r"time\b|unittest\b|typing\b|math\b|random\b|collections\b|itertools\b|"
        r"functools\b|contextlib\b|socket\b|urllib\b|http\b|threading\b)\w+"
        r"|\b(?:subprocess|requests|httpx|urllib\.request|socket|TestClient|"
        r"test_client|app\.test_client|pytest\.raises)\b)", body))
    local_helpers = re.findall(
        r"(?mi)^\s*def\s+(?!test_)([A-Za-z_]\w*)\s*\(", body)
    if local_helpers and not product_markers:
        return ("测试只定义并断言了自造的 helper（%s），没有任何产品入口/依赖调用；"
                "必须真实调用产品并断言其返回值" % "、".join(local_helpers[:4]))
    return ""


def _test_generation_requires_change(attempt, changed_tests, rework):
    """失败重试才要求测试文件真的发生变化。

    上游回退会把原本正确的测试节点重新排队，这不是测试失败重试；此时模型
    可能生成与工作区完全相同的测试，必须允许通过，否则会误判成测试代码错误。
    """
    note = str(rework or "")
    # 导入范围策略类失败（test import outside module scope / 依赖应用装配入口）
    # 可能由模块归属/平台策略修正解决，而不需要改写测试本身。范围仍会在生成后
    # 重新校验，不能因为“文件没变”把已经合法的测试反复退回人工。
    if any(marker in note for marker in (
            "test import outside module scope",
            "测试导入了本模块之外的实现文件",
            "依赖了应用装配入口",
            "应用装配入口/静态首页")):
        return False
    return (int(attempt or 1) > 1 and not changed_tests
            and bool(note.strip()))


def _trivial_test_assertion(line):
    text = str(line or "").strip()
    if not text:
        return False
    if re.fullmatch(r"assert\s+(?:True|1|not\s+False)", text):
        return True
    if re.fullmatch(r"assert\s+(?:True|1)\s*(?:==|is)\s*(?:True|1)", text):
        return True
    if re.fullmatch(r"self\.assertTrue\(\s*(?:True|1|not\s+False)\s*\)", text):
        return True
    match = re.fullmatch(r"self\.assertEqual\(\s*([^,]+?)\s*,\s*(.+?)\s*\)", text)
    return bool(match and match.group(1).strip() == match.group(2).strip())


_JS_SYNTAX_LINE_RE = re.compile(r":(\d+)\s*$", re.M)


def _js_syntax_problem(path):
    """用 node --check 校验 JS 测试文件语法；返回原因，空串表示完整可解析。

    RUN-20261213-6BDE：max_tokens=4096 时模型把 tests/*.test.mjs 写到一半就
    返回，node --test 只报 ``SyntaxError: Unexpected end of input``，白白烧掉
    三轮重写后才转人工。这里在落盘后立刻发现截断，让重试带上明确错误原因。
    """
    if not str(path).lower().endswith((".js", ".mjs", ".cjs")):
        return ""
    node = shutil.which("node") or shutil.which("node.exe")
    if not node:
        return ""
    try:
        proc = subprocess.run(
            [node, "--check", path], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode == 0:
        return ""
    err = (proc.stderr or proc.stdout or "").strip()
    match = re.search(r"SyntaxError:\s*(.+)", err)
    detail = (match.group(1).strip() if match
              else (err.splitlines()[0][:160] if err else "语法错误"))
    line_match = _JS_SYNTAX_LINE_RE.search(err)
    where = ("第 %s 行" % line_match.group(1)) if line_match else ""
    if "Unexpected end of input" in detail or "Unterminated" in detail:
        return ("文件被截断（%s%s），不是完整文件；必须一次写完整个文件，"
                "内容超长就拆成多个 tests/*.test.mjs"
                % (where + "，" if where else "", detail))
    return "文件语法错误（%s%s）" % (where + "，" if where else "", detail)


_JS_NAMED_IMPORT_RE = re.compile(
    r"\bimport\s*\{([^}]+)\}\s*from\s*(['\"])([^'\"]+)\2", re.S)
_JS_EXPORT_DECL_RE = re.compile(
    r"\bexport\s+(?:async\s+)?(?:function|class|const|let|var)\s+"
    r"([A-Za-z_$][\w$]*)")


def _js_module_file(root, importer, specifier):
    """Resolve a relative ES-module import inside the test staging workspace."""
    if not str(specifier or "").startswith("."):
        return None
    base = os.path.abspath(os.path.join(root, os.path.dirname(importer), specifier))
    candidates = [base]
    if not os.path.splitext(base)[1]:
        candidates.extend(base + ext for ext in (".js", ".mjs", ".cjs"))
        candidates.extend(os.path.join(base, "index" + ext)
                          for ext in (".js", ".mjs", ".cjs"))
    root_abs = os.path.abspath(root)
    for candidate in candidates:
        try:
            if os.path.commonpath((root_abs, candidate)) != root_abs:
                continue
        except ValueError:
            continue
        if os.path.isfile(candidate):
            return candidate
    return None


def _js_named_exports(source):
    """Return statically declared named ES-module exports from JavaScript."""
    text = str(source or "")
    names = set(_JS_EXPORT_DECL_RE.findall(text))
    for match in re.finditer(r"\bexport\s*\{([^}]+)\}", text, re.S):
        for item in match.group(1).split(","):
            item = item.strip()
            if not item:
                continue
            alias = re.match(
                r"(?:[A-Za-z_$][\w$]*\s+as\s+)?([A-Za-z_$][\w$]*)$", item)
            if alias:
                names.add(alias.group(1))
    return names


def _missing_js_test_exports(root, test_files):
    """Find named imports in generated tests absent from their local modules.

    This is a pre-review contract check only: it does not execute generated code.
    Package imports and unresolved/dynamic imports are intentionally left alone.
    """
    problems = []
    for rel in test_files or []:
        if not re.search(r"\.(?:test|spec)\.(?:js|mjs|cjs)$", str(rel), re.I):
            continue
        test_path, normalized = _relative_file(root, rel)
        test_source = _read_text(test_path)
        for match in _JS_NAMED_IMPORT_RE.finditer(test_source):
            specifier = match.group(3)
            module_path = _js_module_file(root, normalized, specifier)
            if not module_path:
                continue
            exported = _js_named_exports(_read_text(module_path))
            requested = []
            for imported in match.group(1).split(","):
                imported = imported.strip()
                if not imported:
                    continue
                imported = re.sub(r"^type\s+", "", imported)
                name = re.split(r"\s+as\s+", imported, maxsplit=1)[0].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", name) and name not in exported:
                    requested.append(name)
            if requested:
                module_rel = os.path.relpath(module_path, root).replace("\\", "/")
                problems.append(
                    "%s 从 %s 导入了不存在的命名导出：%s" %
                    (normalized, module_rel, "、".join(sorted(set(requested)))))
    return problems


def _has_python_sources(directory):
    """目录里是否还有 Python 源文件（命名空间包的判定依据，含子目录）。"""
    for current, dirs, names in os.walk(directory):
        dirs[:] = [name for name in dirs
                   if not name.startswith(".") and name not in
                   ("__pycache__", "node_modules", ".venv", "site-packages")]
        if any(name.endswith(".py") for name in names):
            return True
    return False


def _python_module_file(root, module):
    """把本地 Python 模块名解析为工作区内的 .py、package/__init__.py 或命名空间包目录。"""
    parts = [part for part in str(module or "").split(".") if part]
    if not parts:
        return None
    base = os.path.abspath(os.path.join(root, *parts))
    candidates = [base + ".py", os.path.join(base, "__init__.py")]
    root_abs = os.path.abspath(root)
    for candidate in candidates:
        try:
            if os.path.commonpath((root_abs, candidate)) != root_abs:
                continue
        except ValueError:
            continue
        if os.path.isfile(candidate):
            return candidate
    # PEP 420 命名空间包：没有 __init__.py 的目录只要仍有 .py 子模块，
    # 运行时 ``import src.api`` 依然成立；静态校验不能把它误判为“不存在”。
    try:
        inside = os.path.commonpath((root_abs, base)) == root_abs
    except ValueError:
        inside = False
    if inside and os.path.isdir(base) and _has_python_sources(base):
        return base
    return None


def _python_assigned_names(target):
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        names = set()
        for item in target.elts:
            names.update(_python_assigned_names(item))
        return names
    return set()


def _python_module_exports(path):
    """静态读取模块顶层可导入名字；解析失败时返回 None 交给真实执行器判断。"""
    if not path or os.path.isdir(path):
        # 命名空间包没有可静态读取的导出表，交给真实执行器判断。
        return None
    try:
        tree = ast.parse(_read_text(path), filename=path)
    except (SyntaxError, OSError):
        return None
    names = set()
    explicit_all = None
    for item in tree.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(item.name)
        elif isinstance(item, ast.Assign):
            assigned = set()
            for target in item.targets:
                assigned.update(_python_assigned_names(target))
            names.update(assigned)
            if "__all__" in assigned:
                try:
                    value = ast.literal_eval(item.value)
                    if isinstance(value, (list, tuple, set)):
                        explicit_all = {str(name) for name in value}
                except (TypeError, ValueError, SyntaxError):
                    pass
        elif isinstance(item, ast.AnnAssign):
            names.update(_python_assigned_names(item.target))
        elif isinstance(item, (ast.Import, ast.ImportFrom)):
            for alias in item.names:
                if alias.name == "*":
                    continue
                names.add(alias.asname or alias.name.split(".")[0])
    # 服务/接口模块常用 try: from .models import X / except ImportError: ... 的
    # 可移植导入写法；这些名字在运行时存在，静态导出表也必须包含，否则写入守卫
    # 会把真实可用符号误判成“臆造”。只展开顶层 try，不把函数内的局部导入
    # 或 TYPE_CHECKING 分支当成模块导出。
    for item in tree.body:
        if not isinstance(item, ast.Try):
            continue
        for sub in ast.walk(item):
            if not isinstance(sub, (ast.Import, ast.ImportFrom)):
                continue
            for alias in sub.names:
                if alias.name == "*":
                    continue
                names.add(alias.asname or alias.name.split(".")[0])
    # `from module import name` 只要求 name 在模块里真实存在；`__all__`
    # 影响的是 `import *`，不能把已经定义的可导入名字误报成“不存在”。
    return (names | explicit_all) if explicit_all is not None else names


def _python_interface_lines(path, limit=24):
    """给编码上下文用的模块公开接口摘要（不执行模块、不加载第三方依赖）。"""
    if not path or os.path.isdir(path):
        return []
    try:
        tree = ast.parse(_read_text(path), filename=path)
    except (SyntaxError, OSError):
        return []
    exports = _python_module_exports(path)
    if exports is None:
        return []
    allowed = set(exports)
    lines = []
    described = set()
    unparse = getattr(ast, "unparse", None)
    for item in tree.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if item.name.startswith("_") or item.name not in allowed:
                continue
            described.add(item.name)
            args = unparse(item.args) if unparse else "..."
            returns = ""
            if item.returns is not None and unparse:
                try:
                    returns = " -> " + unparse(item.returns)
                except Exception:
                    returns = ""
            prefix = "async def " if isinstance(item, ast.AsyncFunctionDef) else "def "
            lines.append("%s%s(%s)%s" % (prefix, item.name, args, returns))
        elif isinstance(item, ast.ClassDef):
            if item.name.startswith("_") or item.name not in allowed:
                continue
            described.add(item.name)
            methods = [child.name for child in item.body
                       if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                       and not child.name.startswith("_")]
            lines.append("class %s%s" % (
                item.name,
                "（方法：" + "、".join(methods[:8]) + "）" if methods else ""))
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
            targets = item.targets if isinstance(item, ast.Assign) else [item.target]
            for target in targets:
                for name in _python_assigned_names(target):
                    if name.startswith("_") or name not in allowed or name in described:
                        continue
                    described.add(name)
                    lines.append("%s = ..." % name)
    extra = sorted(name for name in allowed
                   if not name.startswith("_") and name not in described)
    if extra:
        lines.append("其他导出名：" + "、".join(extra))
    return lines[:limit]


def local_interface_manifest(root, files, max_modules=8, max_symbols=24,
                             include_files=None):
    """列出目标文件从本地其他模块导入的“真实导出接口”。

    只做静态 AST 解析；现有模块存在时，把真实导出名和公开函数/类签名
    提供给编码模型，减少它凭空猜 ``status_code`` / ``to_dict`` 之类名字。
    ``include_files`` 用于补充同一任务的候选本地文件：目标文件还没写出时，
    它的 import 列表是空的，但仍应把同任务已有模块的真实导出交给模型。
    """
    root_abs = os.path.abspath(root)
    modules = []
    seen = set()
    for rel in files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        try:
            importer_path, importer_rel = _relative_file(root_abs, rel)
            tree = ast.parse(_read_text(importer_path), filename=importer_path)
        except (OSError, SyntaxError, ValueError):
            continue

        def add(module, level=0):
            target, resolved = _python_import_target(
                root_abs, importer_path, module, level)
            if not target or not os.path.isfile(target):
                return
            target_rel = os.path.relpath(target, root_abs).replace("\\", "/")
            if (target_rel == importer_rel or target_rel.startswith("tests/")
                    or target_rel in seen):
                return
            seen.add(target_rel)
            modules.append((target_rel, target))

        for item in ast.walk(tree):
            if isinstance(item, ast.Import):
                for alias in item.names:
                    add(alias.name, 0)
            elif isinstance(item, ast.ImportFrom):
                base = item.module or ""
                if base:
                    add(base, item.level)
                for alias in item.names:
                    if alias.name == "*":
                        continue
                    add(base + "." + alias.name if base else alias.name,
                        item.level)
    for rel in include_files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        try:
            target, target_rel = _relative_file(root_abs, rel)
        except ValueError:
            continue
        if (not os.path.isfile(target) or target_rel in seen
                or target_rel.startswith("tests/")):
            continue
        seen.add(target_rel)
        modules.append((target_rel, target))
    if not modules:
        return ""
    lines = []
    for target_rel, target in modules[:max_modules]:
        lines.append("### " + target_rel)
        exports = _python_module_exports(target)
        if exports is None:
            lines.append("导出名：（无法静态读取，必须先用 read_file 核对真实名字）")
            continue
        names = sorted(name for name in exports if not name.startswith("_"))
        lines.append("导出名：" + "、".join(names[:max_symbols])
                     + ("（还有 %d 个）" % (len(names) - max_symbols)
                        if len(names) > max_symbols else ""))
        interface = _python_interface_lines(target, max_symbols)
        if interface:
            lines.extend("- " + line for line in interface)
    if len(modules) > max_modules:
        lines.append("（还有 %d 个被导入的本地模块未列出，请用 read_file 核对）"
                     % (len(modules) - max_modules))
    return "\n".join(lines)


def local_import_name_issues(root, importer_rel, content):
    """检查一段 Python 内容是否从已有本地模块导入了不存在的名字。

    返回 [{'module': ..., 'module_file': ..., 'missing': [...], 'available': [...]}]。
    仅静态检查已存在的本地模块；包/第三方模块交给后续真实 import 检查。
    """
    root_abs = os.path.abspath(root)
    try:
        importer_path, normalized = _relative_file(root_abs, importer_rel)
        tree = ast.parse(str(content or ""), filename=normalized)
    except (OSError, SyntaxError, ValueError):
        return []
    issues = []
    for item in ast.walk(tree):
        if not isinstance(item, ast.ImportFrom):
            continue
        target, resolved = _python_import_target(
            root_abs, importer_path, item.module or "", item.level)
        if not target:
            continue
        if os.path.isdir(target):
            init_file = os.path.join(target, "__init__.py")
            exports = (_python_module_exports(init_file)
                       if os.path.isfile(init_file) else set()) or set()
            missing = []
            for alias in item.names:
                if alias.name == "*" or alias.name in _MODULE_INTRINSIC_ATTRS:
                    continue
                child, _ = _python_import_target(
                    root_abs, importer_path, resolved + "." + alias.name, 0)
                if child:
                    continue
                if alias.name not in exports:
                    missing.append(alias.name)
            module_file = (os.path.relpath(init_file, root_abs).replace("\\", "/")
                           if os.path.isfile(init_file)
                           else os.path.relpath(target, root_abs).replace("\\", "/"))
        else:
            exports = _python_module_exports(target)
            if exports is None:
                continue
            missing = []
            for alias in item.names:
                if (alias.name == "*" or alias.name in exports
                        or alias.name in _MODULE_INTRINSIC_ATTRS):
                    continue
                child, _ = _python_import_target(
                    root_abs, importer_path, resolved + "." + alias.name, 0)
                if child:
                    continue
                missing.append(alias.name)
            module_file = os.path.relpath(target, root_abs).replace("\\", "/")
        if missing:
            public = sorted(name for name in exports if not name.startswith("_"))
            issues.append({
                "module": resolved,
                "module_file": module_file,
                "missing": sorted(set(missing)),
                "available": public or sorted(exports),
            })
    # 动态导入（importlib.import_module("src.api.m2")）同样要落到真实模块；
    # 否则装配层可以绕过静态 import 检查臆造一个不存在的模块，直到运行时才 500。
    for item in ast.walk(tree):
        if not isinstance(item, ast.Call):
            continue
        func = item.func
        dynamic = (
            isinstance(func, ast.Attribute) and func.attr == "import_module"
        ) or (isinstance(func, ast.Name) and func.id == "__import__")
        if not dynamic or not item.args:
            continue
        arg = item.args[0]
        if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
            continue
        module_name = arg.value.strip()
        parts = module_name.split(".")
        if not parts or parts[0] not in {"src", "app", "lib"}:
            continue
        if _python_module_file(root_abs, module_name):
            continue
        issues.append({
            "module": module_name,
            "module_file": "",
            "missing": ["<模块不存在>"],
            "available": [],
            "missing_module": True,
        })
    return issues


def _missing_python_test_imports(root, test_files):
    """在人工放行前拒绝测试臆造本地模块或公开符号。"""
    problems = []
    for rel in test_files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        test_path, normalized = _relative_file(root, rel)
        try:
            tree = ast.parse(_read_text(test_path), filename=normalized)
        except SyntaxError as exc:
            problems.append("%s 存在 Python 语法错误：第 %s 行 %s"
                            % (normalized, exc.lineno or "?", exc.msg))
            continue
        for item in ast.walk(tree):
            if isinstance(item, ast.ImportFrom) and item.level == 0 and item.module:
                # 只核对确实位于工作区的模块；标准库和第三方包交给运行环境处理。
                module_path = _python_module_file(root, item.module)
                local_prefix = item.module.split(".", 1)[0] in {"src", "app", "lib"}
                if not module_path:
                    if local_prefix:
                        problems.append("%s 导入了不存在的本地模块：%s"
                                        % (normalized, item.module))
                    continue
                exports = _python_module_exports(module_path)
                if exports is None:
                    continue
                missing = []
                for alias in item.names:
                    if (alias.name == "*" or alias.name in exports
                            or alias.name in _MODULE_INTRINSIC_ATTRS):
                        continue
                    # ``from package import child`` 也可能是导入真实子模块。
                    if _python_module_file(root, item.module + "." + alias.name):
                        continue
                    missing.append(alias.name)
                if missing:
                    module_rel = os.path.relpath(module_path, root).replace("\\", "/")
                    problems.append(
                        "%s 从 %s 导入了不存在的名字：%s" %
                        (normalized, module_rel, "、".join(sorted(set(missing)))))
            elif isinstance(item, ast.Import):
                for alias in item.names:
                    prefix = alias.name.split(".", 1)[0]
                    if prefix in {"src", "app", "lib"} and not _python_module_file(
                            root, alias.name):
                        problems.append("%s 导入了不存在的本地模块：%s"
                                        % (normalized, alias.name))
    return problems


def _python_import_target(root, importer, module, level=0):
    """Resolve an absolute/relative Python import to a local module or namespace package."""
    root_abs = os.path.abspath(root)
    if level:
        rel = os.path.relpath(importer, root_abs).replace("\\", "/")
        parts = [part for part in rel[:-3].split("/") if part]
        if parts and parts[-1] == "__init__":
            package = parts[:-1]
        else:
            package = parts[:-1]
        # level=1 means the current package; each additional dot ascends once.
        ascend = max(0, int(level) - 1)
        if ascend:
            package = package[:-ascend] if ascend < len(package) else []
        parts = package + [part for part in str(module or "").split(".") if part]
    else:
        parts = [part for part in str(module or "").split(".") if part]
    if not parts or parts[0] not in {"src", "app", "lib"}:
        return None, ""
    name = ".".join(parts)
    path = _python_module_file(root_abs, name)
    if path:
        return path, name
    directory = os.path.abspath(os.path.join(root_abs, *parts))
    try:
        if os.path.commonpath((root_abs, directory)) == root_abs and os.path.isdir(directory):
            return directory, name
    except ValueError:
        pass
    return None, name


def _missing_python_module_attributes(root, importer, tree):
    """Find direct module-qualified calls to local names that the module lacks."""
    aliases = {}
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            for alias in item.names:
                target, resolved = _python_import_target(root, importer, alias.name, 0)
                if not target:
                    continue
                if alias.asname:
                    aliases[alias.asname] = target
                else:
                    first = alias.name.split(".", 1)[0]
                    first_target, _ = _python_import_target(root, importer, first, 0)
                    if first_target:
                        aliases[first] = first_target
        elif isinstance(item, ast.ImportFrom):
            target, resolved = _python_import_target(
                root, importer, item.module or "", item.level)
            if not target:
                continue
            for alias in item.names:
                child, _ = _python_import_target(
                    root, importer, resolved + "." + alias.name, 0)
                if child:
                    aliases[alias.asname or alias.name] = child

    problems = []
    for item in ast.walk(tree):
        if not isinstance(item, ast.Attribute):
            continue
        chain = []
        current = item
        while isinstance(current, ast.Attribute):
            chain.append(current.attr)
            current = current.value
        if not isinstance(current, ast.Name) or current.id not in aliases or not chain:
            continue
        if chain[-1] in _MODULE_INTRINSIC_ATTRS:
            continue
        target = aliases[current.id]
        if os.path.isdir(target):
            module_file = os.path.join(target, "__init__.py")
            if not os.path.isfile(module_file):
                # Namespace packages expose child modules but no package attributes.
                child, _ = _python_import_target(
                    root, importer,
                    _module_name_from_path(root, target) + "." + chain[-1], 0)
                if child:
                    continue
                exports = set()
            else:
                exports = _python_module_exports(module_file) or set()
        else:
            module_file = target
            exports = _python_module_exports(module_file)
        if exports is None or chain[-1] in exports:
            continue
        if os.path.isdir(target):
            module_name = _module_name_from_path(root, target)
        else:
            rel = os.path.relpath(target, root).replace("\\", "/")
            module_name = rel[:-3].replace("/", ".") if rel.endswith(".py") else rel
            if module_name.endswith(".__init__"):
                module_name = module_name[:-9]
        child_name = module_name + "." + chain[-1]
        child, _ = _python_import_target(root, importer, child_name, 0)
        if child:
            continue
        rel = os.path.relpath(importer, root).replace("\\", "/")
        target_rel = os.path.relpath(module_file, root).replace("\\", "/")
        available = sorted(name for name in (exports or set())
                           if isinstance(name, str) and not name.startswith("_"))
        suffix = ("（实际可用的公开入口：%s）" % "、".join(available[:20])
                  if available else "")
        problems.append("%s 访问本地模块 %s 中不存在的名字：%s%s" % (
            rel, target_rel, chain[-1], suffix))
    return sorted(set(problems))


def _module_name_from_path(root, path):
    rel = os.path.relpath(path, root).replace("\\", "/")
    parts = [part for part in rel.split("/") if part]
    if parts and parts[-1] == "__init__.py":
        parts.pop()
    elif parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(parts)


def module_implementation_files(task, tasks=None):
    """返回本任务所属模块（如 M1）声明的实现文件，供测试生成约束 import 范围。"""
    module_id = str((task or {}).get("module_id") or "").strip().lower()
    if not module_id:
        return []
    files = []
    for item in tasks or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("module_id") or "").strip().lower() != module_id:
            continue
        if item.get("kind") not in ("implementation", "api", "data", "contract",
                                    "assembly", "foundation"):
            continue
        for path in item.get("files") or []:
            rel = str(path or "").replace("\\", "/").strip().lstrip("./")
            if not rel or rel.lower().startswith("tests/"):
                continue
            if rel not in files:
                files.append(rel)
    return files


def _embedded_import_candidates(source_text):
    """从字符串里的 python 代码中找 import（如 subprocess 内嵌的 -c 脚本）。"""
    found = []
    if not source_text:
        return found
    for match in re.finditer(
            r"\bfrom\s+(src(?:\.[A-Za-z_]\w*)+)\s+import\s+([^\n;]+)", source_text):
        base = match.group(1)
        for name in match.group(2).split(","):
            alias = re.split(r"\s+as\s+", name.strip())[0].strip()
            if alias and re.match(r"^[A-Za-z_]\w*$", alias):
                found.append(base + "." + alias)
    for match in re.finditer(
            r"\b(?:import|import_module|__import__)\(?\s*[\"']"
            r"(src(?:\.[A-Za-z_]\w*)+)[\"']", source_text):
        found.append(match.group(1))
    return found


def _python_import_candidates(tree, source_text=""):
    candidates = []
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            for alias in item.names:
                candidates.append(str(alias.name or ""))
        elif isinstance(item, ast.ImportFrom):
            base = str(item.module or "")
            if item.level:
                continue
            for alias in item.names:
                name = str(alias.name or "")
                # `from src.m1 import service` 的完整候选是 src.m1.service，
                # 不能把中间包名 src.m1 当成未声明模块一起报错。
                candidates.append(base + ("." + name if base and name else name))
    candidates.extend(_embedded_import_candidates(source_text))
    return [value for value in candidates if value]


_APP_ASSEMBLY_REF_RE = re.compile(
    r"(?:src[./\\]app\b|app[./\\]server\.py\b|app\.server\b|"
    r"app[./\\]__init__\.py\b|static[./\\]index\.html\b|"
    r"from\s+app\s+import\b|\bimport\s+app\b)",
    re.IGNORECASE)


def _declares_app_assembly(module_files):
    """本任务是否本来就拥有应用装配入口/静态首页。"""
    for rel in module_files or []:
        path = str(rel or "").replace("\\", "/").strip().lstrip("./").lower()
        if (path in ("app/__init__.py", "app/server.py", "static/index.html")
                or path.startswith("src/app")):
            return True
    return False


def test_module_scope_problems(root, test_files, module_id, module_files=None):
    """检查测试是否 import 了本模块之外的实现文件。

    预实现冻结测试可以在实现尚不存在时描述本模块声明的文件，但绝不能借用
    其他模块的 API/路由，也不能臆造本模块未声明的 src/mX/app.py 之类入口。
    纯模块测试也不得依赖应用装配入口/静态首页，端到端根页面测试由集成任务覆盖。
    """
    own = str(module_id or "").strip().lower()
    match = re.search(r"m(\d+)", own)
    own_slug = ("m" + match.group(1)) if match else ""
    if not own_slug:
        return []
    allowed = []
    for rel in module_files or []:
        path = str(rel or "").replace("\\", "/").strip().lstrip("./")
        if not path.lower().endswith(".py"):
            continue
        dotted = path[:-3].replace("/", ".")
        if dotted.endswith(".__init__"):
            dotted = dotted[:-9]
        allowed.append(dotted.lower())
    declares_assembly = _declares_app_assembly(module_files)
    # 有 Python 实现的业务模块（如 M2 的 /api/records）需要经应用工厂挂载路由
    # 才能真正测试 HTTP 接口；完全由静态前端文件组成的模块（如 M6 的 JS/CSS）
    # 才禁止依赖应用装配入口/根页面，否则会要求实现节点去改不属于它的应用入口。
    has_python_impl = any(
        str(rel or "").replace("\\", "/").lower().endswith(".py")
        for rel in (module_files or []))
    problems = []
    root_abs = os.path.abspath(root)
    for rel in test_files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        try:
            test_path, normalized = _relative_file(root_abs, rel)
            source_text = _read_text(test_path)
            tree = ast.parse(source_text, filename=normalized)
        except (OSError, SyntaxError, ValueError):
            continue
        for value in _python_import_candidates(tree, source_text):
            low = value.lower()
            found = re.search(r"(?:^|\.)src\.(?:api\.)?(m\d+)(?:\.|$)", low)
            if not found:
                found = re.match(r"^(?:api\.)?(m\d+)(?:\.|$)", low)
            if not found:
                continue
            slug = found.group(1)
            if slug != own_slug:
                problems.append(
                    "%s 导入了其他模块 %s 的实现/API：%s（本任务模块 %s 只能依赖"
                    "本模块声明的实现文件：%s）"
                    % (normalized, slug, value, str(module_id).strip(),
                       "、".join(module_files or []) or "无 Python 实现文件"))
                continue
            if any(low == item or low.startswith(item + ".") or item.startswith(low + ".")
                   for item in allowed):
                continue
            problems.append(
                "%s 导入了本模块未声明的实现文件/模块：%s（本模块实现文件：%s）"
                % (normalized, value, "、".join(module_files or []) or "无"))
        if not declares_assembly and not has_python_impl:
            refs = sorted({m.group(0) for m in _APP_ASSEMBLY_REF_RE.finditer(source_text)})
            if refs:
                problems.append(
                    "%s 是模块 %s 的测试，但依赖了应用装配入口/静态首页（%s）；"
                    "该入口不属于本模块声明的实现文件，端到端根页面/服务入口测试"
                    "应由集成任务覆盖，请改为只验证本模块声明的文件"
                    % (normalized, str(module_id).strip(), "、".join(refs)))
    return sorted(set(problems))


def _missing_python_source_imports(root, test_files):
    """Validate imports in the business modules reached by the generated tests.

    Scoping to the test-import closure avoids reporting unrelated modules that may
    still be generated concurrently, while catching broken transitive imports such
    as ``service.py`` importing a symbol absent from ``models.py``.
    """
    root_abs = os.path.abspath(root)
    problems = {"test": [], "implementation": []}
    queue = []

    def add_imported_module(importer, module, level=0, names=(),
                            bucket="implementation"):
        # 归属只由“谁写的 import”决定：测试文件里写错的 import 一律算测试缺陷，
        # 绝不能因为导入目标是业务模块，就让自愈去改实现。
        target, resolved_name = _python_import_target(
            root_abs, importer, module, level)
        if not resolved_name:
            return
        if target is None:
            problems[bucket].append("%s 导入了不存在的本地模块：%s" % (
                os.path.relpath(importer, root_abs).replace("\\", "/"), resolved_name))
            return
        if os.path.isdir(target):
            init_file = os.path.join(target, "__init__.py")
            if os.path.isfile(init_file):
                queue.append(init_file)
            for name in names:
                child_path, child_name = _python_import_target(
                    root_abs, importer, resolved_name + "." + name, 0)
                if child_path:
                    if os.path.isfile(child_path):
                        queue.append(child_path)
                    elif os.path.isdir(child_path):
                        child_init = os.path.join(child_path, "__init__.py")
                        if os.path.isfile(child_init):
                            queue.append(child_init)
                elif name != "*":
                    package_init = _python_module_file(root_abs, resolved_name)
                    exports = _python_module_exports(package_init) if package_init else set()
                    if name not in exports:
                        problems[bucket].append("%s 从本地包 %s 导入了不存在的模块或名字：%s" % (
                            os.path.relpath(importer, root_abs).replace("\\", "/"),
                            resolved_name, name))
            return
        queue.append(target)
        exports = _python_module_exports(target)
        for name in names:
            if name == "*" or exports is None or name in exports:
                continue
            child_path, _ = _python_import_target(
                root_abs, importer, resolved_name + "." + name, 0)
            if child_path:
                if os.path.isfile(child_path):
                    queue.append(child_path)
                elif os.path.isdir(child_path):
                    child_init = os.path.join(child_path, "__init__.py")
                    if os.path.isfile(child_init):
                        queue.append(child_init)
                continue
            module_rel = os.path.relpath(target, root_abs).replace("\\", "/")
            problems[bucket].append("%s 从 %s 导入了不存在的名字：%s" % (
                os.path.relpath(importer, root_abs).replace("\\", "/"),
                module_rel, name))

    for rel in test_files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        try:
            test_path, normalized = _relative_file(root_abs, rel)
            tree = ast.parse(_read_text(test_path), filename=normalized)
        except (OSError, SyntaxError, ValueError):
            continue
        problems["test"].extend(
            _missing_python_module_attributes(root_abs, test_path, tree))
        for item in ast.walk(tree):
            if isinstance(item, ast.Import):
                for alias in item.names:
                    add_imported_module(test_path, alias.name, bucket="test")
            elif isinstance(item, ast.ImportFrom):
                add_imported_module(
                    test_path, item.module or "", item.level,
                    [alias.name for alias in item.names], bucket="test")

    scanned = set()
    while queue:
        path = os.path.abspath(queue.pop())
        if path in scanned or not os.path.isfile(path):
            continue
        scanned.add(path)
        try:
            tree = ast.parse(_read_text(path), filename=path)
        except (OSError, SyntaxError):
            continue
        problems["implementation"].extend(
            _missing_python_module_attributes(root_abs, path, tree))
        for item in ast.walk(tree):
            if isinstance(item, ast.Import):
                for alias in item.names:
                    if alias.name.split(".", 1)[0] in {"src", "app", "lib"}:
                        add_imported_module(path, alias.name)
            elif isinstance(item, ast.ImportFrom):
                if item.level or (item.module or "").split(".", 1)[0] in {"src", "app", "lib"}:
                    add_imported_module(
                        path, item.module or "", item.level,
                        [alias.name for alias in item.names])
    return {key: sorted(set(value)) for key, value in problems.items()}


def _python_ctor_signatures(root):
    """收集 src/ 下公开类的 __init__ 签名：{类名: [{module, params, varargs}]}。

    只做 AST 静态分析，不 import 业务模块；params 为 [[参数名, 是否必填]]。
    同名类可能出现在多个模块里（如 Item），调用校验时按 import 来源挑选匹配项。
    """
    root_abs = os.path.abspath(root)
    sigs = {}
    src = os.path.join(root_abs, "src")
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root_abs).replace("\\", "/")
            try:
                tree = ast.parse(_read_text(full), filename=rel)
            except (OSError, SyntaxError):
                continue
            for node in tree.body:
                if not isinstance(node, ast.ClassDef) or node.name.startswith("_"):
                    continue
                init = None
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                            item.name == "__init__"):
                        init = item
                        break
                if init is None:
                    continue
                args = init.args
                if args.vararg or args.kwarg:
                    sigs.setdefault(node.name, []).append(
                        {"module": rel, "params": None, "varargs": True})
                    continue
                defaults = ([None] * (len(args.args) - len(args.defaults))
                            + list(args.defaults))
                params = []
                for arg, default in zip(args.args, defaults):
                    if arg.arg in ("self", "cls"):
                        continue
                    params.append([arg.arg, default is None])
                for arg, default in zip(args.kwonlyargs, args.kw_defaults):
                    params.append([arg.arg, default is None])
                if params:
                    sigs.setdefault(node.name, []).append(
                        {"module": rel, "params": params, "varargs": False})
    return sigs


def _python_test_api_problems(root, test_files):
    """校验测试里对业务类的构造调用是否漏传 __init__ 的必填参数。

    测试生成最常见的臆造形态是 ``BorrowService()``：类名和模块都真实存在、
    import 校验能过，但构造器缺 readers/rules/items 会在 pytest 里直接
    TypeError。这里在落盘前用 AST 比对真实签名，提前把这类问题拦下来。
    """
    root_abs = os.path.abspath(root)
    sigs = _python_ctor_signatures(root_abs)
    problems = []
    for rel in test_files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        try:
            test_path, normalized = _relative_file(root_abs, rel)
            tree = ast.parse(_read_text(test_path), filename=normalized)
        except (OSError, SyntaxError, ValueError):
            continue
        aliases = {}
        for item in ast.walk(tree):
            if not isinstance(item, ast.ImportFrom) or item.level:
                continue
            module = str(item.module or "")
            if not re.match(r"^src(?:\.|$)", module):
                continue
            for alias in item.names:
                if alias.name in sigs:
                    aliases[alias.asname or alias.name] = (
                        alias.name, module.replace(".", "/") + ".py")
        if not aliases:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            lookup = aliases.get(node.func.id)
            if not lookup:
                continue
            class_name, module_path = lookup
            candidates = sigs.get(class_name) or []
            # 只认 import 来源模块的类。同名类可能出现在别的模块里
            # （例如 m3 的 Reservation 有显式 __init__，m4 的 Reservation 是
            # dataclass），不能因为找不到 exact module 就退到别的模块的签名，
            # 否则会把合法构造误判成缺少参数。
            sig = next((item for item in candidates
                        if item["module"] == module_path), None)
            if not sig or sig.get("varargs") or not sig.get("params"):
                continue
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                continue
            if any(keyword.arg is None for keyword in node.keywords):
                continue
            params = sig["params"]
            provided = [item[0] for item in params[:len(node.args)]]
            provided.extend(keyword.arg for keyword in node.keywords if keyword.arg)
            missing = [item[0] for item in params
                       if item[1] and item[0] not in provided]
            if missing:
                problems.append(
                    "%s:%d %s() 缺少必需参数：%s（真实签名见 %s）"
                    % (normalized, node.lineno, class_name, "、".join(missing),
                       sig["module"]))
    return sorted(set(problems))


def _python_annotation_name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _python_annotation_name(node.value)
        return (base + "." + node.attr) if base else node.attr
    return ""


def _python_return_tuple_arity(node):
    """从返回注解里读出固定元组长度；Optional/Union 只取唯一元组分支。"""
    if node is None:
        return None
    if isinstance(node, ast.Subscript):
        base = _python_annotation_name(node.value).split(".")[-1]
        slice_node = node.slice
        if hasattr(ast, "Index") and isinstance(slice_node, ast.Index):
            slice_node = slice_node.value
        if base == "Optional":
            return _python_return_tuple_arity(slice_node)
        if base == "Union":
            elems = (slice_node.elts
                     if isinstance(slice_node, ast.Tuple) else [slice_node])
            arities = {_python_return_tuple_arity(item) for item in elems}
            arities.discard(None)
            return arities.pop() if len(arities) == 1 else None
        if base.lower() == "tuple" and isinstance(slice_node, ast.Tuple):
            if any(isinstance(item, ast.Constant) and item.value is Ellipsis
                   for item in slice_node.elts):
                return None
            return len(slice_node.elts)
    return None


def _python_return_kind(node):
    """返回注解的最外层类型名（dict/tuple/str…），用于检查错误解包。"""
    if node is None:
        return ""
    if isinstance(node, ast.Subscript):
        return _python_annotation_name(node.value).split(".")[-1].lower()
    return _python_annotation_name(node).split(".")[-1].lower()


def _python_callable_signature(node):
    args = node.args
    all_pos = list(args.posonlyargs) + list(args.args)
    first_default = len(all_pos) - len(args.defaults)
    pos = []
    for index, arg in enumerate(all_pos):
        pos.append({
            "name": arg.arg,
            "required": index < first_default,
            "positional_only": index < len(args.posonlyargs),
        })
    kwonly = [{"name": arg.arg, "required": default is None}
              for arg, default in zip(args.kwonlyargs, args.kw_defaults)]
    return {
        "pos": pos,
        "kwonly": kwonly,
        "vararg": args.vararg is not None,
        "kwarg": args.kwarg is not None,
        "return_arity": _python_return_tuple_arity(getattr(node, "returns", None)),
        "return_kind": _python_return_kind(getattr(node, "returns", None)),
    }


def _python_module_functions(path, cache):
    key = os.path.abspath(path)
    if key in cache:
        return cache[key]
    result = {}
    try:
        tree = ast.parse(_read_text(key), filename=key)
    except (OSError, SyntaxError):
        cache[key] = result
        return result
    for item in tree.body:
        if (isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not item.name.startswith("_")):
            result[item.name] = _python_callable_signature(item)
    cache[key] = result
    return result


def _python_module_export_names(path, cache):
    key = ("exports", os.path.abspath(path))
    if key in cache:
        return cache[key]
    names = set()
    try:
        tree = ast.parse(_read_text(os.path.abspath(path)), filename=os.path.abspath(path))
    except (OSError, SyntaxError):
        cache[key] = names
        return names
    for item in tree.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not item.name.startswith("_"):
                names.add(item.name)
        elif isinstance(item, (ast.Assign, ast.AnnAssign)):
            targets = item.targets if isinstance(item, ast.Assign) else [item.target]
            for target in targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    names.add(target.id)
                if isinstance(target, (ast.Tuple, ast.List)):
                    for element in target.elts:
                        if (isinstance(element, ast.Name)
                                and not element.id.startswith("_")):
                            names.add(element.id)
        elif isinstance(item, (ast.Import, ast.ImportFrom)):
            for alias in item.names:
                name = alias.asname or str(alias.name or "").split(".", 1)[0]
                if name and not name.startswith("_"):
                    names.add(name)
    cache[key] = names
    return names


def _python_test_import_aliases(root, tree):
    symbol_aliases = {}
    module_aliases = {}
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            for alias in item.names:
                name = str(alias.name or "")
                top = name.split(".", 1)[0]
                if top not in ("src", "app", "lib"):
                    continue
                if alias.asname:
                    module_aliases[alias.asname] = name
                else:
                    module_aliases[top] = top
        elif isinstance(item, ast.ImportFrom) and not item.level:
            module = str(item.module or "")
            if module.split(".", 1)[0] not in ("src", "app", "lib"):
                continue
            for alias in item.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                full = module + "." + alias.name
                if _python_module_file(root, full):
                    module_aliases[local] = full
                else:
                    symbol_aliases[local] = (module, alias.name)
    return symbol_aliases, module_aliases


def _python_call_target(root, func, symbol_aliases, module_aliases):
    if isinstance(func, ast.Name):
        return symbol_aliases.get(func.id)
    if not isinstance(func, ast.Attribute):
        return None
    chain = []
    node = func
    while isinstance(node, ast.Attribute):
        chain.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    chain.append(node.id)
    chain.reverse()
    base_module = module_aliases.get(chain[0])
    attrs = chain[1:]
    if not base_module or not attrs:
        return None
    for split in range(len(attrs) - 1, -1, -1):
        module = (base_module if split == 0 else
                  base_module + "." + ".".join(attrs[:split]))
        if not _python_module_file(root, module):
            continue
        if split != len(attrs) - 1:
            return None
        return module, attrs[-1]
    return None


def _python_inside_exception_guard(call, parents):
    """pytest.raises / unittest.assertRaises 内的调用是在验证异常，不是接口误用。"""
    node = call
    while node in parents:
        node = parents[node]
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                expr = item.context_expr
                if (isinstance(expr, ast.Call)
                        and _python_annotation_name(expr.func).split(".")[-1]
                        in ("raises", "assertRaises", "assertRaisesRegex")):
                    return True
        if isinstance(node, ast.Call):
            if (_python_annotation_name(node.func).split(".")[-1]
                    in ("assertRaises", "assertRaisesRegex")):
                return True
    return False


def _python_call_signature_problem(sig, call):
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        return None
    if any(keyword.arg is None for keyword in call.keywords):
        return None
    pos = sig["pos"]
    kwonly = sig["kwonly"]
    if len(call.args) > len(pos) and not sig["vararg"]:
        return "传入了 %d 个位置参数，但真实签名最多接受 %d 个" % (
            len(call.args), len(pos))
    positional_names = {pos[index]["name"]
                        for index in range(min(len(call.args), len(pos)))}
    keyword_names = {keyword.arg for keyword in call.keywords}
    duplicates = sorted(positional_names & keyword_names)
    if duplicates:
        return "参数被重复赋值：%s" % "、".join(duplicates)
    allowed = {item["name"] for item in pos if not item["positional_only"]}
    allowed.update(item["name"] for item in kwonly)
    if not sig["kwarg"]:
        unknown = sorted(name for name in keyword_names if name not in allowed)
        if unknown:
            return "传入了真实签名没有的关键字参数：%s" % "、".join(unknown)
    provided = positional_names | keyword_names
    missing = [item["name"] for item in pos
               if item["required"] and item["name"] not in provided]
    missing.extend(item["name"] for item in kwonly
                   if item["required"] and item["name"] not in provided)
    if missing:
        return "缺少必需参数：%s" % "、".join(missing)
    return None


def python_internal_call_problems(path, content):
    """检查同一 Python 模块内顶层 helper 调用与定义参数是否一致。

    生成代码经常在同一个实现文件里新增/修改 helper 后漏改调用点；这种错误
    语法检查看不出来，只会在运行测试时以 TypeError 反复回退。这里在写入前
    用 AST 做同模块调用签名校验，并尊重参数/局部变量的同名遮蔽。
    """
    try:
        tree = ast.parse(str(content or ""), filename=str(path or "<string>"))
    except (SyntaxError, ValueError):
        return []
    defs = {}
    for item in tree.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defs[item.name] = _python_callable_signature(item)
    if not defs:
        return []
    problems = []

    def local_names(node):
        names = set()
        for arg in (list(node.args.posonlyargs) + list(node.args.args)
                    + list(node.args.kwonlyargs)):
            names.add(arg.arg)
        if node.args.vararg:
            names.add(node.args.vararg.arg)
        if node.args.kwarg:
            names.add(node.args.kwarg.arg)
        for child in ast.walk(node):
            if child is not node and isinstance(
                    child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names.add(child.name)
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Param)):
                names.add(child.id)
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for alias in child.names:
                    names.add(alias.asname or str(alias.name or "").split(".", 1)[0])
        return names

    def scan_expr(node, shadowed):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            name = node.func.id
            if name in defs and name not in shadowed:
                problem = _python_call_signature_problem(defs[name], node)
                if problem:
                    problems.append(
                        "%s:%d 调用本模块函数 %s() 参数不匹配：%s"
                        % (path, node.lineno, name, problem))
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef,
                                  ast.Lambda, ast.ClassDef)):
                continue
            scan_expr(child, shadowed)

    def scan_body(body, shadowed):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local = set(shadowed) | local_names(node)
                scan_body(node.body, local)
            elif isinstance(node, ast.ClassDef):
                scan_body(node.body, shadowed)
            else:
                scan_expr(node, shadowed)

    scan_body(tree.body, set())
    return problems


def _python_unpack_problem(sig, call, parents):
    arity = sig.get("return_arity")
    parent = parents.get(call)
    targets = []
    if isinstance(parent, ast.Assign) and parent.value is call:
        targets = parent.targets
    elif isinstance(parent, ast.AnnAssign) and parent.value is call:
        targets = [parent.target]
    for target in targets:
        if not isinstance(target, (ast.Tuple, ast.List)):
            continue
        if any(isinstance(item, ast.Starred) for item in target.elts):
            continue
        if sig.get("return_kind") in ("dict", "mapping", "mappingproxy"):
            return ("返回值是 %s，却被解包为 %d 个值（对 dict 解包会拿到键，"
                    "不是状态码/响应体；应读取固定键，如 resp['http_status']"
                    " 或按设计/契约声明的返回结构取值）"
                    % (sig.get("return_kind"), len(target.elts)))
        if arity is not None and len(target.elts) != arity:
            return "返回值被解包为 %d 个值，但真实返回 %d 元组" % (
                len(target.elts), arity)
    return None


def _python_test_fixture_isolation_problems(root_abs, tree, symbol_aliases, module_aliases, test_rel):
    """测试用 tmp_path/data_dir 造隔离数据，却调用不接收数据目录的 API handler。"""
    parents = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def enclosing_function(node):
        node = parents.get(node)
        while node is not None and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node = parents.get(node)
        return node

    problems = []
    isolated_kw = {"data_dir", "root", "db_path", "workspace", "root_dir"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _python_call_target(root_abs, node.func, symbol_aliases, module_aliases)
        if not target:
            continue
        module_name, symbol = target
        if not str(module_name).startswith(("src.api.", "app.api.")):
            continue
        if any(kw.arg in isolated_kw for kw in node.keywords):
            continue
        func = enclosing_function(node)
        if func is None:
            continue
        args = {a.arg for a in func.args.args + func.args.kwonlyargs}
        uses_tmp = bool(args & {"tmp_path", "tmpdir", "data_dir"}) or any(
            isinstance(sub, ast.Name) and sub.id in ("tmp_path", "tmpdir", "data_dir")
            for sub in ast.walk(func))
        uses_data_kw = any(
            isinstance(sub, ast.Call) and any(kw.arg in isolated_kw for kw in sub.keywords)
            for sub in ast.walk(func))
        if not (uses_tmp or uses_data_kw):
            continue
        line = getattr(node, "lineno", 0)
        problems.append(
            "%s:%d %s() 用 tmp_path/data_dir 造了隔离数据，但调用时未传 data_dir/root 等数据目录参数；"
            "仅 monkeypatch.chdir 不能隔离按 __file__ 定位数据的 handler。"
            "应改用带 data_dir 的 service 入口，或让 handler 声明并传入数据目录参数"
            % (test_rel, line, symbol))
    return problems


def _python_test_fixture_self_reference_problems(tree, test_rel):
    """Fixture/测试函数在函数体内把自己的函数名当成路径或文件对象使用。"""
    problems = []
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        params = {
            arg.arg for arg in
            list(func.args.posonlyargs) + list(func.args.args)
            + list(func.args.kwonlyargs)
        }
        if func.name in params:
            continue
        for call in ast.walk(func):
            if not isinstance(call, ast.Call):
                continue
            callee = ast.unparse(call.func).replace(" ", "")
            if callee.split(".")[-1] not in ("Path", "PurePath", "open", "fspath"):
                continue
            values = list(call.args) + [kw.value for kw in call.keywords]
            if not any(isinstance(value, ast.Name) and value.id == func.name
                       for value in values):
                continue
            problems.append(
                "%s:%d 函数 %s 在自身函数体内把函数名当成路径/文件对象使用"
                "（%s，实际拿到的是函数对象，应使用它的参数，如 tmp_path）"
                % (test_rel, call.lineno, func.name, ast.unparse(call)))
            break
    return problems


_SHARED_TEST_STATE_NAME = re.compile(
    r"(?i)(?:^|_)(?:create|cancel|checkin|check_in|check_out|release|reserve|"
    r"booking|book|submit|confirm|restart|expire|end_to_end|main_flow)(?:_|$)")


def _python_test_mutating_function(node):
    """测试函数是否包含会改变数据的操作（预约/取消/签到/删除/端到端流程）。"""
    name = str(getattr(node, "name", "") or "")
    if _SHARED_TEST_STATE_NAME.search(name):
        return True
    for item in ast.walk(node):
        if not isinstance(item, ast.Call):
            continue
        func = item.func
        attr = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else "")
        if attr in ("post", "put", "patch", "delete"):
            return True
        if attr == "request":
            for arg in list(item.args[:2]) + [kw.value for kw in item.keywords]:
                if isinstance(arg, ast.Constant) and str(arg.value).upper() in (
                        "POST", "PUT", "PATCH", "DELETE"):
                    return True
    return False


def _python_test_shared_service_problems(tree, test_rel):
    """禁止集成/回归测试在 module/session 级共享可写服务或数据库。

    module-scoped Service/服务器 fixture 会让一个用例写入的预约、签到和
    classroom 数据泄漏到后续用例；单独运行时通过、整套运行时失败，看起来
    像“随机抽奖”。只要文件里存在写操作用例，就要求每个用例使用 function
    scope 的独立服务/临时工作区，或自行隔离数据。
    """
    mutating = [node.name for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and str(node.name).startswith("test_")
                and _python_test_mutating_function(node)]
    if not mutating:
        return []
    shared = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                scope = ""
                for kw in dec.keywords:
                    if kw.arg == "scope" and isinstance(kw.value, ast.Constant):
                        scope = str(kw.value.value or "")
                if scope not in ("class", "module", "session", "package"):
                    continue
                try:
                    body = ast.unparse(node)
                except Exception:
                    body = ""
                if any(token in body for token in (
                        "Service(", "Server(", "Popen(", "subprocess",
                        "start.sh", "HTTPServer", "build_server(",
                        "uvicorn", "gunicorn")):
                    shared.append("%s (scope=%s)" % (node.name, scope))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            try:
                body = ast.unparse(node)
            except Exception:
                body = ""
            if any(token in body for token in (
                    "Service(", "Server(", "Popen(", "HTTPServer",
                    "build_server(")):
                target = ""
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                try:
                    target = ast.unparse(targets[0])
                except Exception:
                    target = "service"
                shared.append(target + " (module-level)")
    if not shared:
        return []
    return ["%s 使用共享服务/存储（%s），但存在会写数据的测试（%s）；"
            "每个写用例必须使用 function scope 的独立临时工作区和独立服务进程，"
            "禁止跨测试共享可写状态"
            % (test_rel, "、".join(shared[:3]), "、".join(mutating[:4]))]


def _python_integration_isolation_problems(tree, path):
    """集成测试工作区必须包含源码，不能只复制 data 却从原项目导入源码。"""
    normalized = str(path or "").replace("\\", "/")
    if not normalized.startswith("tests/"):
        return []
    source = ast.unparse(tree)
    if not any(key in source for key in
               ("subprocess.Popen", "subprocess.run", "Popen(", "os.spawn")):
        return []
    pythonpath_root = False
    data_copy = False
    source_copy = False
    for node in ast.walk(tree):
        targets = []
        value = None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        for target in targets:
            if (isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == "PYTHONPATH"):
                text = ast.unparse(value)
                if any(mark in text for mark in (
                        "REPO_ROOT", "PROJECT_ROOT", "__file__",
                        "parents[", "parent.parent")):
                    pythonpath_root = True
        if not isinstance(node, ast.Call):
            continue
        func_name = ast.unparse(node.func).split(".")[-1]
        if func_name == "update" and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Dict):
                for key, val in zip(arg.keys, arg.values):
                    if (isinstance(key, ast.Constant)
                            and key.value == "PYTHONPATH"):
                        text = ast.unparse(val)
                        if any(mark in text for mark in (
                                "REPO_ROOT", "PROJECT_ROOT", "__file__",
                                "parents[", "parent.parent")):
                            pythonpath_root = True
        if func_name in ("copytree", "copy") and node.args:
            first = ast.unparse(node.args[0])
            if re.search(r"['\"]data['\"]\s*$", first):
                data_copy = True
            elif (any(mark in first for mark in (
                    "REPO_ROOT", "PROJECT_ROOT", "__file__", "parent.parent"))
                  or re.search(r"['\"](src|app)['\"]\s*$", first)):
                source_copy = True
    if pythonpath_root and data_copy and not source_copy:
        return ["集成测试把原项目根目录写入服务的 PYTHONPATH，但临时工作区只复制了 "
                "data/；服务仍从原项目导入源码，相对数据路径会读写原项目 data，"
                "多个用例互相污染。应复制完整项目（src/app + data + 启动脚本）到"
                "临时目录再启动，或使用实现支持的数据目录参数，不要把原项目根目录"
                "加入 PYTHONPATH。"]
    return []


_PYTEST_PUBLIC_ATTRS = {
    "fixture", "mark", "raises", "approx", "param", "skip", "skipif", "xfail",
    "fail", "exit", "main", "importorskip", "warns", "deprecated_call",
    "register_assert_rewrite", "hookimpl", "hookspec", "version_tuple",
    "__version__", "config", "Config", "PytestPluginManager", "PytestWarning",
    "PytestUnknownMarkWarning", "UsageError", "ExitCode", "TempPathFactory",
    "MonkeyPatch", "CaptureFixture", "TestReport", "Session", "Function",
    "Class", "Module", "Package", "Item", "Collector", "File", "Directory",
    "Exception", "Parser", "call", "console_main", "freeze_includes",
}


def _pytest_module_attribute_problems(tree, path):
    """pytest 不是 pathlib：拦截 pytest.Path 等不存在的 pytest 属性。"""
    aliases = set()
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            for alias in item.names:
                if alias.name == "pytest":
                    aliases.add(alias.asname or "pytest")
    if not aliases:
        return []
    problems = []
    for item in ast.walk(tree):
        if (isinstance(item, ast.Attribute)
                and isinstance(item.value, ast.Name)
                and item.value.id in aliases
                and item.attr not in _PYTEST_PUBLIC_ATTRS):
            problems.append(
                "%s:%d pytest 不支持属性 pytest.%s（pytest 不是 pathlib；"
                "写文件请用 pathlib.Path 或 pytest 提供的 tmp_path）"
                % (path, item.lineno, item.attr))
    return sorted(set(problems))


def python_test_file_structure_problems(content, path="tests/test_x.py"):
    """供 ToolAgent 写入前调用：只做 AST 结构检查，返回隔离问题。"""
    try:
        tree = ast.parse(str(content or ""), filename=str(path or "tests/test_x.py"))
    except (SyntaxError, ValueError):
        return []
    normalized = str(path or "tests/test_x.py").replace("\\", "/")
    return (_python_integration_isolation_problems(tree, normalized)
            + _python_test_shared_service_problems(tree, normalized)
            + _python_test_infrastructure_problems(tree, normalized)
            + _pytest_module_attribute_problems(tree, normalized))


def _python_test_infrastructure_by_function(tree, path):
    """集成测试里会污染固定端口/在 Windows 直接调 bash 的基础设施错误。"""
    normalized = str(path or "tests/test_integration.py").replace("\\", "/")
    result = {}
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
            continue
        reasons = []
        arg_names = [a.arg for a in (
            list(node.args.posonlyargs) + list(node.args.args)
            + list(node.args.kwonlyargs))]
        if "service" in arg_names:
            for sub in ast.walk(node):
                if not isinstance(sub, ast.Call):
                    continue
                target = ast.unparse(sub.func)
                if any(token in target for token in (
                        "_start_service", "start_service",
                        "_start_server", "start_server")):
                    reasons.append(
                        "同时声明 service fixture 并在函数内调用 %s 启动新服务；"
                        "fixture 占用固定端口，请求会命中旧服务（时间/状态断言会误判）。"
                        "请移除 service 参数，由本用例自行启动/停止服务，或不要重复启动。"
                        % target)
                    break
        if os.name == "nt":
            source = ast.unparse(node)
            if "AUTFLOW_POSIX_BASH" not in source:
                for sub in ast.walk(node):
                    if not isinstance(sub, ast.Call) or not sub.args:
                        continue
                    target = ast.unparse(sub.func)
                    if not target.endswith(("Popen", "run", "check_call", "check_output")):
                        continue
                    first = sub.args[0]
                    if not isinstance(first, (ast.List, ast.Tuple)):
                        continue
                    texts = [e.value for e in first.elts
                             if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                    if texts and texts[0] in ("bash", "sh"):
                        reasons.append(
                            "在 Windows 上直接调用 %s([%r, ...]) 启动 start.sh；"
                            "请使用环境变量 AUTFLOW_POSIX_BASH 指定的 Git Bash 可执行文件。"
                            % (target.split(".")[-1], texts[0]))
                        break
        if reasons:
            result[node.name] = reasons
    return result


def _python_test_infrastructure_problems(tree, path):
    normalized = str(path or "tests/test_integration.py").replace("\\", "/")
    problems = []
    for name, reasons in _python_test_infrastructure_by_function(
            tree, normalized).items():
        for reason in reasons:
            problems.append("%s: %s %s" % (normalized, name, reason))
    return problems


def integration_test_infrastructure_problems(workspace, failed_names):
    """只返回本轮失败用例里已知属于测试基础设施/夹具问题的条目。"""
    path = os.path.join(str(workspace or ""), "tests", "test_integration.py")
    if not os.path.isfile(path):
        return []
    try:
        tree = ast.parse(_read_text(path), filename="tests/test_integration.py")
    except (OSError, SyntaxError, ValueError):
        return []
    names = set()
    for item in failed_names or []:
        text = str(item or "")
        if "::" in text:
            names.add(text.rsplit("::", 1)[-1].split("[", 1)[0])
    problems = []
    for name, reasons in _python_test_infrastructure_by_function(
            tree, "tests/test_integration.py").items():
        if name in names:
            for reason in reasons:
                problems.append("%s：%s" % (name, reason))
    return problems


def _python_test_call_problems(root, test_files):
    """检查测试直接调用公开 Python 函数时的参数名/数量及返回值解包形状。"""
    root_abs = os.path.abspath(root)
    cache = {}
    problems = []
    for rel in test_files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        try:
            test_path, normalized = _relative_file(root_abs, rel)
            tree = ast.parse(_read_text(test_path), filename=normalized)
        except (OSError, SyntaxError, ValueError):
            continue
        problems.extend(_python_test_fixture_self_reference_problems(
            tree, normalized))
        problems.extend(_python_test_shared_service_problems(tree, normalized))
        problems.extend(_pytest_module_attribute_problems(tree, normalized))
        symbol_aliases, module_aliases = _python_test_import_aliases(root_abs, tree)
        if not symbol_aliases and not module_aliases:
            continue
        problems.extend(_python_test_fixture_isolation_problems(
            root_abs, tree, symbol_aliases, module_aliases, normalized))
        parents = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[child] = parent
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _python_inside_exception_guard(node, parents):
                continue
            if (isinstance(node.func, ast.Name) and node.func.id == "getattr"
                    and len(node.args) >= 2
                    and isinstance(node.args[0], ast.Name)
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)):
                module_name = module_aliases.get(node.args[0].id)
                module_path = _python_module_file(root_abs, module_name or "")
                if module_path and os.path.isfile(module_path):
                    attr_name = node.args[1].value
                    exports = _python_module_export_names(module_path, cache)
                    exports.update(_python_module_functions(module_path, cache))
                    if attr_name not in exports:
                        module_rel = os.path.relpath(
                            module_path, root_abs).replace("\\", "/")
                        problems.append(
                            "%s:%d getattr(%s, %r) 探测了模块中不存在的入口（真实公开定义见 %s）"
                            % (normalized, node.lineno, node.args[0].id,
                               attr_name, module_rel))
                continue
            target = _python_call_target(
                root_abs, node.func, symbol_aliases, module_aliases)
            if not target:
                continue
            module_name, symbol = target
            module_path = _python_module_file(root_abs, module_name)
            if not module_path or not os.path.isfile(module_path):
                continue
            sig = _python_module_functions(module_path, cache).get(symbol)
            if not sig:
                continue
            module_rel = os.path.relpath(module_path, root_abs).replace("\\", "/")
            problem = _python_call_signature_problem(sig, node)
            if problem:
                problems.append(
                    "%s:%d %s() %s（真实签名见 %s）"
                    % (normalized, node.lineno, symbol, problem, module_rel))
                continue
            problem = _python_unpack_problem(sig, node, parents)
            if problem:
                problems.append(
                    "%s:%d %s() %s（真实返回值见 %s）"
                    % (normalized, node.lineno, symbol, problem, module_rel))
    return sorted(set(problems))


def implementation_public_api_call_problems(workspace, task):
    """检查 API 适配层是否调用了设计 public_api 未声明的模块入口。

    设计只声明 ``handle_request``/服务函数时，生成器仍可能自造
    ``handle_classrooms_request`` 之类的内部入口；返回值形状不同时，测试会
    看到 ``[None, None]`` 之类的结果却把失败归因给测试。接口层只允许调用
    文档/契约明确登记的服务入口。
    """
    root = os.path.abspath(workspace)
    task = task or {}
    files = []
    for key in ("allowed_write", "files"):
        for rel in task.get(key) or []:
            text = str(rel or "").replace("\\", "/").strip()
            if text and text not in files:
                files.append(text)
    api_files = [rel for rel in files
                 if rel.endswith(".py")
                 and ("/api/" in "/" + rel
                      or rel.startswith(("src/api/", "app/api/")))]
    if not api_files:
        return []
    declared = set(declared_public_api_entries(
        root, {"module_id": "", "public_api": task.get("public_api") or []}))
    problems = []
    for rel in api_files:
        path = os.path.join(root, *rel.split("/"))
        if not os.path.isfile(path):
            continue
        try:
            tree = ast.parse(_read_text(path), filename=rel)
        except (OSError, SyntaxError, ValueError):
            continue
        symbol_aliases, module_aliases = _python_test_import_aliases(root, tree)
        defined_names = set()
        for item in ast.walk(tree):
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined_names.add(item.name)
            elif isinstance(item, ast.Import):
                for alias in item.names:
                    defined_names.add(alias.asname or alias.name.split(".", 1)[0])
            elif isinstance(item, ast.ImportFrom):
                for alias in item.names:
                    defined_names.add(alias.asname or alias.name)
            elif isinstance(item, ast.Assign):
                for target in item.targets:
                    if isinstance(target, ast.Name):
                        defined_names.add(target.id)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name):
                called = node.func.id
                if (("handle" in called.lower() or "request" in called.lower())
                        and called not in defined_names):
                    problems.append(
                        "%s:%d 调用了未定义函数 %s()（接口层只能调用本文件定义/导入"
                        "或设计已登记的入口，避免运行时 NameError）"
                        % (rel, node.lineno, called))
                    continue
            target = _python_call_target(
                root, node.func, symbol_aliases, module_aliases)
            if not target:
                continue
            module, symbol = target
            if symbol.startswith("_") or not module.startswith(("src.", "app.")):
                continue
            if ".models" in module:
                continue
            if "handle" not in symbol.lower() and "request" not in symbol.lower():
                continue
            if module + "." + symbol in declared:
                continue
            problems.append(
                "%s:%d %s() 不是设计 public_api 声明的入口（接口层只能调用"
                "文档/契约明确登记的公开函数；禁止自造 handler/request 入口）"
                % (rel, node.lineno, symbol))
    return sorted(set(problems))


def _unsafe_python_patterns(root, files):
    """Find code-generation patterns that mutate exception inheritance at runtime."""
    findings = []
    for rel in files or []:
        if not str(rel).lower().endswith(".py"):
            continue
        try:
            path, normalized = _relative_file(root, rel)
            tree = ast.parse(_read_text(path), filename=normalized)
        except (OSError, SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if (isinstance(target, ast.Attribute)
                        and target.attr == "__bases__"):
                    findings.append(
                        "%s:%d 运行时改写 __bases__，可能破坏异常类型与捕获行为"
                        % (normalized, node.lineno))
    return sorted(set(findings))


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


def _stage_test_files(stage):
    """列出 staging 里全部合法测试文件（相对路径，按稳定顺序）。"""
    found = []
    if not stage or not os.path.isdir(stage):
        return found
    for base, _dirs, names in os.walk(stage):
        for name in sorted(names):
            rel = os.path.relpath(os.path.join(base, name), stage).replace("\\", "/")
            if "/__pycache__/" in "/" + rel:
                continue
            if not _allowed_test_rel(rel):
                continue
            if rel not in found:
                found.append(rel)
    return sorted(found)


def assemble_stage(workspace, stage, task, node, criteria=None, all_tasks=None):
    """把逐子步骤写好的 staging 测试文件汇总成一次 TestGenAgent 输出。

    与 generate() 的成功/失败输出同形，供 server 在全部用例子步骤完成后调用。
    """
    specs = criteria if criteria is not None else acceptance_spec(task or node)
    all_files = _stage_test_files(stage)
    # staging 由工作区复制而来，可能混有其它模块的测试文件；
    # 汇总时只取属于本任务声明测试文件的那一批，没有匹配再回退全量。
    scoped_files = [rel for rel in all_files
                    if _file_matches_task_files(rel, task)]
    files = []
    rejected = []
    for rel in (scoped_files or all_files):
        try:
            full, normalized = _relative_file(stage, rel)
        except ValueError:
            continue
        text = _read_text(full)
        problem = _test_file_problem(text) or _js_syntax_problem(full)
        if not problem and "\ufffd" in text:
            problem = "文件含乱码替换字符"
        if problem:
            rejected.append("%s（%s）" % (normalized, problem))
            continue
        if normalized not in files:
            files.append(normalized)
    if not files:
        return {
            "ok": False,
            "output": {"artifact": "test-v1", "passed": 0, "total": 0,
                       "files": [], "test_files": [], "test_stage": stage,
                       "uncovered_acceptance": [],
                       "summary": "staging 里没有合格的测试文件"},
            "error": {"code": "FAILED_TEST",
                      "reason": "没有生成合格的测试文件" + (
                          "（%s）" % "；".join(rejected[:6]) if rejected else ""),
                      "retryable": True},
        }
    manifest = _write_manifest(stage, files, task, node)
    sources = {}
    for rel in files:
        full, normalized = _relative_file(stage, rel)
        sources[normalized] = _read_text(full)
    mapping = scan_acceptance_map(sources, specs)
    cases = []
    for rel, entries in mapping.items():
        for entry in entries:
            for acceptance_id in entry["acceptance_ids"]:
                cases.append({"acceptance_id": acceptance_id,
                              "case_id": entry["case_id"], "file": rel})
    staged_code = [{"path": rel, "code": sources[rel][:120000]}
                   for rel in files[:12]]
    base_output = {
        "artifact": "test-v1", "passed": 0, "total": len(cases),
        "files": [], "test_files": files, "test_stage": stage,
        "staged_code": staged_code, "acceptance_map": mapping,
        "acceptance": manifest.get("acceptance") or [],
    }
    module_id = str((task or {}).get("module_id") or "").strip()
    module_files = module_implementation_files(task, all_tasks)
    declared_problems = declared_interface_problems(
        workspace, stage, files, task or {}, module_files,
        require_actual=bool((task or node or {}).get("post_impl_refresh")
                            or not (task or node or {}).get("testgen_only")))
    if declared_problems:
        failure = (
            "ImportError: 测试引用了设计/契约未声明的本地入口。只能调用设计 "
            "public_api 或当前实现真实导出的函数/类；请按清单重写测试。\n"
            + "\n".join(declared_problems))
        report = build_report(
            task or node, [], collect_errors=1, error_code="FAILED_TEST",
            extra={"failure_owner": "test",
                   "failure_signature": "undeclared test interface",
                   "output_tail": failure, "test_repairable": True})
        report_path = write_report(workspace, report, stage, node)
        output = dict(base_output)
        output.update({"summary": "测试引用了未声明的公开入口，已退回重写",
                       "files": [], "test_report": report,
                       "test_report_path": report_path, "output_tail": failure,
                       "error_code": "FAILED_TEST", "uncovered_acceptance": []})
        return {"ok": False, "output": output,
                "error": {"code": "FAILED_TEST", "reason": failure,
                          "retryable": True}}
    scope_problems = test_module_scope_problems(stage, files, module_id, module_files)
    if scope_problems:
        failure = ("ImportError: 测试导入了本模块之外的实现文件。"
                   "只能依赖本模块声明的实现文件，不能借用其他模块的 API/路由。\n"
                   + "\n".join(scope_problems))
        report = build_report(
            task or node, [], collect_errors=1, error_code="FAILED_TEST",
            extra={"failure_owner": "test",
                   "failure_signature": "test import outside module scope",
                   "output_tail": failure, "test_repairable": True})
        report_path = write_report(workspace, report, stage, node)
        output = dict(base_output)
        output.update({"summary": "测试导入了本模块之外的实现文件，已退回重写",
                       "test_report": report, "test_report_path": report_path,
                       "output_tail": failure, "error_code": "FAILED_TEST",
                       "uncovered_acceptance": []})
        return {"ok": False, "output": output,
                "error": {"code": "FAILED_TEST", "reason": failure,
                          "retryable": False}}
    _refresh = bool((task or node or {}).get("post_impl_refresh"))
    pre_impl = bool((task or node or {}).get("testgen_only")) and not _refresh
    import_scan = ({"implementation": [], "test": []} if pre_impl
                   else _missing_python_source_imports(stage, files))
    missing_test_imports = ([] if pre_impl else (
        _missing_js_test_exports(stage, files)
        + _missing_python_test_imports(stage, files)
        + import_scan["test"]))
    missing_source_imports = [] if pre_impl else import_scan["implementation"]
    if missing_test_imports or missing_source_imports:
        implementation_error = bool(missing_source_imports)
        problems = missing_test_imports + missing_source_imports
        reason = "\n".join(problems)
        failure = (
            ("ImportError: 业务模块之间存在不存在的本地模块/符号导入，"
             "应回退修复实现而不是重写测试。\n" if implementation_error else
             "ImportError: 测试导入了业务模块没有公开的模块、函数、类或常量。"
             "请依据源码真实公开接口重写测试。\n") + reason)
        error_code = "FAILED_IMPORT" if implementation_error else "FAILED_TEST"
        report = build_report(
            task or node, [], collect_errors=1, error_code=error_code,
            extra={"failure_owner": "implementation" if implementation_error else "test",
                   "failure_signature": ("implementation import mismatch"
                                         if implementation_error else "missing local import"),
                   "output_tail": failure})
        report_path = write_report(workspace, report, stage, node)
        output = dict(base_output)
        output.update({"summary": ("业务模块导入不一致，已退回实现修复" if implementation_error
                                   else "测试引用了源码不存在的导出，已退回重写"),
                       "test_report": report, "test_report_path": report_path,
                       "output_tail": failure, "error_code": error_code,
                       "uncovered_acceptance": []})
        return {"ok": False, "output": output,
                "error": {"code": error_code, "reason": failure, "retryable": False}}
    api_problems = [] if pre_impl else (
        _python_test_api_problems(stage, files)
        + _python_test_call_problems(stage, files))
    if api_problems:
        reason = ("ParamError: 测试调用真实业务接口时，参数或返回值形状与实现不一致。"
                  "请按真实函数签名和返回结构重写测试。\n")
        reason += "\n".join(api_problems[:30])
        if len(api_problems) > 30:
            reason += "\n另有 %d 项接口不一致，请整体按真实接口重写。" % (
                len(api_problems) - 30)
        report = build_report(
            task or node, [], collect_errors=1, error_code="FAILED_TEST",
            extra={"failure_owner": "test",
                   "failure_signature": "constructor argument mismatch",
                   "output_tail": reason})
        report_path = write_report(workspace, report, stage, node)
        output = dict(base_output)
        output.update({"summary": "测试调用真实接口的参数或返回值不一致，已退回重写",
                       "test_report": report, "test_report_path": report_path,
                       "output_tail": reason, "error_code": "FAILED_TEST",
                       "uncovered_acceptance": []})
        return {"ok": False, "output": output,
                "error": {"code": "FAILED_TEST", "reason": reason, "retryable": False}}
    missing = uncovered_acceptance(task or node, cases, criteria=specs)
    if missing and not coverage_within_tolerance(task or node, missing, total=len(specs)):
        missing_ids = [item["id"] for item in missing]
        output = dict(base_output)
        output.update({"summary": "测试代码缺少验收映射",
                       "uncovered_acceptance": missing_ids})
        return {"ok": False, "output": output,
                "error": {"code": "FAILED_COVERAGE",
                          "reason": "有未验证的验收条款：%s。测试函数名必须包含 test_acN_，"
                                    "或在函数上方写 # acceptance: AC-N" % "、".join(missing_ids),
                          "retryable": False}}
    output = dict(base_output)
    output.update({"summary": "已生成 %d 个测试文件，等待人工审查" % len(files),
                   "uncovered_acceptance": [item["id"] for item in missing]})
    return {"ok": True, "output": output, "error": None}


class TestGenAgent:
    """只生成测试到 staging，不跑 pytest、不改业务代码。"""

    name = "test-gen"

    def __init__(self, client, settings, workspace, log=None, ai_id=None):
        self.client = client
        self.settings = dict(settings or {})
        self.workspace = os.path.abspath(workspace)
        self.log = log or (lambda *_: None)
        self.ai_id = ai_id or None

    def _prompt(self, node, task, rework="", previous="",
                criteria=None, step_note="", step_mode=False, module_files=None,
                contract_text=""):
        criteria = (criteria if criteria is not None
                    else acceptance_spec(task or node))
        # 子步骤模式只给精简上下文：当前模块代码 + 接口 + 当前步骤自己的旧文件，
        # 其余按需用 read_file 按行读取，避免整份业务代码/全部既有测试把上下文撑爆。
        code_limit = 8000 if step_mode else None
        api_limit = 3000 if step_mode else 5000
        previous = previous[-(6000 if step_mode else 12000):]
        module_id = str(task.get("module_id") or "").strip().lower()
        priority_files = []
        if module_id:
            priority_files.extend([
                "src/modules/%s.js" % module_id,
                "src/modules/%s.mjs" % module_id,
                "src/styles/%s.css" % module_id,
            ])
        # 测试任务的真实业务代码在 task.files 指向的模块目录里；把它排在 20k 预算最前面，
        # 否则 src/api/* 等无关文件会把被测 service.py 挤出上下文，模型只能臆造接口。
        for path in (task.get("files") or []):
            rel = str(path or "").replace("\\", "/")
            if not rel.lower().endswith(".py") or rel.startswith("tests/"):
                continue
            if rel not in priority_files:
                priority_files.append(rel)
            parent = os.path.dirname(rel)
            try:
                siblings = sorted(name for name in os.listdir(
                    os.path.join(self.workspace, parent)) if name.endswith(".py"))
            except OSError:
                siblings = []
            for name in siblings:
                sibling = (parent + "/" + name) if parent else name
                if sibling not in priority_files:
                    priority_files.append(sibling)
        # 验证任务的 task.files 往往只列 tests/test_*.py，不含业务实现文件；
        # 这时按 module_id / 验收出处（如 SP51/M3/acceptance/1）反推实现模块，
        # 保证“被测代码全文 + 真实公开接口”一定来自真实源码，而不是让模型臆造。
        has_impl = any(
            str(rel).endswith(".py") and not str(rel).startswith("tests/")
            for rel in priority_files)
        if not has_impl:
            hints = [module_id] + [str(x) for x in
                                   (task.get("acceptance_sources") or [])]
            match = re.search(r"(?:^|/)m(\d+)(?:/|$)", " ".join(hints).lower())
            base_dir = "src/m%s" % match.group(1) if match else "src"
            walked = []
            for directory, _dirs, names in os.walk(
                    os.path.join(self.workspace, base_dir)):
                for name in sorted(names):
                    if not name.endswith(".py"):
                        continue
                    rel = os.path.relpath(
                        os.path.join(directory, name), self.workspace
                    ).replace("\\", "/")
                    if rel.startswith("tests/") or "__pycache__" in rel:
                        continue
                    walked.append(rel)
            for rel in walked[:12]:
                if rel not in priority_files:
                    priority_files.append(rel)
            try:
                siblings = sorted(name for name in os.listdir(
                    os.path.join(self.workspace, base_dir)) if name.endswith(".py"))
            except OSError:
                siblings = []
            for name in siblings:
                rel = (base_dir + "/" + name).replace("//", "/")
                if rel not in priority_files:
                    priority_files.append(rel)
        code = _business_context(
            self.workspace, limit=code_limit, priority_files=priority_files)
        design_docs = _design_docs_context(
            self.workspace, task, limit=4500 if step_mode else 7000)
        interface_manifest = _design_interface_manifest(
            self.workspace, task, limit=2600 if step_mode else 3600,
            actual_only=bool(task.get("post_impl_refresh")))
        node_test = (str(task.get("test_runner") or "").lower() == "node"
                     or any(str(path).lower().endswith((".test.js", ".test.mjs",
                                                       ".spec.js", ".spec.mjs"))
                            for path in (task.get("files") or [])))
        if node_test:
            target_files = [
                str(path).replace("\\", "/")
                for path in (task.get("files") or [])
                if _allowed_test_rel(path)
            ]
            lines = [
                "你是 TestGenAgent，要为下面真实的纯前端 JavaScript 代码编写 Node 内置测试。",
                "使用 node:test 和 node:assert/strict；不得使用 Jest、Vitest、jsdom 或任何新依赖。",
                "只写任务指定的 tests/*.test.mjs 文件，不修改 src/、HTML、CSS 或 package.json。",
                "每一条验收（清单里的每一条，包括最后一条 AC-4 之类的条目）都必须至少一个"
                " test('AC-N 说明', ...)；标题必须包含对应 AC-N；漏掉任何一条都会被判"
                "“验收未覆盖”。",
                "写文件必须一次写完：write_file 的 content 不允许在半截停止（被截断的文件"
                "会被直接拒绝并重试）；单个测试文件建议不超过 180 行，内容超长就拆成多个"
                " tests/*.test.mjs，每个文件覆盖一部分 AC，不得因为篇幅省略用例。",
                "写完后自查：文件最后一行必须是完整语法，不能以未闭合的表达式、函数或字符串"
                "结尾；发现不完整必须重写整个文件。",
                "只能 import 下面真实存在且确实导出的 ES module 函数；不得臆造模块、函数或后端 API。",
                "测试输入必须遵循业务代码实现的合法状态转换，不能跳过前置状态直接调用后续状态；"
                "若验收描述没有给出字段/数值，必须从真实代码推导，不得猜字段名或硬编码臆测值。",
                "每条 AC 先写最少的直接验证用例；不得把未写入 AC/设计契约的边界值、错误码、"
                "具体文案或状态转换当成验收要求，也不要给探索性用例强行贴 AC-N。",
                "浏览器 DOM 行为应通过可导出的纯函数/数据转换验证；Node 没有 document、window、FileReader，"
                "不要假装存在完整浏览器环境。无法自动验证的浏览器人工条款使用 test.skip('AC-N ...', ...)。",
                "不得调用 run_command；写完测试文件后调用 finish，files 列出真实写入文件。",
                "调用 write_file 时 path 必须精确填写：%s。"
                % ("、".join(target_files) or "任务声明的 tests/*.test.mjs"),
                "下方业务代码已把当前模块排在最前；测试必须按真实导出编写。"
                "如果只有 DOM 初始化函数而没有可测试纯函数，对应浏览器行为使用 test.skip，"
                "不得猜测不存在的导出函数。",
                "",
                "【被测业务代码全文】",
                code or "（工作区没有可读的 JavaScript 业务代码，不要臆造接口）",
                "",
            ]
            if design_docs:
                lines.extend([
                    "【设计文档契约（枚举值/错误码/字段名/状态转换以此为准；与验收条款具体值冲突时以验收条款为准）】",
                    design_docs,
                    "",
                ])
            if interface_manifest:
                lines.extend([interface_manifest, ""])
            if contract_text:
                lines.extend([contract_text, ""])
            lines.append("【验收条件】")
            lines.extend("- %s：%s（出处：%s）" %
                         (item["id"], item["text"], item["source"])
                         for item in criteria)
            if step_note:
                lines.extend([
                    "", "【当前子步骤（只做这一步）】", step_note,
                    "只新增或修改当前子步骤对应的用例；已有的其它用例必须保留，"
                    "写文件时把整个测试文件写完整，最后调用 finish 并列出写入的测试文件。",
                ])
            if previous:
                lines.extend(["", "【已有的测试代码（保留其它用例，只改当前子步骤用例）】",
                              previous[:12000]])
            if rework:
                lines.extend(["", "【上一轮真实失败现场】", rework])
            lines.append("任务类型：verification；节点：%s" %
                         (node.get("name") or node.get("id")))
            return "\n".join(lines)
        api_surface = _python_api_surface(self.workspace, priority_files,
                                          limit=api_limit)
        declared_public_api = [str(item) for item in (task.get("public_api") or [])]
        has_register_routes = (
            "register_routes" in (api_surface or "")
            or any("register_routes" in item for item in declared_public_api)
        )
        post_impl_refresh = bool(task.get("post_impl_refresh"))
        lines = [
            "你是 TestGenAgent，任务是为下面这段真实业务代码编写可执行的 pytest 单元测试。",
            "",
            "【被测业务代码全文】",
            code or "（工作区没有可读的业务代码；只能测标准库逻辑，不要臆造模块）",
            "",
            "【真实公开接口（AST 提取，仅供核对签名；未在设计/契约 public_api 声明的入口不能作为测试调用入口）】",
            api_surface or "（未提取到公开接口；只能调用业务代码里看得见的名字）",
            "",
        ]
        if design_docs:
            lines.extend([
                "【设计文档契约（枚举值/错误码/字段名/状态转换以此为准；与验收条款具体值冲突时以验收条款为准）】",
                design_docs,
                "",
            ])
        if interface_manifest:
            lines.extend([interface_manifest, ""])
        if contract_text:
            lines.extend([contract_text, ""])
        lines.append("【验收条件（AC）全文】")
        lines.extend("- %s：%s（出处：%s）" % (item["id"], item["text"], item["source"])
                     for item in criteria)
        module_id_text = str(task.get("module_id") or "").strip()
        if module_id_text:
            allowed_text = "、".join(module_files or []) or "（无 Python 实现文件）"
            lines.extend([
                "",
                "【模块边界（强制，优先于其它风格要求）】",
                "当前任务模块：%s；本模块任务声明的实现文件：%s。" % (
                    module_id_text, allowed_text),
                "1. 测试只能 import 本模块声明的实现文件；不能 import 或调用其他模块的"
                "实现/API（例如 M1 测试不得 import src.m2.*、src.api.m2 等），即使其它"
                "模块的文件已经存在于工作区。跨模块联调由集成任务负责。",
                "2. 不得假设本模块实现文件清单或设计文档没有声明的模块/文件存在，"
                "例如不得臆造 src/m6/app.py、src/m1/app.py 之类入口。",
                "3. 本模块没有 Python 实现文件时，不要 import src.mX.* 或 src.api.mX.*；"
                "按设计文档验证本模块真实交付的文件（例如 JS/CSS 源码或契约声明的入口）。",
                ("4. 不得在测试文件里自建路由、处理逻辑或存储来冒充产品入口"
                 "（与第 25 条一致）；但用 `Flask(__name__)` 建空应用并调用本模块"
                 "契约公开的 `register_routes(app, db_path=None)`，再用 test_client 请求"
                 "设计文档声明的路由，是允许的模块级黑盒调用方式。"
                 if has_register_routes else
                 "4. 不得在测试文件里自建路由、处理逻辑或存储来冒充产品入口"
                 "（与第 25 条一致）。本模块没有 register_routes 公开入口：不得假设"
                 " Flask/register_routes/test_client 存在，必须按【真实公开接口】中"
                 "实际列出的函数、类或 handler 直接调用并验证返回值；清单里没有的"
                 " dispatch/handle_request 等入口名不得猜测。"),
            ])
        test_scope = task.get("test_scope") or {}
        if isinstance(test_scope, dict) and test_scope:
            scope_lines = [
                "",
                "【测试范围（平台契约，强制）】",
                "测试级别：%s；may_import_app=%s；may_start_server=%s。" % (
                    test_scope.get("level") or "unknown",
                    bool(test_scope.get("may_import_app")),
                    bool(test_scope.get("may_start_server"))),
            ]
            if not test_scope.get("may_import_app"):
                scope_lines.append(
                    "禁止 import src.app、app 或任何应用装配入口；不得用完整应用对象/client "
                    "替代本模块公开接口验证。若本模块公开 register_routes，可按下面第 4 条"
                    "用 Flask(__name__) 建立只注册本模块路由的本地测试客户端。")
            if not test_scope.get("may_start_server"):
                scope_lines.append(
                    "禁止在测试中启动 HTTP 服务器或子进程服务（如 python -m src.app、"
                    "flask run、uvicorn、subprocess.Popen/run）；直接调用本模块公开函数、"
                    "类或 handler。若确实需要启动完整应用，说明该用例属于集成/端到端任务，"
                    "当前模块级测试必须按模块公开入口重写。")
            lines.extend(scope_lines)
        lines.extend([
            "",
            "【公开接口清单与调用方式（强制）】",
            "上面的“契约公开入口”“设计公开接口清单”是唯一允许的测试调用面；"
            "“真实公开接口（AST 提取）”只用于核对函数签名和参数，不得把其中未在"
            "设计/契约 public_api 声明的内部导出当成测试入口。清单里没有的函数名、"
            "handler 名、模块路径一律不得猜测或引用。",
            "1. may_start_server=true 时：优先用规格/契约给出的启动命令启动真实产品服务，"
            "用随机端口发真实 HTTP 请求验证，不得用 test_client 或假服务替代。",
            ("2. 模块级测试（may_start_server=false）且设计清单里有 HTTP 路由时："
             "必须只 import 本模块实现文件，调用契约公开入口 "
             "`register_routes(app, db_path=None)` 把真实路由注册到 `Flask(__name__)` 上，"
             "再用 app.test_client() 请求设计文档声明的路由；不得写 @app.route、"
             "do_GET/do_POST、路由分发或任何业务逻辑。这是模块级黑盒验证，不是伪造产品。"
             if has_register_routes else
             "2. 本模块没有 register_routes 公开入口：不得假设 Flask、Flask(__name__)、"
             "test_client 或 register_routes 存在；模块级测试必须调用【真实公开接口】中"
             "实际列出的公开函数/类或 handler，直接验证返回值或可观察行为，且不得"
             "在测试里自己补路由/存储/业务逻辑；清单里没有的 dispatch/handle_request"
             "等入口名不得猜测。"),
            "2b. 模块级测试不得为了构造登录态/会话而 import 其他模块的实现文件"
            "（例如测试 M6 时不得 import src.m2.service）；只能导入本模块实现文件，"
            "并通过 monkeypatch 本模块已导入的鉴权函数或公开入口接受的参数准备前置条件，"
            "不得直接读写共享数据库。",
            "3. 没有 register_routes 时：只能调用上面明确列出的公开函数/类签名；"
            "例如前端函数必须按清单里的确切函数名和参数调用。",
            "4. 禁止尝试 patch_todo/update_todo/update_todo_status 这类未在清单出现的名字，"
            "也不能用 getattr 扫描模块猜可调用对象；导入/调用不存在的公开入口应让测试"
            "按真实 ImportError/AttributeError 失败，而不是改成内部实现或跳过。",
            "4b. 不得用 inspect.signature 按参数个数猜测入口并写所谓的兼容包装器，"
            "也不得把 payload 当作 handle_request 的第一个参数；必须按【真实公开接口】"
            "里实际声明的参数名和顺序显式传参（例如 method、path、body、headers "
            "分别传入，不能用一个 _call_handle_request(payload, headers) 包装器改变语义）。",
            "4c. 固定数据中的编号/集合必须逐项核对：例如教室 A-101..A-110 共 10 间，"
            "不能写成 f\"A-10{i}\" for i in range(1, 11)（会得到 A-101..A-109、A-1010，"
            "漏掉 A-110）；必须用完整字面量或正确的区间端点，并与种子数据/验收清单逐项比对。",
            ("5. 本任务是在实现完成后重新生成验收测试：旧测试已经作废，必须按"
             "【真实公开接口】和当前工作区实际代码重新写，不得沿用旧的 Flask/"
             "register_routes 假设，也不得少写验收用例。"
             if post_impl_refresh else
             "5. 实现前冻结测试必须按本清单写接口调用，不能等实现出现后再改接口假设。"),
        ])
        if post_impl_refresh:
            lines.extend([
                "",
                "【实现后重新生成验收测试（本轮特殊规则）】",
                "1. 当前工作区已经有真实实现；测试的公开入口、函数签名、返回字段和错误语义"
                "必须以【真实公开接口】与实际源码为准。",
                "2. 旧的冻结测试已经删除/作废，不能复用它猜测的 Flask、register_routes、"
                "test_client 或不存在的模块名。",
                "3. 仍必须覆盖全部验收条件；不能因为重新生成而删减 AC 或用例。",
                "4. 如果实现与设计文档路径/字段不一致，以实际实现为准，但要在测试中保留"
                "验收语义；若实现看起来确实缺少验收要求，写出能暴露问题的真实失败测试，"
                "而不是在测试里补业务逻辑。",
            ])
        pre_impl = bool(task.get("testgen_only")) and not post_impl_refresh
        if pre_impl:
            lines.extend([
                "",
                "【实现前冻结测试（本任务的核心约束）】",
                "本任务的测试会在业务实现之前生成并冻结，之后业务实现必须通过这些测试。",
                "1. 测试的预期只能来自上面的规格、验收条件和设计文档契约，不能以当前工作区"
                "尚未出现实现为由降低要求、改成占位、skip 或只测试已有骨架。",
                "2. 允许 import/调用规格或设计文档明确要求、且属于本模块实现文件清单的"
                "模块、公开函数、类、HTTP 路由、CLI 命令，即使当前工作区里还没有这些"
                "实现；这是正常的，测试应在实现完成后真实执行。不得引用其他模块的实现。"
                "3. 禁止发明规格/设计文档没有声明的名字和行为。名称不确定时，优先走规格"
                "明确要求的公开入口（例如 HTTP 路由、脚本入口、CLI），不要猜测内部函数名。",
                "4. 禁止在测试文件里补写业务逻辑、FakeHandler、模拟路由/存储，也禁止读取或"
                "写入业务共享数据库文件；需要启动服务时使用临时目录和临时数据库（若规格"
                "允许配置），或使用规格约定的临时工作目录，避免污染真实数据。",
                "5. 不要运行测试或根据当前实现改写预期；测试生成后即冻结。",
            ])
        lines.extend([
            "",
            "【强制要求】",
            "1. 必须生成完整、可执行的 pytest 代码；禁止输出 placeholder、TODO、"
            "空文件或只有 docstring 的文件。",
            "2. 每条验收至少一个测试函数：函数名写成 test_ac1_xxx，"
            "或在上方单独一行写 # acceptance: AC-1。",
            "2a. 业务代码出现 ImportError/SyntaxError 时，直接让测试按真实报错失败，"
            "禁止用 exec、module.__dict__、sys.modules 改写或绕过业务代码导入；"
            "也不要用 __wrapped__/__dict__ 探测路由函数属性。",
            (("3. 本任务处于实现前冻结阶段：只能依据规格、验收条件和设计文档契约编写测试；"
              "允许引用契约明确要求的模块、公开函数、类、路由和 CLI，即使当前工作区"
              "尚未出现。禁止臆造契约没有声明的名字；构造对象必须遵守契约里的签名。")
             if pre_impl else
             ("3. 只能 import 且只能调用上面业务代码/接口清单里真实出现的模块、类名、函数名、"
              "方法名；严禁 import 未出现的 src.services.* 之类模块，"
              "严禁调用清单里没有的 add_book/add_reader/get_request 之类方法。"
              "构造对象必须按接口清单里的 __init__ 签名传参（如缺 readers/rules/items 会直接报错）。")),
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
            "要测响应就走公开入口。项目的技术形态以规格和任务为准：只有规格明确要求 "
            "Flask 时才使用 app.test_request_context()/app.app_context()；"
            "若规格要求单文件标准库脚本（例如 python notes.py 启动 HTTP 服务），"
            "测试应通过 subprocess 启动该入口并走真实 HTTP，或直接 import 根目录脚本的公开函数，"
            "不得假设 src/ 包、Flask 或 create_app() 存在。",
            "12. 需要 pytest.raises 校验的构造/调用必须写在 with 块内部，"
            "不能先构造对象再断言——实现可能在构造时就抛异常，"
            "写在外面会让测试报错而不是断言。",
            "13. 验收条款是图片/占位、没有可执行语义时（含 ![..](..)、"
            "page-..-image、只有图注或“满足某职责”的句子），"
            "不得自行发明字段名或校验规则；该用例写成 "
            "@pytest.mark.skip(reason=\"AC 待明确\") 并原样保留该 AC 的标题。",
            "14. Pydantic BaseModel / dataclass 等请求对象可能在构造阶段先校验。"
            "测试无效输入时，先对照真实字段约束：预期构造失败就必须放进 "
            "pytest.raises；要测试公开入口返回的错误结构，就使用能通过构造器、"
            "但会被入口业务校验拒绝的输入，禁止让构造异常冒充入口返回值。",
            "15. 禁止为同一个输入写互相矛盾的预期。例如前一个用例断言空字符串"
            "构造会抛异常，后一个用例就不能再用同样的空字符串构造对象并期待字典返回。",
            "16. 收到真实失败现场后，必须定位并改写或删除产生该错误签名的全部语句；"
            "如果 traceback 只落在 tests/test_*.py，优先修正测试调用方式，不得要求业务实现"
            "迁就无法构造的参数。",
            "17. 返工轮次必须保留上一轮已经能通过（不报错）的测试：只新增缺失的 AC "
            "用例、修正失败用例，禁止把整份测试删掉重写成只覆盖部分 AC 的版本；"
            "验收覆盖只增不减。",
            "18. 测试文件必须完整、语法正确：write_file 的 content 不允许写到一半；"
            "单文件超过约 300 行就拆成多个 tests/test_*.py；清单里的每一条 AC 都必须"
            "有用例（函数名含 test_acN_ 或注释 # acceptance: AC-N），漏一条即验收未覆盖。",
            "19. Windows 下子进程 stdout 的换行是 \\r\\n：比较命令行输出前必须归一化"
            "（out.splitlines()[0] 或 out.strip()），禁止拿原始输出与含 \\n 的字符串直接全等，"
            "否则会出现 'Hello, 张三!\\r\\n' != 'Hello, 张三!\\n' 的假失败。",
            "20. 子进程/集成验收不得因为“交付物不在预期路径”而 pytest.skip：先在工程根目录"
            "及上级目录里定位交付物（或用 sys.executable 所在工程根推导），确实找不到时用"
            "断言失败并打印实际路径——被 skip 掉的用例会判成验收覆盖不足，等于整份测试无效。",
            "21. 测试断言的错误码、reason 字符串、状态枚举值和响应字段名必须逐字来自验收条款、"
            "【设计文档契约】或【被测业务代码】，不得臆造（例如把 END_BEFORE_START 写成 END_NOT_AFTER_START、"
            "把 released 写成 releasedCount）。设计文档/实现里没有的具体常量，不要断言具体值，"
            "只断言 HTTP 状态码、异常类型或语义。",
            "22. 验收条款与设计文档的字段名、状态枚举、错误码或状态码冲突时，一律按验收条款断言"
            "（例如 classroomId 优先于 id、canceled 优先于 cancelled、400 对 409 按验收条款），"
            "并在测试注释写出冲突；不得因设计文档用了别名就照抄，也不得自行发明第三种值。",
            "23. 响应/返回值里的时间字段可能是 ISO 字符串，禁止直接相减或比较大小；"
            "先用 datetime.fromisoformat() 解析，或在被测代码里找时间比较函数。",
            "24. 构造被校验的模型/对象前，先读它的校验函数（validate_* / __post_init__）和状态约束，"
            "传入状态一致性要求的全部字段（如 CANCELLED 必须带 cancelled_at/cancelled_by、"
            "NO_SHOW_RELEASED 必须带 released_at）；不要绕过校验去构造非法状态。",
            "25. 测试只能调用产品真实入口（HTTP 请求、公开函数/类或真实命令行）；"
            "禁止在测试文件里实现路由分发、字段校验、CRUD、存储更新等业务逻辑，"
            "禁止定义 _apply_put/_handle_post/_route_* 之类 helper 来伪造请求-响应，"
            "再断言自己造出来的状态码和响应体；这类测试即使全绿也不证明产品行为。"
            "如果产品没有实现该入口，应让测试真实调用并失败，而不是在测试里补实现。"
            + ("模块级测试允许 Flask(__name__) + 契约公开的 register_routes + test_client，"
               "但不得自己写 @app.route 或业务逻辑。"
               if has_register_routes else
               "本模块没有 register_routes 入口：禁止假设 Flask/Flask(__name__)/"
               "test_client/register_routes 存在，只能调用真实公开入口。"),
            "26. 不得假设被测模块暴露 app/client/create_app/TestClient；只有【真实公开接口】"
            "、【契约公开入口】、【设计公开接口清单】或设计文档明确列出这些名字时才可使用。"
            + ("模块级 HTTP 测试按上一条用 Flask(__name__) 挂载 register_routes 后的 test_client；"
               if has_register_routes else
               "本模块没有 register_routes：按真实公开函数、dispatch/handle_request 或 handler 调用；")
            + "否则按真实公开函数、类或契约 handler 调用，并用返回值验证验收语义。",
            "27. 如果任务实现文件清单不包含 start.sh、app 入口或可运行服务脚本，测试不得要求"
            "这些不存在的一键启动入口；应先按模块真实公开入口验证。系统启动/页面级联调由"
            "集成验收任务覆盖。",
            "28. 测试必须自包含且可重复：登录、白名单、会话、数据库等业务状态必须在 fixture 里"
            "用临时目录/临时数据库准备并显式传给被测入口，不能假设工作区里已经有 "
            "data/db.json、默认账号或预置会话。需要登录态时先调用正式登录入口创建"
            "真实会话，禁止手写 session-xxx 之类的假令牌。被测入口没有 data_dir 参数且需要读写"
            "业务数据时，必须改用同模块声明了 data_dir/root 的公开 service 入口，并把 data_dir "
            "传给临时目录；不要用 monkeypatch.chdir 猜数据目录（实现常按 __file__ 定位 data/），"
            "也不能调用这种 handler 做需要隔离数据的断言。禁止直接读写或污染工作区的 data/*.json，"
            "禁止依赖上次运行遗留的预约/教室记录。调用签到、取消、查询前，必须先把该用例需要的"
            "预约记录（状态、预约码、时间窗）完整写入隔离数据目录，不得依赖实现自动合成。",
            "29. 传给公开入口的参数必须符合实现/规格的真实类型与语义：若节次、编号等"
            "按整数解析，就传数字（如 slot=1），不要把界面展示标签（如 '1-2'）当参数；"
            "涉及签到/取消等时间敏感行为时，测试数据必须使用相对当前时间计算的未来日期"
            "（如 date.today() + timedelta(days=5)）。设计文档里给出的示例日期"
            "（如 2025-05-12）可能已经过期，绝不能照抄；先核对实现中的解析/校验函数，"
            "再决定传入值与预期数量。",
            "30. 只能调用设计 public_api / 契约公开入口中明确列出的公开函数/类/常量；"
            "【真实公开接口】仅用于核对签名，即使某个函数/类在实现里被导出，"
            "只要未在设计 public_api 或契约中声明，也不能作为测试调用入口。"
            "严禁用 getattr(module, '猜出来的入口名', None) 探测不存在的函数，也不要虚构 "
            "cancel_reservation / list_my_reservations 之类的接口名。若设计只声明了 "
            "handle_request，测试必须通过 handle_request 发起请求并断言状态码与响应体，"
            "不得擅自假设其它函数、类或构造器存在。",
            "31. 只允许写入本任务明确给出的目标测试文件（例如 tests/test_m6_ac1.py）；"
            "禁止额外创建/保留 tests/test_m6.py 之类的备份或临时测试文件，"
            "否则它们会被一起收集并触发模块范围/导入校验失败。",
            "32. 断言公开函数返回的模型对象时优先直接读属性（obj.field）；"
            "如果要先转成映射再断言，通用 helper 必须同时兼容普通 dict、带 to_dict() "
            "的普通类、Pydantic 的 model_dump()/dict() 和 dataclass"
            "（dataclasses.is_dataclass/asdict），不能只判断其中一两种后直接抛错；"
            "否则设计未限定模型实现方式时，普通类或 dataclass 模型会被误判。",
            "33. 测试数据准备只能通过契约公开 API/公开函数/公开模型，或按契约格式写"
            "临时数据文件（停止服务时）；禁止实例化或调用实现内部的 Repository、"
            "Database、Storage 类及其 save/save_all/add 等未在 public_api 声明的入口，"
            "也不要用 getattr 探测这些内部方法。",
            "34. 不得依赖契约/设计未声明的框架或路由注册表内部属性（如 app.url_map、"
            "app.ROUTES、app.routes、app.router.routes）来枚举或校验路由集合；"
            "除非契约/设计明确声明了该框架及其属性，否则集成验收必须通过契约入口发"
            "真实 HTTP 请求、逐个验证契约路由及状态码，不得因为枚举不到内部路由表而"
            "失败或跳过用例。",
            "35. 验证带惰性释放的签到/取消等操作前，先确认同一个用例里是否还有待释放的过期记录；"
            "如果被测入口会在操作前自动释放过期记录，后面的 release_expired() 计数就必须按实际"
            "剩余记录断言（通常为 0），或者把释放验证拆到独立用例/独立临时数据目录，"
            "不能先调用 check_in() 再断言仍能释放同一批记录。"
            "尤其注意：预置的已超时旧记录如果已在签到/取消入口被惰性释放，"
            "不得再断言它仍为 reserved，也不得把“稍后 release_expired 会释放它”当成预期；"
            "要么在断言前重新构造待释放记录，要么把该记录放进独立用例。",
            "36. 时间窗边界按契约/规格的半开区间解释：区间 [start, end) 不包含 end；"
            "签到宽限期 [start, start+宽限) 到达上界时记录已过期并会被惰性释放，"
            "不要把“恰好在 start+宽限”断言为仍可签到；需要测试边界时应使用明确的"
            "区间内时间和区间外时间，并先核对契约约束和实现中的比较运算符。",
            "37. pytest fixture 函数在函数体内只能通过自己的参数（如 tmp_path、"
            "data_dir）获取路径/数据目录，绝不能把 fixture 函数名本身当作 "
            "Path()/open() 的参数（例如 def data_dir(tmp_path): ... 内写 "
            "Path(data_dir) 拿到的是函数对象）。测试注入 now/固定 T 时，"
            "预约日期与操作时间必须对应同一业务日（例如 T=2030-05-20 "
            "09:50 时不要把 2030-05-21 的签到窗口当作当前窗口）；"
            "设计给出固定 T/D 时整套用例统一遵循，不要混用相对日期。",
            "38. 集成测试启动服务时禁止把 stdout/stderr 接到无人读取的 PIPE（会阻塞子进程）。"
            "fixture 的 start/stop 必须在 finally 中结束整个进程树；Windows 上通过 bash/sh "
            "启动的原生 python 子进程不能只 terminate bash，必须使用 taskkill /F /T 或等价方式"
            "结束子进程，并等待端口释放；启动服务前若端口被占用，先查明并清理残留进程，"
            "否则后续 restart/端口用例会假失败。",
            "39. 调用模块的公开 API handler（如 handle_request）前，先读设计/契约里"
            "明确写出的返回约定。若声明返回 dict（例如 {'http_status': int, 'body': dict}），"
            "只能用 resp['http_status']、resp['body'] 读取，禁止写成 status, body = handle_request(...)："
            "对 dict 做元组解包得到的是键名字符串，不是状态码与响应体。若实现返回的键名与设计/契约"
            "不一致，测试按设计/契约断言以暴露真实缺陷，或由实现方修实现，不得在测试里自造兼容包装器。",
        ])
        if step_note:
            lines.extend([
                "",
                "## 当前子步骤（只做这一步）",
                step_note,
                "只新增或修改当前子步骤对应的测试用例；同一个测试文件里已有的其它用例"
                "必须原样保留，不得删除或改写它们。用 write_file 写回时内容是完整文件。",
            ])
        if previous:
            lines.extend([
                "",
                "## 已有的测试代码（保留其它用例，只改当前子步骤对应的用例）",
                "```python",
                previous[:12000],
                "```",
            ])
        if rework:
            lines.extend([
                "",
                "## 上一轮真实失败现场（只含失败段，必须针对性修正）",
                rework,
                "",
                "重写验收：新测试不得再次产生上面的错误签名；逐行检查 traceback 中的 "
                "tests/test_*.py 调用，确保构造器约束、函数签名和预期结果与业务代码一致。",
            ])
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
                if (os.path.isfile(full)
                        and (name.startswith("test_") and name.endswith(".py")
                             or re.search(r"\.(?:test|spec)\.(?:js|mjs|cjs)$", name, re.I))):
                    text = _read_text(full)
                    if len(text) > len(best):
                        best = text
        return best

    def _stage_test_code(self, stage, limit=12000):
        """读取 staging 里已有的测试代码，作为逐子步骤写入时“保留其它用例”的上下文。"""
        parts = []
        for rel in _stage_test_files(stage):
            try:
                full, _ = _relative_file(stage, rel)
            except ValueError:
                continue
            text = _read_text(full)
            if text.strip():
                parts.append("# ===== %s =====\n%s" % (rel, text))
        return "\n\n".join(parts)[-limit:]

    def _stage_file_code(self, stage, rel, limit=6000):
        """只读取当前子步骤目标测试文件的旧内容（重试时用于修改自己这份）。"""
        rel = str(rel or "").replace("\\", "/").strip()
        if not rel:
            return ""
        try:
            full, _normalized = _relative_file(stage, rel)
        except ValueError:
            return ""
        if not os.path.isfile(full):
            return ""
        return _read_text(full)[-limit:]

    def generate(self, node, ctx):
        attempt = int(ctx.get("attempt") or 1)
        task = dict(ctx.get("task") or {})
        self.log("测试生成任务标记：testgen_only=%s post_impl_refresh=%s task_id=%s files=%s"
                 % (task.get("testgen_only"), task.get("post_impl_refresh"),
                    task.get("id"), task.get("files")))
        if ctx.get("test_scope") and not task.get("test_scope"):
            task["test_scope"] = ctx.get("test_scope")
        module_files = module_implementation_files(task, (ctx or {}).get("tasks"))
        step_mode = bool(ctx.get("step_mode"))
        step_note = str(ctx.get("step_note") or "")
        criteria = ctx.get("criteria_override") or acceptance_spec(task or node)
        stage = str(ctx.get("stage_override") or "") or stage_dir(
            self.workspace, node.get("id"), attempt)
        if step_mode:
            # 逐子步骤写用例：staging 在多步之间/重试之间保留；
            # 第一次创建时从工作区复制一份最新源码。每个步骤只带自己目标文件的旧内容，
            # 不再把其它 AC 的测试整份塞进上下文。
            if not os.path.isdir(stage):
                shutil.rmtree(stage, ignore_errors=True)
                _copy_workspace(self.workspace, stage)
            target_file = str(ctx.get("test_target_file") or "").replace("\\", "/")
            previous = self._stage_file_code(stage, target_file)
        else:
            if os.path.isdir(stage):
                shutil.rmtree(stage)
            _copy_workspace(self.workspace, stage)
            previous = self._previous_test_code(node, attempt)
        staged_ws = _WorkspaceAdapter(stage)
        rework = ctx.get("rework_context") or ""
        contract_text = ""
        if _contract_mod is not None and ctx.get("contract"):
            try:
                contract_text = _contract_mod.prompt_summary(ctx.get("contract"))
            except Exception:
                contract_text = ""
        tool = _ToolGenAdapter(
            self.client, self.settings, staged_ws, log=self.log, ai_id=self.ai_id,
            tools=_TEST_GEN_TOOLS,
            system_prompt=self._prompt(node, task, rework, previous,
                                       criteria=criteria, step_note=step_note,
                                       step_mode=step_mode,
                                       module_files=module_files,
                                       contract_text=contract_text),
            allow_commands=False, run_tests=False, temperature=0.7,
            defer_test_validation=True,
        )
        ctx = dict(ctx or {})
        # 测试代码动辄上万字符：settings 里的 max_tokens=4096 会把 write_file 的
        # content 截断成半截文件（RUN-20261213-6BDE）。测试生成至少给 8192。
        ctx["min_output_tokens"] = max(int(ctx.get("min_output_tokens") or 0), 8192)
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
        if step_mode:
            # 逐子步骤模式只保留当前步骤目标文件范围内的既有测试，
            # 避免把 staging 里其它模块/其它 AC 的文件一并写进本轮输出。
            candidates |= {
                rel for rel in _stage_test_files(stage)
                if _file_matches_task_files(rel, task)
            }
        for candidate in sorted(candidates):
            try:
                full, rel = _relative_file(stage, candidate)
            except ValueError:
                continue
            if not _allowed_test_rel(rel) or not os.path.isfile(full):
                continue
            text = _read_text(full)
            problem = _test_file_problem(text)
            if not problem:
                problem = _js_syntax_problem(full)
            if not problem and "\ufffd" in text:
                problem = "文件含乱码替换字符（），必须重写为规范简体中文"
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
            # 截断/乱码/格式违规都是“写法问题”，重新生成有机会成功；不能像
            # 没写文件那样直接判死，否则引擎会把问题升级成人工。
            retryable = bool(rejected)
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
                    "retryable": retryable,
                },
            }
        # 自动重试必须真的改测试文件：上一轮失败后模型若只改了别的东西、测试原样
        # 复制，再 promote 只会把同一份坏测试再跑一遍（RUN-20261213-727F attempt-4）。
        changed_tests = [
            rel for rel in changed
            if _allowed_test_rel(rel) and os.path.isfile(os.path.join(stage, rel))
        ]
        # 只有“上一轮测试失败后的定向重试”才必须改写测试。单文件实现链中
        # 上游回退会把测试节点复位重跑，此时测试本身可能已经正确，允许模型
        # 原样重新生成，不能套用失败重试的“必须改动”规则，否则会把正确的
        # 测试判成测试代码错误并重试到人工熔断。
        if _test_generation_requires_change(attempt, changed_tests, rework):
            return {
                "ok": False,
                "output": {
                    "artifact": "test-v1",
                    "summary": "本轮没有改写任何测试文件，自动重试无效",
                    "passed": 0,
                    "total": 0,
                    "files": [],
                    "test_files": files,
                    "test_stage": stage,
                },
                "error": {
                    "code": "FAILED_TEST",
                    "reason": ("第 %d 轮重试没有改写任何测试文件；"
                               "拒绝把上一轮的失败测试再次交付" % attempt),
                    "retryable": False,
                },
            }
        manifest = _write_manifest(stage, files, task, node)
        sources = {}
        for rel in files:
            full, normalized = _relative_file(stage, rel)
            sources[normalized] = _read_text(full)
        mapping = scan_acceptance_map(sources, criteria)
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
        pre_impl = bool(task.get("testgen_only")) and not task.get("post_impl_refresh")
        declared_problems = declared_interface_problems(
            self.workspace, stage, files, task, module_files,
            require_actual=not pre_impl)
        if declared_problems:
            failure = (
                "ImportError: 测试引用了设计/契约未声明的本地入口。只能调用设计 "
                "public_api 或当前实现真实导出的函数/类；请按清单重写测试。\n"
                + "\n".join(declared_problems))
            report = build_report(
                task or node, [], collect_errors=1, error_code="FAILED_TEST",
                extra={"failure_owner": "test",
                       "failure_signature": "undeclared test interface",
                       "output_tail": failure, "test_repairable": True})
            report_path = write_report(self.workspace, report, stage, node)
            return {
                "ok": False,
                "output": {
                    "artifact": "test-v1",
                    "summary": "测试引用了未声明的公开入口，已退回重写",
                    "passed": 0,
                    "total": len(cases),
                    "files": [],
                    "test_files": files,
                    "test_stage": stage,
                    "staged_code": staged_code,
                    "acceptance_map": mapping,
                    "acceptance": manifest.get("acceptance") or [],
                    "uncovered_acceptance": [],
                    "test_report": report,
                    "test_report_path": report_path,
                    "output_tail": failure,
                    "error_code": "FAILED_TEST",
                },
                "error": {"code": "FAILED_TEST", "reason": failure,
                          "retryable": True},
            }
        scope_problems = test_module_scope_problems(
            stage, files, str(task.get("module_id") or "").strip(), module_files)
        if scope_problems:
            failure = (
                "ImportError: 测试导入了本模块之外的实现文件。只能依赖本模块声明的"
                "实现文件，不能借用其他模块的 API/路由。\n" + "\n".join(scope_problems))
            report = build_report(
                task or node, [], collect_errors=1, error_code="FAILED_TEST",
                extra={"failure_owner": "test",
                       "failure_signature": "test import outside module scope",
                       "output_tail": failure, "test_repairable": True})
            report_path = write_report(self.workspace, report, stage, node)
            return {
                "ok": False,
                "output": {
                    "artifact": "test-v1",
                    "summary": "测试导入了本模块之外的实现文件，已退回重写",
                    "passed": 0,
                    "total": len(cases),
                    "files": [],
                    "test_files": files,
                    "test_stage": stage,
                    "staged_code": staged_code,
                    "acceptance_map": mapping,
                    "acceptance": manifest.get("acceptance") or [],
                    "uncovered_acceptance": [],
                    "test_report": report,
                    "test_report_path": report_path,
                    "output_tail": failure,
                    "error_code": "FAILED_TEST",
                },
                "error": {
                    "code": "FAILED_TEST",
                    "reason": failure,
                    "retryable": False,
                },
            }
        import_scan = ({"implementation": [], "test": []} if pre_impl
                       else _missing_python_source_imports(stage, files))
        missing_test_imports = ([] if pre_impl else (
            _missing_js_test_exports(stage, files)
            + _missing_python_test_imports(stage, files)
            + import_scan["test"]))
        missing_source_imports = [] if pre_impl else import_scan["implementation"]
        if missing_test_imports or missing_source_imports:
            implementation_error = bool(missing_source_imports)
            problems = missing_test_imports + missing_source_imports
            reason = "\n".join(problems)
            failure = (
                ("ImportError: 业务模块之间存在不存在的本地模块/符号导入，"
                 "应回退修复实现而不是重写测试。\n" if implementation_error else
                 "ImportError: 测试导入了业务模块没有公开的模块、函数、类或常量。"
                 "请依据源码真实公开接口重写测试；若验收要求的能力确实缺失，"
                 "应在明确接口契约后转回实现任务。\n") + reason
            )
            error_code = "FAILED_IMPORT" if implementation_error else "FAILED_TEST"
            report = build_report(
                task or node, [], collect_errors=1, error_code=error_code,
                extra={
                    "failure_owner": "implementation" if implementation_error else "test",
                    "failure_signature": ("implementation import mismatch"
                                          if implementation_error
                                          else "missing local import"),
                    "output_tail": failure,
                },
            )
            report_path = write_report(self.workspace, report, stage, node)
            return {
                "ok": False,
                "output": {
                    "artifact": "test-v1",
                    "summary": ("业务模块导入不一致，已退回实现修复" if implementation_error
                                else "测试引用了源码不存在的导出，已退回重写"),
                    "passed": 0,
                    "total": len(cases),
                    "files": [],
                    "test_files": files,
                    "test_stage": stage,
                    "staged_code": staged_code,
                    "acceptance_map": mapping,
                    "acceptance": manifest.get("acceptance") or [],
                    "uncovered_acceptance": [],
                    "test_report": report,
                    "test_report_path": report_path,
                    "output_tail": failure,
                    "error_code": error_code,
                },
                "error": {
                    "code": error_code,
                    "reason": failure,
                    "retryable": False,
                },
            }
        api_problems = [] if pre_impl else (
            _python_test_api_problems(stage, files)
            + _python_test_call_problems(stage, files))
        if api_problems:
            reason = ("ParamError: 测试调用真实业务接口时，参数或返回值形状与实现不一致。"
                      "请按真实函数签名和返回结构重写测试。\n")
            reason += "\n".join(api_problems[:30])
            if len(api_problems) > 30:
                reason += "\n另有 %d 项接口不一致，请整体按真实接口重写。" % (
                    len(api_problems) - 30)
            report = build_report(
                task or node, [], collect_errors=1, error_code="FAILED_TEST",
                extra={
                    "failure_owner": "test",
                    "failure_signature": "constructor argument mismatch",
                    "output_tail": reason,
                },
            )
            report_path = write_report(self.workspace, report, stage, node)
            return {
                "ok": False,
                "output": {
                    "artifact": "test-v1",
                    "summary": "测试调用真实接口的参数或返回值不一致，已退回重写",
                    "passed": 0,
                    "total": len(cases),
                    "files": [],
                    "test_files": files,
                    "test_stage": stage,
                    "staged_code": staged_code,
                    "acceptance_map": mapping,
                    "acceptance": manifest.get("acceptance") or [],
                    "uncovered_acceptance": [],
                    "test_report": report,
                    "test_report_path": report_path,
                    "output_tail": reason,
                    "error_code": "FAILED_TEST",
                },
                "error": {
                    "code": "FAILED_TEST",
                    "reason": reason,
                    "retryable": False,
                },
            }
        missing = uncovered_acceptance(task or node, cases, criteria=criteria)
        # 逐子步骤模式：当前子步骤必须严格覆盖它负责的那一条 AC；
        # 非分步模式维持原来的宽容比例，避免小缺口卡死整节点。
        uncovered_blocking = bool(missing) and (
            step_mode or not coverage_within_tolerance(task or node, missing,
                                                       total=len(criteria)))
        if uncovered_blocking:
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
            "pre_implementation": pre_impl,
            "pre_implementation_frozen": pre_impl,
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
        task = ctx.get("task") or {}
        stage = ctx.get("test_stage") or (node.get("output") or {}).get("test_stage")
        candidate = ctx.get("candidate") or {}
        candidate_root = str(candidate.get("root_abs") or "")
        source_root = candidate_root if candidate_root and os.path.isdir(candidate_root) \
            else None
        frozen_task = bool(task.get("test_frozen")
                           and not task.get("testgen_only"))
        if frozen_task:
            # 校验以冻结时的活工作区为准；代码候选快照可能早于测试重新冻结，
            # 其中携带的是旧测试，不能用旧快照误报测试被篡改。
            changed = frozen_test_changes(self.workspace, task,
                                          registry_workspace=self.workspace)
            if changed:
                reason = "冻结测试被篡改，拒绝执行：" + "；".join(
                    "%s（%s）" % (item.get("path"), item.get("reason"))
                    for item in changed[:6])
                return {
                    "ok": False,
                    "output": {"artifact": "test-v1", "passed": 0, "total": 0,
                               "files": [], "frozen_changes": changed},
                    "error": {"code": "FAILED_TEST",
                              "reason": reason, "retryable": False},
                }
            # 冻结测试任务不使用旧的 test_stage：上一轮可能残留
            # TestGenAgent 重新生成的单文件 staging，直接复用会绕过冻结文件。
            try:
                stage = prepare_frozen_test_stage(
                    self.workspace, node, task, source_root=source_root)
            except (OSError, ValueError) as exc:
                return {
                    "ok": False,
                    "output": {"artifact": "test-v1", "passed": 0,
                               "total": 0, "files": []},
                    "error": {"code": "FAILED_TEST", "reason": str(exc),
                              "retryable": False},
                }
        if not stage or not os.path.isdir(stage):
            return {
                "ok": False,
                "output": {"artifact": "test-v1", "passed": 0, "total": 0, "files": []},
                "error": {"code": "FAILED_TEST", "reason": "找不到已冻结的测试 staging",
                          "retryable": False},
            }
        if candidate:
            manifest = load_manifest(stage) or {}
            manifest["candidate"] = candidate
            _write_json(os.path.join(stage, "manifest.json"), manifest)
        self.log("执行冻结测试 staging：%s（%s）"
                 % (stage, "候选 %s" % candidate.get("hash", "")[:12]
                    if candidate else "活工作区"))
        result = execute_test_unit(
            self.workspace, stage, node, task,
            timeout=ctx.get("test_timeout"),
            source_root=source_root,
        )
        if candidate and isinstance(result, dict):
            output = result.get("output") or {}
            report = result.get("report") or output.get("test_report")
            if isinstance(report, dict):
                report["candidate"] = dict(candidate)
                report_path = str(output.get("test_report_path") or "")
                if report_path:
                    _write_json(report_path, report)
                stage_report = os.path.join(stage, REPORT_NAME)
                if os.path.isdir(stage):
                    _write_json(stage_report, report)
                output["candidate"] = dict(candidate)
            result["candidate"] = dict(candidate)
        return result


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
