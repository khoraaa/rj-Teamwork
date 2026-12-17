"""真实执行器：让模型在**受限工作区**里写代码、读文件、跑命令。

这不是"让模型输出一段 JSON 就当完成"，而是：
  1. 每次运行有一个独立工作区目录（`<数据目录>/runs/<run_id>/workspace`）；
  2. 模型通过工具调用真的落盘、真的跑测试命令；
  3. 所有路径都做越界检查，命令有白名单、超时、输出截断，环境变量不泄露密钥；
  4. 结束时按工作区实际内容统计产物（文件、行数、sha256、测试结果），而不是模型自报。

本地模拟模式（mode=mock）完全不碰这里，保证无密钥时全流程与旧版一致。
"""
import hashlib
import inspect
import json
import os
import re
import importlib.util
import shlex
import shutil
import signal
import subprocess
import sys
import time

# 直接指向当前解释器：Windows 上 `python` 常被 Store 别名挡住（exit 9009）
PYTHON = ('"%s"' % sys.executable) if " " in sys.executable else sys.executable

MAX_FILE_BYTES = 400 * 1024
MAX_RUN_BYTES = 24 * 1024 * 1024
MAX_OUTPUT = 8000

# 允许执行的命令首词（只放开发/测试常用工具，运维类命令一律不给）
ALLOWED_PROGRAMS = {
    "python", "python3", "py", "pip", "pytest", "node", "npm", "npx", "tsc",
    "eslint", "jest", "vitest", "vite", "go", "cargo", "rustc", "mvn", "java",
    "javac", "dotnet", "make", "cmake", "gcc", "g++", "git", "echo", "dir", "type",
}
SHELL_META = ("&&", "||", "|", ";", ">", "<", "`", "$(", "${", "\n", "\r")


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
            dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__", "node_modules", ".venv")]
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
        """{path: {bytes, sha256}}，用于算出"这次真正改了哪些文件"。"""
        snap = {}
        for item in self.list("", depth=8):
            try:
                with open(os.path.join(self.root, item["path"]), "rb") as f:
                    snap[item["path"]] = {"bytes": item["bytes"],
                                          "sha256": sha256_bytes(f.read())[:16]}
            except OSError:
                continue
        return snap

    # ---------------- 命令执行 ----------------
    def run(self, command, timeout=120):
        cmd = (command or "").strip()
        if not cmd:
            raise ValueError("命令为空")
        if len(cmd) > 400:
            raise ValueError("命令过长")
        for meta in SHELL_META:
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
    m = re.search(r"(\d+) passed[^\d]*(\d+) failed", text)
    if m:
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
     "description": "把完整内容写入工作区文件（覆盖写）。必须写可运行的完整代码，不要留 TODO 或省略号。",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string", "description": "相对路径，如 src/app.py"},
         "content": {"type": "string", "description": "文件完整内容"}},
         "required": ["path", "content"]}},
    {"name": "run_command",
     "description": "在工作区里执行一条命令（只允许 pytest/python/node/npm/git 等开发命令）。"
                    "每次调用只能是一条命令；禁止使用 &&、||、|、;、>、< 等 shell 串接符。",
     "parameters": {"type": "object", "properties": {
         "command": {"type": "string", "description": "单条完整命令，例如 node --test tests/a.test.mjs；不要拼接第二条命令"}},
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


def _accepts_temperature(chat):
    """老客户端/测试桩可能没有 temperature 参数，按签名判断后再传，避免 TypeError。"""
    if chat is None:
        return False
    try:
        params = inspect.signature(chat).parameters
    except (TypeError, ValueError):
        return True
    if "temperature" in params:
        return True
    return any(p.kind == p.VAR_KEYWORD for p in params.values())


class ToolAgent:
    """工具型 Agent。"""
    """带工具的编码执行器。run() 返回 {ok, output, error}，由编排器转成节点状态。"""

    name = "tool"

    def __init__(self, client, settings, workspace, log=None, ai_id=None,
                 tools=None, system_prompt=None, allow_commands=True,
                 run_tests=True, temperature=0.2, allowed_files=None):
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
        # 测试生成需要更高的温度，避免每次失败后逐字重复同一份代码
        self.temperature = 0.2 if temperature is None else float(temperature)

    # ---------------- 工具分发 ----------------
    def _exec_tool(self, name, args):
        try:
            if name == "list_files":
                return {"ok": True, "files": self.ws.list(args.get("path") or "")}
            if name == "read_file":
                return {"ok": True, **self.ws.read(args.get("path") or "")}
            if name == "write_file":
                path = args.get("path") or ""
                content = str(args.get("content") or "")
                placeholder = content.strip().lower().rstrip(";")
                if placeholder in {"placeholder", "todo", "tbd", "待实现"}:
                    raise ValueError("拒绝用占位词覆盖任务文件：%s" % path)
                if self.allowed_files is not None:
                    _target, normalized = self.ws.safe_path(path)
                    if normalized not in self.allowed_files:
                        raise ValueError(
                            "此任务只能写入声明的目标文件：%s；拒绝写入 %s" %
                            ("、".join(sorted(self.allowed_files)) or "（无）", normalized))
                info = self.ws.write(args.get("path") or "", content)
                self.log("写入 %s（%d 字节）" % (info["path"], info["bytes"]))
                return {"ok": True, **info}
            if name == "run_command":
                if not self.allow_commands:
                    return {"ok": False, "error": "当前测试生成阶段禁止执行命令"}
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
            return "\n".join([
                "你是 AutoFlow 的集成验收 Agent。此节点的目标是检查并汇总已有模块，不是重新实现项目。",
                "先查看工作区和已有测试，只运行一次最合适的集成/回归测试命令。",
                "若测试失败，依据真实错误做最小修复并重跑；若测试通过，不要为了满足形式而写文件。",
                "运行结果已满足验收后立即调用 finish，summary 说明测试命令、退出码和测试结果；files 可为空。",
                "每次 run_command 只允许一条命令，不要使用 &&、||、|、;、>、< 等 shell 串接符。",
                "任务类型：integration；节点：%s" % (node.get("name") or "集成测试"),
            ])
        return "\n".join([
            "你是一名资深工程师，在隔离工作区里完成一个具体开发任务。",
            "规则：",
            "1. 先 list_files 看清现状，再动手；新项目就从零建目录结构。",
            "2. write_file 必须写**完整可运行**的代码：不要省略号、不要 TODO、不要伪代码。",
            "3. 写完用 run_command 跑一次测试或自检（python -m pytest -q / npm test / node 脚本）。",
            "3a. run_command 每次只传一条命令；不要使用 &&、||、|、;、>、< 等 shell 串接符。",
            "4. 测试失败要自己改，最多迭代 %s 步。" % (self.settings.get("max_steps") or 14),
            "5. 结束时调用 finish，files 里列出真正写过的文件。",
            "6. 只用标准库或已声明的依赖，不要联网下载。",
            "任务类型：%s；节点：%s" % (node.get("kind") or "implementation",
                                        node.get("name") or ""),
        ])

    def _user_prompt(self, node, ctx):
        task = ctx.get("task") or {}
        spec = ctx.get("spec") or {}
        req = str(ctx.get("requirement") or "").strip()
        lines = [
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
            lines.append("目标文件：" + "、".join(task["files"]))
        if task.get("acceptance"):
            lines.append("验收标准：")
            lines.extend("- " + str(a) for a in task["acceptance"][:8])
        rework = ctx.get("rework") or {}
        rework_note = str(rework.get("note") or "").strip()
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
            lines.extend([
                "",
                "## 自主诊断与修复要求",
                "先检查失败用例、对应实现和相关上下文，判断最可能的根因，并形成简短、具体的修复方案；"
                "不要把猜测当事实，也不要只根据意见或错误文本盲目改代码。",
                "然后在隔离工作区实施最小修复，运行失败用例及相关回归测试；若仍失败，"
                "根据新的失败证据重新诊断并修正，不要重复原样重试。",
                "调用 finish 时，summary 必须简洁说明“根因、修复、验证结果”；"
                "notes 记录无法确认的原因或仍未解决的风险。没有实际运行测试时不得声称测试通过。",
                "如果根因无法确认、修复存在风险或验证仍失败，调用 finish 并设置 blocked=true，"
                "说明原因；不要把未解决的返工报告为成功。",
            ])
        lines.append("")
        lines.append("## 工作区现状")
        files = self.ws.list("", depth=3)
        if files:
            lines.extend("- %s (%d B)" % (f["path"], f["bytes"]) for f in files[:40])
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
        if kind in ("implementation", "foundation", "design", "delivery"):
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
        rework_target = self._rework_target(required_targets, ctx) if rework_required else ""
        written_paths = []
        tool_errors = []
        invalid_write_calls = 0
        empty_write_calls = 0
        plain_fallback_targets = set()
        preexecuted_test = None
        no_tool_turns = 0
        last_missing_hint = None
        output_budget = max(int(self.settings.get("max_tokens") or 4096),
                            int((ctx or {}).get("min_output_tokens") or 0))
        # 节点自带 timeout 时以它为准：超时要能被引擎归类成 E-TIMEOUT 并触发重试
        timeout_s = node.get("timeout") or ctx.get("timeout") or self.settings.get("timeout") or 180
        timeout_s = max(1, min(int(timeout_s), 600))

        while steps < max_steps:
            steps += 1
            try:
                missing_before = self._missing_targets(required_targets)
                current = self.ws.snapshot()
                changed_targets_before = [
                    path for path in required_targets
                    if before.get(path, {}).get("sha256")
                    != current.get(path, {}).get("sha256")
                ]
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
                tool_choice = None
                tool_names = {item.get("name") for item in self.tools}
                if ((missing_before or (rework_required and not changed_targets_before))
                        and self.tools and "write_file" in tool_names):
                    tool_choice = {
                        "type": "function",
                        "function": {"name": "write_file"},
                    }
                elif required_targets and self.tools and "finish" in tool_names:
                    tool_choice = {
                        "type": "function",
                        "function": {"name": "finish"},
                    }
                kwargs = {}
                if _accepts_temperature(getattr(self.client, "chat", None)):
                    kwargs["temperature"] = getattr(self, "temperature", 0.2)
                res = self.client.chat(messages, tools=self.tools, timeout=timeout_s,
                                       ai_id=getattr(self, "ai_id", None),
                                       tool_choice=tool_choice,
                                       max_tokens=output_budget, **kwargs)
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
            if res.get("finish") == "length" and output_budget < 16384:
                # 工具调用里的长文件同样会被截断（如 tests/*.test.mjs 只写到一半）：
                # 这一轮已经落盘半截文件，下一轮必须抬高预算，否则重写多少次都会再截断。
                output_budget = min(output_budget * 2, 16384)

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
                            "代码放入工具参数。"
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
                    tool_errors.append({
                        "step": steps,
                        "tool": name,
                        "error": str(result.get("error") or "工具执行失败")[:500],
                    })
                    if name == "write_file":
                        invalid_write_calls += 1
                        self.log("write_file 未落盘：%s"
                                 % str(result.get("error") or "未知原因")[:300])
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
                        if invalid_write_calls >= 3 and not fallback_target:
                            code = "FAILED_TEST" if kind == "verification" else "E-AGENT"
                            return {
                                "ok": False,
                                "error": {
                                    "code": code,
                                    "reason": "模型连续 3 次给出无效 write_file 参数，已停止无效重试",
                                },
                                "output": {
                                    "artifact": node.get("out_schema") or "code-result-v1",
                                    "steps": steps,
                                    "tool_errors": tool_errors[-3:],
                                },
                            }
                if name == "write_file" and result.get("ok") and result.get("path"):
                    invalid_write_calls = 0
                    written_paths.append(result["path"])
                if (name == "run_command" and result.get("ok")
                        and result.get("code") == 0 and kind == "integration"):
                    command = str(args.get("command") or "").strip()
                    if re.match(r"(?i)^(?:npm\s+test|(?:python(?:\d+(?:\.\d+)?)?|py)(?:\s|$).*pytest|pytest(?:\s|$)|node\s+--test(?:\s|$)|npx\s+(?:jest|vitest))",
                                command):
                        preexecuted_test = (command, result)
                if result.get("done"):
                    summary = result.get("summary") or ""
                    finished = {
                        "summary": summary,
                        "files": result.get("files") or [],
                        "notes": result.get("notes") or "",
                        "blocked": bool(result.get("blocked")),
                    }
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id") or "call_%d" % i,
                    "name": name,
                    "content": json.dumps(result, ensure_ascii=False)[:6000]})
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

        if rework_required and required_targets and not changed_targets:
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
                },
                "error": {
                    "code": "E-AGENT",
                    "reason": "返工没有修改任何任务目标文件，不能报告修复成功",
                },
            }

        if (not changed and kind in ("implementation", "foundation", "delivery")
                and not (finished and finished.get("summary"))):
            return {"ok": False, "output": {"artifact": node.get("out_schema") or "code-result-v1",
                                            "steps": steps},
                    "error": {"code": "E-AGENT",
                              "reason": "模型跑了 %d 步但没写入任何文件" % steps}}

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

        # 产物按节点**声明**的 schema 产出，而不是按 kind 猜：
        # 猜错 schema 会被格式门拦下并触发无意义重试。
        schema = node.get("out_schema") or "code-result-v1"
        payload = dict(base, artifact=schema)
        if (finished or {}).get("blocked"):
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
            cmd = detect_test_command(self.ws)
            if not cmd:
                return {"ok": False, "output": dict(payload, passed=0, total=0),
                        "error": {"code": "E-REVIEW",
                                  "reason": "工作区里没有可执行的测试"
                                            "（需要 tests/ 目录或 package.json 的 test 脚本），"
                                            "不能声称通过"}}
            same_test = bool(preexecuted_test and (
                preexecuted_test[0].strip() == cmd.strip()
                or (preexecuted_test[0].lower().startswith("npm test")
                    and cmd.lower().startswith("npm test"))))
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
