"""代码在执行时生成并落盘：审核/查看只读这份文件。

用一个本地假的 OpenAI 兼容端点，验证：

  1. 配了模型后，实现节点执行时就把代码写进 data/workspaces/<run_id>/；
  2. /api/tasks/preview-code 返回的就是这份落盘文件（source=workspace），不再调用模型；
  3. 审核证据里的文件是 exists=true，带真实内容；
  4. 没有一次性预览、没有占位骨架。
"""
import json
import os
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

PASS, FAIL = [], []
BASE = ""
DATA_DIR = ""
MARK = "GENERATED_BY_MODEL"


def check(cond, label):
    (PASS if cond else FAIL).append(label)
    print(("  ✓ " if cond else "  ✗ ") + label)
    return bool(cond)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class StubModel(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = {
            "id": "stub",
            "choices": [{
                "message": {"role": "assistant",
                            "content": "```python\ndef handler() -> str:\n"
                                       "    \"\"\"%s\"\"\"\n"
                                       "    return \"ok\"\n```" % MARK},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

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
        DATA_DIR = tempfile.mkdtemp(prefix="autflow-codegen-")
    env = dict(os.environ)
    env["AUTFLOW_DATA_DIR"] = DATA_DIR
    for key in ("AUTFLOW_LLM_BASE_URL", "AUTFLOW_LLM_API_KEY", "AUTFLOW_LLM_MODE"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, SERVER, "--host", "127.0.0.1", "--port", str(port)],
                            cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc, "http://127.0.0.1:%d" % port


def call(path, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_for(pred, timeout=60.0, interval=0.2):
    deadline = time.time() + timeout
    state = {}
    while time.time() < deadline:
        state = call("/api/state")
        if pred(state):
            return state
        for n in (state.get("nodes") or []):
            if n.get("type") == "approval" and n.get("status") == "WAITING_HUMAN":
                try:
                    call("/api/nodes/%s/approval" % n["id"],
                         {"action": "approve", "comment": "自动通过"}, timeout=10)
                except Exception:
                    pass
        time.sleep(interval)
    return state


def pending(state):
    return [n for n in (state.get("nodes") or []) if n.get("status") == "WAITING_REVIEW"]


def main():
    global BASE
    stub, stub_url = start_stub()
    proc, BASE = start_server()
    try:
        for _ in range(80):
            try:
                call("/api/health")
                break
            except Exception:
                time.sleep(0.1)

        with open(os.path.join(DATA_DIR, "settings.json"), "w", encoding="utf-8") as f:
            json.dump({"provider": "custom", "base_url": stub_url, "model": "stub-model",
                       "api_key": "stub-key", "mode": "llm", "temperature": 0.2,
                       "max_tokens": 2000, "timeout": 30, "max_steps": 4,
                       "ais": [], "role_ais": {}, "part_ais": {}}, f)

        # 重启一次，让设置生效
        proc.terminate()
        proc.wait(timeout=10)
        proc, BASE = start_server(DATA_DIR)
        for _ in range(80):
            try:
                call("/api/health")
                break
            except Exception:
                time.sleep(0.1)

        spec = {
            "name": "落盘冒烟",
            "summary": "一个模块，验证代码在执行时生成",
            "body": "用户登录",
            "modules": [{"id": "M1", "name": "登录", "goal": "实现登录接口",
                         "priority": "P0", "acceptance": ["密码错误返回 401"]}],
            "constraints": [],
        }
        sid = (call("/api/specs", spec).get("spec") or {}).get("id")
        check(bool(sid), "规格已保存")
        check(bool(call("/api/specs/%s/plan" % sid, {"template": "lean"}).get("ok")),
              "规格已编排")
        call("/api/run/start", {"speed": 8, "demo": False, "review_policy": "per_feature"})
        state = wait_for(lambda s: pending(s), timeout=90,
                         interval=0.5)
        waiting = pending(state)
        check(bool(waiting), "实现节点停在待审")
        if not waiting:
            raise SystemExit(1)
        run_id = (state.get("run") or {}).get("run_id") or ""
        node = waiting[0]
        files = node.get("files") or []
        check(bool(files), "节点登记了落盘文件")
        check(all(f.get("exists") for f in files), "文件都真实存在（没有占位骨架）")
        rel = (files[0] or {}).get("path") if files else ""
        disk = os.path.join(DATA_DIR, "workspaces", run_id, *str(rel).split("/"))
        check(os.path.isfile(disk), "工作区里确有该文件：%s" % rel)
        text = open(disk, encoding="utf-8").read() if os.path.isfile(disk) else ""
        check(MARK in text, "文件内容是模型生成的代码")

        preview = call("/api/tasks/preview-code", {
            "run_id": run_id, "task_id": node.get("task_id"), "step_index": 0,
            "whole": 1})
        check(preview.get("ok") and preview.get("source") == "workspace",
              "查看代码读的是落盘文件（source=workspace）")
        check(MARK in (preview.get("code") or ""), "预览内容就是落盘内容")

        ev = call("/api/reviews/evidence", {"node_id": node["id"]})
        ev_files = (ev.get("evidence") or {}).get("files") or []
        check(bool(ev_files) and all(f.get("exists") for f in ev_files),
              "审核证据里的文件存在")
        check(any(MARK in (f.get("preview") or "") for f in ev_files),
              "审核证据带真实代码全文")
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
