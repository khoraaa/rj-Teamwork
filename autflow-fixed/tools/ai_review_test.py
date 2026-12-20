#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""AI 评审关口：评审上游真实代码的可行性与质量，出结论后再交人工审核。

用一个本地假的 OpenAI 兼容端点，验证：

  1. 评审节点读的是**上游落盘的真实代码**（假模型收到的 prompt 里有生成的代码）；
  2. 报告结构完整：verdict / score / findings / reviewed / ai / merged；
  3. 评审跑完节点停 WAITING_REVIEW、运行停 WAITING_HUMAN —— 交人工，不由 AI 放行；
  4. 人工通过 → 下游继续跑完；
  5. 人工退回（不指定目标）默认回到**被评审的实现节点**，退回意见带 AI 结论，
     旧评审报告作废；
  6. 关掉 AI 评审时行为回到原样：评审节点不留报告、不拦人工。

自带服务与假端点，直接 `python tools/ai_review_test.py`。
"""
import json
import os
import re
import socket
import subprocess
import sys

try:  # Windows 控制台下打印 ✓/✗ 会撞 GBK，兜底成 replace 再输出
    import _console  # noqa: F401
except ImportError:
    pass
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "server.py")
sys.path.insert(0, ROOT)

PASS, FAIL = [], []
BASE = ""
DATA_DIR = ""
CODE_MARK = "GENERATED_BY_MODEL_FOR_REVIEW"
REVIEW_CALLS = []          # 每次评审请求的 prompt，用来证明"评审的是真实代码"
STUB_STATE = {"empty": False}   # True 时模拟"max_tokens 被思考内容吃光、正文为空"


def check(cond, label):
    (PASS if cond else FAIL).append(label)
    print(("  ✓ " if cond else "  ✗ ") + label)
    return bool(cond)


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def review_report(prompt):
    """假评审模型：认领 prompt 里第一个文件，给一条 high 问题。"""
    match = re.search(r"^### (\S+?)（", prompt, re.M)
    path = match.group(1) if match else "src/m1/service.py"
    return {
        "verdict": "warn",
        "score": 72,
        "summary": "整体可行：结构清楚、能落盘；但错误处理与测试证据不足。",
        "feasibility": {"score": 82, "note": "按现有接口可以满足验收条款"},
        "quality": {"score": 64, "note": "异常分支缺失，没有测试证据"},
        "dimensions": {"correctness": 70, "robustness": 55, "security": 85,
                       "testability": 50, "maintainability": 75},
        "findings": [{
            "severity": "high", "category": "robustness", "file": path, "line": 3,
            "title": "没有处理密码错误的分支",
            "detail": "登录函数直接返回成功，验收条款「密码错误返回 401」无法达成。",
            "suggestion": "补 401 分支并加一条用例",
        }],
        "suggestions": ["把口令哈希抽成独立函数"],
        "acceptance": [],
    }


class StubModel(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {}
        messages = payload.get("messages") or []
        system = " ".join(str(m.get("content") or "") for m in messages
                          if m.get("role") == "system")
        user = " ".join(str(m.get("content") or "") for m in messages
                        if m.get("role") == "user")
        if payload.get("tools") and "任务类型：verification" in system:
            target_match = re.search(r"目标文件：([^\s、]+)", user)
            target = target_match.group(1) if target_match else "tests/test_m1.py"
            choice = payload.get("tool_choice") or {}
            function = (choice.get("function") or {}).get("name")
            # 第一轮平台不强制 write_file（允许模型先读代码），于是 tool_choice 为空；
            # 假模型在本场景要写测试文件，不能一上来就 finish。
            if function == "write_file" or not function:
                arguments = {
                    "path": target,
                    "content": (
                        "from src.m1.service import login\n\n"
                        "# acceptance: AC-1\n"
                        "def test_ac1_valid_credentials_return_token():\n"
                        "    assert login('demo', 'secret').startswith('token:')\n"
                        "\n"
                        "# acceptance: AC-2\n"
                        "def test_ac2_invalid_credentials_are_rejected():\n"
                        "    try:\n"
                        "        login('demo', 'wrong')\n"
                        "    except PermissionError:\n"
                        "        return\n"
                        "    raise AssertionError('invalid credentials were accepted')\n"
                    ),
                }
            else:
                arguments = {"summary": "为生成的 handler 添加行为测试",
                             "files": [target]}
                function = "finish"
            body = {
                "id": "stub-test",
                "choices": [{
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "stub-call",
                            "type": "function",
                            "function": {
                                "name": function,
                                "arguments": json.dumps(arguments, ensure_ascii=False),
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20},
            }
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if "评审专家" in system:
            REVIEW_CALLS.append(user)
            if STUB_STATE["empty"]:
                # 模拟真实故障：预算被思考内容吃光，正文为空、finish_reason=length
                content, finish = "", "length"
            else:
                content, finish = json.dumps(review_report(user), ensure_ascii=False), "stop"
        elif 'artifact=\"design-v1\"' in system:
            # 新版 DesignAgent 直接要求 design-v1 JSON，不再调用 ToolAgent
            # 写设计文档；假模型应按该契约响应，不能让前置设计节点误报 E-FORMAT。
            content = json.dumps({
                "artifact": "design-v1",
                "entities": [{"id": "user", "name": "用户", "kind": "model"}],
                "endpoints": [{"id": "login", "method": "POST",
                               "path": "/api/login", "entity": "user"}],
            }, ensure_ascii=False)
            finish = "stop"
        else:
            target_match = re.search(r"目标文件：([^\s、]+)", user)
            target = target_match.group(1) if target_match else ""
            if target.endswith("models.py"):
                content = (
                    "from dataclasses import dataclass\n\n"
                    "@dataclass\n"
                    "class User:\n"
                    "    username: str\n"
                    "    password: str\n\n"
                    "def validate_user(username, password):\n"
                    "    if not username or not password:\n"
                    "        raise ValueError('username and password are required')\n"
                    "    return True\n"
                )
            elif target.endswith("service.py"):
                content = (
                    '"""%s"""\n'
                    "from .models import User, validate_user\n\n"
                    "def issue_token(user):\n"
                    "    return 'token:' + user.username\n\n"
                    "def login(username, password):\n"
                    "    validate_user(username, password)\n"
                    "    if username != 'demo' or password != 'secret':\n"
                    "        raise PermissionError('invalid credentials')\n"
                    "    return issue_token(User(username, password))\n"
                ) % CODE_MARK
            elif target.endswith("api/m1.py"):
                content = (
                    "from src.m1.service import login\n\n"
                    "def post_user(username, password):\n"
                    "    try:\n"
                    "        return {'status': 200, 'token': login(username, password)}\n"
                    "    except (ValueError, PermissionError):\n"
                    "        return {'status': 401, 'error': 'unauthorized'}\n"
                )
            else:
                content = "def handler() -> str:\n    return 'ok'\n"
            finish = "stop"
        body = {
            "id": "stub",
            "choices": [{"message": {"role": "assistant", "content": content},
                         "finish_reason": finish}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20},
        }
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def start_stub():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), StubModel)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, "http://127.0.0.1:%d" % httpd.server_address[1]


def start_server(data_dir=None):
    global DATA_DIR
    port = free_port()
    if data_dir:
        DATA_DIR = data_dir
    else:
        DATA_DIR = tempfile.mkdtemp(prefix="autflow-aireview-")
    env = dict(os.environ)
    env["AUTFLOW_DATA_DIR"] = DATA_DIR
    for key in ("AUTFLOW_LLM_BASE_URL", "AUTFLOW_LLM_API_KEY", "AUTFLOW_LLM_MODE",
                "AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, SERVER, "--host", "127.0.0.1",
                             "--port", str(port)], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc, "http://127.0.0.1:%d" % port


def call(path, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_health():
    for _ in range(100):
        try:
            call("/api/health", timeout=2)
            return True
        except Exception:
            time.sleep(0.1)
    return False


def nodes(state):
    return state.get("nodes") or []


def review_nodes(state):
    return [n for n in nodes(state) if str(n.get("kind") or "") == "review"]


def describe_nodes(state):
    return "; ".join(
        "%s[%s,%s]%s" % (
            n.get("id"), n.get("name"), n.get("status"),
            (": " + str(n.get("message"))) if n.get("message") else "")
        for n in nodes(state))


def wait_for(pred, timeout=120.0, interval=0.3, approve=True):
    """轮询状态；顺手把普通审批节点通过（不代表通过 AI 评审）。"""
    deadline = time.time() + timeout
    state = {}
    while time.time() < deadline:
        state = call("/api/state")
        if pred(state):
            return state
        if approve:
            for n in nodes(state):
                if n.get("type") == "approval" and n.get("status") == "WAITING_HUMAN":
                    try:
                        call("/api/nodes/%s/approval" % n["id"],
                             {"action": "approve", "comment": "自动通过"}, timeout=15)
                    except Exception:
                        pass
                elif (n.get("kind") == "verification"
                      and n.get("status") == "WAITING_REVIEW"):
                    try:
                        call("/api/nodes/%s/test-review" % n["id"],
                             {"decision": "approve", "comment": "测试代码自动审查通过"},
                             timeout=15)
                    except Exception:
                        pass
        time.sleep(interval)
    return state


def check_model_failures():
    """模型没给可用报告时：必须抛可重试的 E-FORMAT，并说清 max_tokens / 截断。"""
    import llm_client
    import review_agent

    class FakeLLM:
        def __init__(self, reply):
            self.reply = reply

        def chat(self, messages, **kwargs):
            return self.reply

    files = [{"path": "src/m1/service.py", "code": "def login():\n    return True\n",
              "lines": 2, "bytes": 30, "node_id": "N7", "node_name": "实现"}]
    payload = {"files": files, "acceptance": [{"text": "密码错误返回 401"}]}

    for label, reply, expect in [
        ("空正文 + 只有思考内容", {"content": "", "finish": "length",
                                   "reasoning": "thinking...", "usage": {"in": 100, "out": 4096}},
         ["空内容", "max_tokens", "截断", "思考内容"]),
        ("正文被截断成半截 JSON", {"content": '{"verdict": "warn", "score": 70',
                                  "finish": "length"},
         ["JSON", "max_tokens"]),
        ("返回的不是 JSON", {"content": "我觉得这段代码还行", "finish": "stop"},
         ["不是 JSON", "开头是"]),
    ]:
        try:
            review_agent.review(payload, FakeLLM(reply), max_tokens=4096)
        except llm_client.LLMError as exc:
            code = getattr(exc, "code", "")
            text = str(getattr(exc, "message", "") or exc)
            check(code == "E-FORMAT", "%s → 错误码是 E-FORMAT（可重试）：%s" % (label, code))
            check(all(k in text for k in expect),
                  "%s → 错误信息可诊断：%s" % (label, text[:90]))
        else:
            check(False, "%s → 应该抛错，实际静默返回了报告" % label)

    reply = {"content": "", "finish": "stop"}
    try:
        review_agent.review(payload, FakeLLM(reply), max_tokens=4000)
    except llm_client.LLMError as exc:
        check(not isinstance(exc, llm_client.LLMNotConfigured),
              "空回复按格式门处理（不当成「未配置模型」去静默降级）")

    class TruncationThenSuccess:
        def __init__(self):
            self.budgets = []
            self.messages = []

        def chat(self, messages, **kwargs):
            self.budgets.append(kwargs.get("max_tokens"))
            self.messages.append(messages)
            if len(self.budgets) == 1:
                return {"content": '{"verdict":"warn","score":70',
                        "finish": "length"}
            return {"content": json.dumps({
                "verdict": "warn",
                "score": 70,
                "summary": "已精简的完整报告",
                "findings": [],
                "acceptance": [{"text": "密码错误返回 401",
                                "status": "unknown", "note": "证据不足"}],
            }), "finish": "stop", "model": "stub-reviewer"}

    recovering = TruncationThenSuccess()
    report = review_agent.review(payload, recovering, max_tokens=4096)
    check(len(recovering.budgets) == 2 and recovering.budgets == [4096, 8192],
          "截断后自动提高 max_tokens 重试")
    check(report.get("ai", {}).get("attempts") == 2
          and report.get("ai", {}).get("available") is True,
          "重试拿到完整报告后正常标记 AI 评审")
    check("最多列 5 个最重要的问题" in recovering.messages[1][-1]["content"],
          "重试提示模型精简输出，减少再次截断")


def main():
    global BASE
    stub, stub_url = start_stub()
    proc, BASE = start_server()
    try:
        check(wait_health(), "服务已启动")
        print("\n[0] 模型没给可用报告时的错误分类（可重试 + 可诊断）")
        check_model_failures()
        with open(os.path.join(DATA_DIR, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"provider": "custom", "base_url": stub_url, "model": "stub-reviewer",
                       "api_key": "stub-key", "mode": "llm", "temperature": 0.2,
                       "max_tokens": 2000, "timeout": 60, "max_steps": 4,
                       "ais": [], "role_ais": {}, "part_ais": {}}, f)
        proc.terminate()
        proc.wait(timeout=10)
        proc, BASE = start_server(DATA_DIR)
        check(wait_health(), "重启后设置生效")

        spec = {
            "name": "AI 评审冒烟",
            "summary": "一个模块，验证评审节点读真实代码并交人工",
            "body": "用户登录",
            "modules": [{"id": "M1", "name": "登录", "goal": "实现用户名密码登录",
                         "priority": "P0",
                         "acceptance": ["密码错误返回 401", "登录成功写入会话"]}],
            "constraints": ["不引入第三方依赖"],
        }
        sid = (call("/api/specs", spec).get("spec") or {}).get("id")
        check(bool(sid), "规格已保存")
        plan = call("/api/specs/%s/plan" % sid, {"template": "default"})
        check(bool(plan.get("ok")), "规格已按模板编排")
        kinds = [str((t or {}).get("kind") or "") for t in (plan.get("tasks") or [])]
        check("review" in kinds, "任务清单里有一条 review 任务")

        # ---------- A. 打开 AI 评审：出报告 → 停人工 ----------
        print("\n[A] AI 评审：读真实代码 → 出结论 → 交人工")
        started = call("/api/run/start", {"speed": 8, "demo": False, "qa_mode": "pass",
                                          "review_policy": "off", "ai_review": "on"})
        check(bool(started.get("ok")), "按 ai_review=on 启动")
        check((call("/api/state").get("run") or {}).get("ai_review_policy") == "on",
              "运行快照记录 ai_review_policy=on")

        state = wait_for(lambda s: (
            any(n.get("status") == "WAITING_REVIEW" for n in review_nodes(s))
            or (s.get("run") or {}).get("status") in
            ("SUCCESS", "FAILED", "CANCELLED")))
        pending = [n for n in review_nodes(state) if n.get("status") == "WAITING_REVIEW"]
        check(bool(pending), "评审节点跑完停在 WAITING_REVIEW"
              + ("" if pending else "（运行=%s；节点=%s）" %
                 ((state.get("run") or {}).get("status"), describe_nodes(state))))
        if not pending:
            raise SystemExit(1)
        review = pending[0]
        run = state.get("run") or {}
        run_id = run.get("run_id") or ""
        check(run.get("status") in ("WAITING_HUMAN", "WAITING_REVIEW"),
              "运行整体停在人工审核等待态（%s）" % run.get("status"))

        report = review.get("ai_report") or {}
        check(bool(report), "节点带着 ai_report 进快照")
        check(report.get("verdict") in ("pass", "warn", "fail"),
              "结论是 pass/warn/fail 之一：%s" % report.get("verdict"))
        check(isinstance(report.get("score"), int), "分数是整数：%s" % report.get("score"))
        check(bool(report.get("findings")), "报告带了问题清单")
        located = [f for f in (report.get("findings") or [])
                   if f.get("file") and f.get("line")]
        check(bool(located), "问题定位到文件与行号")
        reviewed_paths = {str(f.get("path")) for f in
                          (report.get("reviewed") or {}).get("files") or []}
        check(bool(located) and located[0].get("file") in reviewed_paths,
              "AI 引用的问题文件与真实落盘路径对得上：%s"
              % (located[0].get("file") if located else ""))
        check(not any(f.get("unverified_file") for f in report.get("findings") or []),
              "没有编造出来的文件路径")
        check((report.get("ai") or {}).get("available") is True, "标注了 AI 已参与")
        check((report.get("ai") or {}).get("model") == "stub-reviewer", "记录了评审用的模型")
        check(report.get("merged") is (report.get("verdict") != "fail"),
              "merged 与结论一致（兼容 verify-v1 契约）")
        check(bool((report.get("reviewed") or {}).get("files")), "报告列出了被评审的文件")
        check((report.get("static") or {}).get("checked_files", 0) >= 1,
              "报告带了静态检查结果（读了 %s 个文件）"
              % (report.get("static") or {}).get("checked_files"))
        report_a = report

        print("    · 被评审文件：%s" % "、".join(
            str(f.get("path")) for f in (report.get("reviewed") or {}).get("files") or []))
        print("    · 结论摘要：%s" % (report.get("summary") or "")[:80])
        print("    · 阻断项：%s" % "；".join(report.get("blocking") or [])[:100])

        check(bool(REVIEW_CALLS), "假模型收到了评审请求")
        prompt = REVIEW_CALLS[-1] if REVIEW_CALLS else ""
        check(CODE_MARK in prompt, "评审 prompt 里就是落盘的真实代码")
        check("密码错误返回 401" in prompt, "评审 prompt 带了验收条款")
        check("不引入第三方依赖" in prompt, "评审 prompt 带了全局约束")

        ev = (call("/api/reviews/evidence", {"node_id": review["id"]}).get("evidence") or {})
        check(bool(ev.get("ai_review")), "证据接口返回 ai_review")
        reviewed = ev.get("reviewed_files") or []
        check(bool(reviewed) and all(f.get("exists") for f in reviewed),
              "证据接口能读到被评审文件的真实内容")
        check(any(CODE_MARK in (f.get("preview") or "") for f in reviewed),
              "被评审文件预览就是模型写下的代码")
        acc = ev.get("acceptance") or []
        check(any("401" in str(a.get("text")) for a in acc), "证据里带被评审任务的验收条款")
        check(all(a.get("status") in ("pass", "fail", "unknown") for a in acc),
              "验收对照只有 pass/fail/unknown 三态")

        # 通过 → 下游继续
        ok = call("/api/nodes/%s/review_approve" % review["id"],
                  {"comment": "看过 AI 结论，可接受"})
        check(bool(ok.get("ok")), "人工可以通过评审节点")
        state = wait_for(lambda s: (s.get("run") or {}).get("status") in
                         ("SUCCESS", "FAILED", "CANCELLED"))
        check((state.get("run") or {}).get("status") == "SUCCESS",
              "通过后运行继续跑完并成功")

        # ---------- B. 退回：默认回到被评审的实现节点 ----------
        print("\n[B] 人工退回：默认退回被评审的实现节点，意见带 AI 结论")
        call("/api/run/start", {"speed": 8, "demo": False, "qa_mode": "pass",
                                "review_policy": "off", "ai_review": "on"})
        state = wait_for(lambda s: any(n.get("status") == "WAITING_REVIEW"
                                       for n in review_nodes(s)))
        review = next((n for n in review_nodes(state)
                       if n.get("status") == "WAITING_REVIEW"), None)
        check(bool(review), "第二次运行又停在同一个评审关口")
        if not review:
            raise SystemExit(1)
        reviewed_ids = ((review.get("ai_report") or {}).get("reviewed") or {}).get("nodes") or []
        check(bool(reviewed_ids), "报告记录了被评审的节点")
        returned = call("/api/nodes/%s/review_return" % review["id"], {"reason": ""})
        check(bool(returned.get("ok")), "不指定目标也能退回（服务端挑默认目标）")
        state = call("/api/state")
        review_after = next(n for n in nodes(state) if n["id"] == review["id"])
        check(review_after.get("status") in ("PENDING", "READY", "RUNNING"),
              "评审节点回到待跑（旧结论作废）")
        check(not review_after.get("ai_report"), "旧评审报告已清掉，不会拿旧结论放行")
        targets = [n for n in nodes(state) if n["id"] in reviewed_ids]
        rework = [n for n in targets if (n.get("rework") or {}).get("note")]
        check(bool(rework), "退回意见写进了被评审节点的 rework")
        if rework:
            note = (rework[0].get("rework") or {}).get("note") or ""
            check("AI 评审" in note, "退回意见里带上了 AI 结论摘要：%s" % note[:60])
        hist = (review_after.get("review_history") or [])
        check(any((h.get("return_to") in reviewed_ids) for h in hist),
              "审核记录里的退回目标是被评审节点")
        call("/api/run/cancel", {})
        # 等上一次运行真正收尾再开下一轮：取消是异步的，紧跟着 start 偶尔会让新运行
        # 拿到旧引擎线程（表现为一直停在运行中，直到超时）。
        wait_for(lambda s: (s.get("run") or {}).get("status") in
                 ("CANCELLED", "SUCCESS", "FAILED"), timeout=30)

        # ---------- C. 关掉 AI 评审：行为回到原样 ----------
        print("\n[C] ai_review=off：不留报告、不额外拦人工")
        calls_before = len(REVIEW_CALLS)
        call("/api/run/start", {"speed": 8, "demo": False, "qa_mode": "pass",
                                "review_policy": "off", "ai_review": "off"})
        state = wait_for(lambda s: (s.get("run") or {}).get("status") in
                         ("SUCCESS", "FAILED", "CANCELLED"), timeout=120)
        check((state.get("run") or {}).get("status") == "SUCCESS",
              "关掉评审后整条流程直接跑完")
        if (state.get("run") or {}).get("status") != "SUCCESS":
            print("    · 运行状态：%s  节点：%s" % (
                (state.get("run") or {}).get("status"),
                "、".join("%s=%s" % (n.get("title") or n.get("id"), n.get("status"))
                         for n in nodes(state))))
        rn = [n for n in review_nodes(state) if n.get("status") == "SUCCESS"]
        check(bool(rn), "评审节点照常完成（走模拟产物）")
        check(not any(n.get("ai_report") for n in review_nodes(state)),
              "关掉后不再产生 ai_report")
        check(len(REVIEW_CALLS) == calls_before, "关掉后不再调用评审模型")
        check((state.get("run") or {}).get("ai_review_policy") == "off",
              "运行快照记录 ai_review_policy=off")

        # ---------- E. 模型返回空内容：可重试，重试耗尽转人工，绝不判通过 ----------
        print("\n[E] 模型返回空内容（max_tokens 被吃光）→ 重试 → 转人工")
        STUB_STATE["empty"] = True
        try:
            call("/api/run/start", {"speed": 8, "demo": False, "qa_mode": "pass",
                                    "review_policy": "off", "ai_review": "on"})
            state = wait_for(lambda s: any(
                n.get("kind") == "review" and n.get("status") == "WAITING_HUMAN"
                for n in (s.get("nodes") or [])), timeout=180)
            rn = next((n for n in (state.get("nodes") or [])
                       if n.get("kind") == "review"), {})
            check(rn.get("status") == "WAITING_HUMAN", "评审节点重试耗尽后转人工")
            check(len(rn.get("attempts") or []) >= 2,
                  "空回复按可重试处理（尝试 %d 次）" % len(rn.get("attempts") or []))
            check(not rn.get("ai_report"), "没有伪造评审报告")
            msg = str(rn.get("message") or "")
            check("AI 评审" in msg or "格式门" in msg,
                  "节点说明能看出是模型没给可用报告：%s" % msg[:60])
            codes = [str(a.get("error_code") or "") for a in (rn.get("attempts") or [])]
            check("E-FORMAT" in codes, "错误码是可重试的 E-FORMAT（%s）" % "、".join(set(codes)))
            check("E-AGENT" not in codes, "不再被误判成不可重试的 E-AGENT")
        finally:
            STUB_STATE["empty"] = False
        call("/api/run/reset", {})

        # ---------- F. 报告结构自检 ----------
        print("\n[D] 报告结构自检")
        check(set(report_a.keys()) >=
              {"ai", "blocking", "findings", "merged", "reviewed", "score",
               "static", "verdict"},
              "报告字段齐全（verdict/score/findings/reviewed/ai/blocking/merged）")
        check(all(str(f.get("id") or "").startswith("F") for f in
                  (report_a.get("findings") or [])), "问题清单带稳定编号（F1/F2…）")
        check(report_a.get("blocking") == [] or
              all(str(b).startswith("[") for b in report_a.get("blocking") or []),
              "阻断项是可读的一句话（带严重度前缀）")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            pass
        stub.shutdown()
        print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
        if FAIL:
            print("失败：\n- " + "\n- ".join(FAIL))
            raise SystemExit(1)


if __name__ == "__main__":
    main()
