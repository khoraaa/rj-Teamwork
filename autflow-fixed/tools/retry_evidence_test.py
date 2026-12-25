"""人工重试必须带失败现场，且不能拿到逐字相同的答案。

进程内驱动 Engine（不起整个工作流图），用本地假的 OpenAI 兼容端点验证：

  1. 重试的 prompt 里带上了上一轮的真实失败现场和人工本次要求；
  2. 换模型输出后重跑能拿到新代码（不再是“同一份 prompt 再发一次”）；
  3. 同一份代码被要求重写、输出仍逐字相同时，判定为 E-STALL 并升级人工；
  4. 工作区与模型配置都没变时，第 3 次重试直接被拒绝；
  5. 测试节点的失败现场（report 的失败用例 + 未覆盖验收）也会被摘出来；
  6. HTTP 层 /api/nodes/<id>/retry 能接收 feedback 字段（不是 501/404）。

运行：python -X utf8 tools/retry_evidence_test.py
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

PASS, FAIL = [], []
STATE = {"code": "", "prompts": []}

BAD = 'def handler() -> str:\n    """V1 bad"""\n    return "V1"\n    oops(\n'
GOOD = 'def handler() -> str:\n    """%s"""\n    return "%s"\n'


def check(cond, label):
    (PASS if cond else FAIL).append(label)
    print(("  ✓ " if cond else "  ✗ ") + label)
    return bool(cond)


class StubModel(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            body = {}
        texts = [str(m.get("content") or "") for m in (body.get("messages") or [])
                 if isinstance(m, dict)]
        STATE["prompts"].append("\n".join(texts))
        content = "```python\n%s```" % STATE["code"]
        payload = {"id": "stub",
                   "choices": [{"message": {"role": "assistant", "content": content},
                                "finish_reason": "stop"}],
                   "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
        data = json.dumps(payload).encode()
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


def free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def main():
    data_dir = tempfile.mkdtemp(prefix="autflow-retry-")
    stub, stub_url = start_stub()
    os.environ["AUTFLOW_DATA_DIR"] = data_dir
    for key in ("AUTFLOW_LLM_BASE_URL", "AUTFLOW_LLM_API_KEY", "AUTFLOW_LLM_MODE"):
        os.environ.pop(key, None)
    with open(os.path.join(data_dir, "settings.json"), "w", encoding="utf-8") as fh:
        json.dump({"provider": "custom", "base_url": stub_url, "model": "stub-model",
                   "api_key": "stub-key", "mode": "llm", "temperature": 0.2,
                   "max_tokens": 4000, "timeout": 60, "max_steps": 6,
                   "ais": [], "role_ais": {}, "part_ais": {}}, fh)
    sys.path.insert(0, ROOT)
    try:
        import server as S
    except Exception as exc:                     # noqa: BLE001
        print("导入 server.py 失败：%r" % (exc,))
        raise SystemExit(1)

    engine = S.Engine()
    run_id = "RUN-RETRYTEST-1"
    workspace = os.path.join(data_dir, "workspaces", run_id)
    os.makedirs(os.path.join(workspace, "src"), exist_ok=True)
    engine.run["run_id"] = run_id
    engine.run["workspace"] = workspace
    engine.run["status"] = "RUNNING"
    engine.run["review_policy"] = "per_feature"
    engine.run["elapsed"] = 0
    with open(os.path.join(workspace, "src", "login.py"), "w", encoding="utf-8") as fh:
        fh.write('def handler() -> str:\n    """old"""\n    return "old"\n')

    task = {"id": "T1", "title": "登录接口", "files": ["src/login.py"],
            "acceptance": ["密码错误返回 401"], "steps": [], "module": ""}
    node = {"id": "N7", "name": "实现 登录接口", "kind": "implementation",
            "type": "agent", "status": "FAILED", "task_id": "T1", "task": task,
            "files": [], "logs": [], "attempts": [], "gate": {}, "output": None,
            "message": "编译门未通过", "retry_count": 0}
    engine.run["nodes"]["N7"] = node
    engine.run["edges"] = []
    engine._set_status(node, "FAILED", "编译门未通过：语法错误")
    node["gate"] = {"compile": "fail"}
    node["attempts"] = [{"error_code": "E-COMPILE", "error": "语法错误：unexpected EOF"}]
    node["logs"] = ["✗ 子步骤 1 编译门未通过：语法错误：unexpected EOF"]

    def run_node(round_no, kind):
        ctx = {"node": S._clone(node), "task": task, "workspace": workspace,
               "ai_id": None, "rework": {"round": round_no, "kind": kind,
                                         "note": "请修复语法错误"},
               "rework_context": node.get("rework_context") or ""}
        return engine._run_codegen(ctx)

    # 1) 人工重试：证据进 prompt
    STATE["code"] = BAD
    STATE["prompts"] = []
    ok, message = engine.retry_node("N7", "请返回一个合法函数，不要留语法错误")
    check(bool(ok), "带反馈的人工重试被接受：%s" % message)
    check((node.get("rework") or {}).get("kind") == "manual_retry",
          "重试标记为 manual_retry，并记下真实轮次 %s"
          % (node.get("rework") or {}).get("round"))
    evidence = str(node.get("rework_context") or "")
    check("请返回一个合法函数" in evidence, "失败现场里带上了人工本次要求")
    check("编译门" in evidence or "失败结论" in evidence, "失败现场里带上了上一轮结论")

    result = run_node(2, "manual_retry")
    joined = "\n".join(STATE["prompts"])
    check(bool(STATE["prompts"]), "重跑确实调用了模型")
    check("请返回一个合法函数" in joined, "prompt 里有本次人工要求")
    check("失败结论" in joined or "未通过的门" in joined, "prompt 里有上一轮失败证据")
    check(not result.ok, "坏代码仍然失败（门禁没有放水）")

    # 2) 换模型输出后重跑拿到新代码
    STATE["code"] = GOOD % ("V2 good", "V2")
    STATE["prompts"] = []
    result = run_node(3, "manual_retry")
    disk = os.path.join(workspace, "src", "login.py")
    text = open(disk, encoding="utf-8").read() if os.path.isfile(disk) else ""
    check(result.ok, "换成合法代码后重跑成功")
    check("V2" in text, "工作区已写入 V2（不再是旧代码）")

    # 3) 同一份代码再跑一次：逐字相同 → 整文件重写仍相同 → E-STALL
    STATE["code"] = GOOD % ("V2 good", "V2")
    STATE["prompts"] = []
    result = run_node(4, "review_return")
    error = getattr(result, "error", None) or {}
    code = str((error.get("code") if isinstance(error, dict) else "") or "")
    check(code == "E-STALL", "逐字相同的重跑被判 E-STALL：%s / %s"
          % (code or "-", str(getattr(result, "error", ""))[:80]))
    check(any("完整源码" in p or "整个文件" in p for p in STATE["prompts"]),
          "检测到重复时先尝试了整文件重写")
    check(any("不要重复同样的写法" in p for p in STATE["prompts"]),
          "整文件重写时明确要求换实现思路")

    # 4) 没有变化的重试被拒绝（工作区和模型配置都没变）
    node4 = engine.run["nodes"]["N7"]
    for key in ("retry_signature", "retry_unchanged"):
        node4.pop(key, None)
    results = []
    for _ in range(3):
        node4["status"] = "FAILED"
        results.append(engine.retry_node("N7", ""))
    refused = [msg for ok, msg in results if not ok]
    check(bool(refused), "无变化的重试最终被拒绝：%s" % (len(results) - len(refused),))
    check(any("没有任何文件变化" in msg for msg in refused),
          "拒绝理由说明是“没有任何文件变化”：%s" % (refused or results))

    # 4b) 人工挂起的节点即使带着历史累计的“无变化”计数，也必须能人工重试
    node4["status"] = "WAITING_HUMAN"
    node4["retry_unchanged"] = 14
    ok, message = engine.retry_node("N7", "")
    check(bool(ok), "WAITING_HUMAN 节点可人工重试：%s" % message)
    check(node4.get("retry_unchanged") == 0,
          "人工介入后无变化计数归零：%s" % node4.get("retry_unchanged"))

    # 5) 签名对“改文件 / 换模型”敏感
    node["status"] = "FAILED"
    sig_before = engine._workspace_signature(node)
    check(sig_before == engine._workspace_signature(node), "签名稳定")
    with open(disk, "w", encoding="utf-8") as fh:
        fh.write('def handler() -> str:\n    """changed"""\n    return "changed"\n')
    check(engine._workspace_signature(node) != sig_before, "改文件后签名变化")
    sig_after = engine._workspace_signature(node)
    old_model = S.SETTINGS.data.get("model")
    S.SETTINGS.data["model"] = "another-model"
    check(engine._workspace_signature(node) != sig_after, "换模型后签名变化")
    S.SETTINGS.data["model"] = old_model

    # 6) 测试节点：report 里的失败用例与未覆盖验收进证据
    report_path = os.path.join(data_dir, "test_report.json")
    with open(report_path, "w", encoding="utf-8") as fh:
        json.dump({"summary": {"passed": 3, "failed": 2, "skipped": 0,
                               "collect_errors": 0},
                   "cases": [], "coverage": [],
                   "uncovered_acceptance": ["AC-2 密码错误返回 401"],
                   "output_tail": "FAILED tests/test_login.py::test_bad_password\n"
                                  "E   AssertionError: 200 != 401\n"
                                  "1 failed, 3 passed"}, fh)
    verify = {"id": "N8", "kind": "verification", "status": "FAILED",
              "message": "测试未通过", "test_report_path": report_path,
              "output": {"summary": {"failed": 2}},
              "logs": ["✗ 测试失败：test_bad_password"]}
    evidence = engine._retry_evidence(verify, "")
    check("AC-2" in evidence, "测试证据里有未覆盖的验收")
    check("test_bad_password" in evidence, "测试证据里有失败用例现场")
    # 测试节点实测结果里 failed 是失败计数（int），不能按用例列表去切片；
    # 否则人工点“重试该节点”会 500，界面只显示 Failed to fetch（RUN-20261217-5616 N17）。
    verify_count = dict(verify)
    verify_count["output"] = {"artifact": "test-v1", "passed": 40,
                              "failed": 1, "total": 41,
                              "summary": "测试未通过", "error_code": "FAILED_TEST"}
    evidence2 = engine._retry_evidence(verify_count, "")
    check("测试未通过" in evidence2, "failed 为整数时仍能生成重试证据")
    check("test_bad_password" in evidence2, "failed 为整数时仍带报告失败现场")

    # 6b) 流程性错误（如“返工没有修改任何目标文件”）不能覆盖原始测试失败现场
    retry_impl = {
        "kind": "implementation", "status": "WAITING_HUMAN",
        "message": "不可重试错误，转人工处理",
        "output": {"files": ["src/m6/view.js", "src/m6/style.css"],
                   "required_files": ["src/m6/view.js", "src/m6/style.css"]},
        "logs": ["✗ 执行器 未通过：返工没有修改任何目标文件，不能报告修复成功"],
        "rework_context": "AssertionError: assert 404 == 200\nE   GET / expected 200",
        "rework_history": [
            {"context": "AssertionError: assert 404 == 200\nE   GET / expected 200"}],
    }
    evidence3 = engine._retry_evidence(retry_impl, "继续修复")
    check("assert 404 == 200" in evidence3,
          "流程性错误不会覆盖原始测试失败现场")
    check("继续修复" in evidence3, "保留原始现场时仍带上人工要求")
    # 6b-2) 失败现场很长时，人工要求不能被 4000 字截断整段丢掉
    huge_impl = dict(retry_impl)
    huge_impl["message"] = "无法归因的测试失败：" + ("现场" * 1500)
    huge_impl["output"] = {"artifact": "test-v1", "passed": 0, "failed": 1,
                           "summary": "测试失败：" + ("输出" * 1500)}
    huge_impl.pop("rework_context", None)
    huge_impl.pop("rework_history", None)
    evidence4 = engine._retry_evidence(huge_impl, "把第 305 行的条件改成无条件检查")
    check(evidence4.startswith("人工本次要求"),
          "长失败现场下人工要求仍排在证据最前面")
    check("第 305 行的条件改成无条件检查" in evidence4,
          "长失败现场不会把人工要求截断掉")

    # 6c) 人工明确要求“回到编码环节”时，必须退回编码节点，而不是在测试节点上原样重跑
    rb = S.Engine()
    rb.run["run_id"] = "RUN-ROLLBACKTEST-1"
    rb.run["workspace"] = workspace
    rb.run["status"] = "WAITING_HUMAN"
    rb.run["elapsed"] = 10
    rb._ensure_loop = lambda: None
    impl = {"id": "N21", "name": "功能实现", "kind": "implementation",
            "type": "agent", "status": "SUCCESS", "task_id": "T9",
            "task": {"id": "T9", "files": ["src/login.py"]},
            "logs": [], "attempts": [{"attempt": 1}], "gate": {},
            "output": {"summary": "v1"}}
    test_node = {"id": "N22", "name": "单元测试与回归", "kind": "verification",
                 "type": "agent", "status": "WAITING_HUMAN", "task_id": "T10",
                 "rollback_to": "N21", "message": "冻结测试失败：TypeError",
                 "test_phase": "approved", "test_report_path": "",
                 "task": {"id": "T10", "files": ["tests/test_x.py"]},
                 "logs": ["✗ 测试失败：test_x"], "attempts": [{"error_code": "FAILED_TEST"}],
                 "gate": {}, "output": {},
                 "rework": {"note": "回退到编码环节重试", "round": 3}}
    review = {"id": "N23", "name": "代码评审", "kind": "review",
              "type": "agent", "status": "WAITING_REVIEW", "task_id": "T11",
              "task": {"id": "T11", "files": []},
              "logs": [], "attempts": [], "gate": {}, "output": {}}
    rb.run["nodes"] = {"N21": impl, "N22": test_node, "N23": review}
    rb.run["edges"] = [
        {"source": "N21", "target": "N22", "active": True},
        {"source": "N22", "target": "N23", "active": True},
    ]
    ok, message = rb.retry_node("N22", "回退到编码环节重试")
    check(bool(ok), "人工要求回到编码环节被接受：%s" % message)
    check(impl.get("status") == "READY",
          "回退目标是编码节点并进入 READY（不是只重跑测试节点）：%s" % impl.get("status"))
    check(test_node.get("status") == "PENDING" and review.get("status") == "PENDING",
          "测试节点与下游评审一起重置：%s / %s"
          % (test_node.get("status"), review.get("status")))
    check((impl.get("rework") or {}).get("kind") == "manual_rollback",
          "编码节点记录了人工回退轮次：%s" % (impl.get("rework") or {}).get("round"))
    check("回退到编码环节重试" in str(impl.get("rework_context") or ""),
          "编码节点拿到了人工要求与原始失败现场")
    check(test_node.get("test_phase") == "generate",
          "测试节点重置为重新生成测试阶段：%s" % test_node.get("test_phase"))

    # 7) HTTP 层：/api/nodes/<id>/retry 接收 feedback（不再 501/404）
    port = free_port()
    env = dict(os.environ)
    env["AUTFLOW_DATA_DIR"] = data_dir
    env["PYTHONIOENCODING"] = "utf-8"
    httpd = subprocess.Popen([sys.executable, os.path.join(ROOT, "server.py"),
                              "--host", "127.0.0.1", "--port", str(port)],
                             cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + "/api/health", timeout=5)
                break
            except Exception:
                time.sleep(0.1)
        state = json.loads(urllib.request.urlopen(base + "/api/state", timeout=10).read())
        first = (state.get("nodes") or [{}])[0].get("id") or "N1"
        req = urllib.request.Request(
            base + "/api/nodes/%s/retry" % first,
            data=json.dumps({"feedback": "http 冒烟"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            body = json.loads(urllib.request.urlopen(req, timeout=20).read())
        except urllib.error.HTTPError as exc:
            body = json.loads(exc.read().decode("utf-8", "replace"))
        check(isinstance(body, dict) and "message" in body,
              "HTTP retry 接口返回结构化结果（不是 501）：%s" % str(body)[:80])
    finally:
        try:
            httpd.terminate()
            httpd.wait(timeout=10)
        except Exception:
            pass

    try:
        stub.shutdown()
        shutil.rmtree(data_dir, ignore_errors=True)
    except Exception:
        pass
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败：\n- " + "\n- ".join(FAIL))
        raise SystemExit(1)


if __name__ == "__main__":
    main()
