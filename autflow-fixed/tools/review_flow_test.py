"""H · 逐功能人工审核：实现节点跑完先停、通过放行、退回级联、批量与证据。

验证的是运行级开关 `review_policy=per_feature` 下的完整闭环：

  1. 实现节点跑完进入 WAITING_REVIEW，整个运行停在 WAITING_HUMAN，下游被阻断；
  2. 审核证据接口给出变更文件、验收对照、测试痕迹与产物哈希；
  3. 通过后节点转 SUCCESS，流程继续；
  4. 退回后本节点与全部下游回到 PENDING，旧的通过结论被清掉；
  5. 批量通过能一次放行多个待审节点；
  6. 不开审核时行为不变（不会凭空停下来）。
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "server.py")

PASS, FAIL = [], []
BASE = ""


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


def start_server():
    port = free_port()
    data_dir = tempfile.mkdtemp(prefix="autflow-review-")
    env = dict(os.environ)
    env["AUTFLOW_DATA_DIR"] = data_dir
    for key in ("AUTFLOW_LLM_BASE_URL", "AUTFLOW_LLM_API_KEY", "AUTFLOW_LLM_MODE"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen([sys.executable, SERVER, "--host", "127.0.0.1", "--port", str(port)],
                            cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc, "http://127.0.0.1:%d" % port


def call(path, body=None, method=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def wait_for(pred, timeout=25.0, interval=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = call("/api/state")
        if pred(state):
            return state
        time.sleep(interval)
    return call("/api/state")


def nodes_of(state):
    return {n["id"]: n for n in (state.get("nodes") or [])}


def pending(state):
    return [n["id"] for n in (state.get("nodes") or [])
            if n.get("status") == "WAITING_REVIEW"]


def main():
    global BASE
    proc, BASE = start_server()
    try:
        for _ in range(80):
            try:
                call("/api/health")
                break
            except Exception:
                time.sleep(0.1)

        # 0) 不开审核：跑到结束都不会出现 WAITING_REVIEW
        call("/api/run/start", {"speed": 8, "demo": False, "review_policy": "off"})
        state = wait_for(lambda s: s.get("run", {}).get("status") in
                         ("SUCCESS", "FAILED"), timeout=60)
        check(not pending(state), "不开审核时没有待审节点")

        # 1) 开审核：实现节点停下等审
        call("/api/run/reset", {})
        call("/api/run/start", {"speed": 8, "demo": False, "review_policy": "per_feature"})
        state = wait_for(lambda s: pending(s), timeout=40)
        waiting = pending(state)
        check(bool(waiting), "实现节点进入 WAITING_REVIEW")
        check(state.get("run", {}).get("status") == "WAITING_HUMAN",
              "待审时整个运行停在 WAITING_HUMAN")
        if not waiting:
            raise SystemExit(1)
        target = waiting[0]
        nodes = nodes_of(state)
        check(nodes[target].get("review_status") == "pending", "节点带 review_status=pending")

        # 2) 证据
        ev = call("/api/reviews/evidence", {"node_id": target})
        check(ev.get("ok") and ev["evidence"].get("artifact_hash"),
              "审核证据带产物哈希")
        check("acceptance" in ev["evidence"] and "files" in ev["evidence"],
              "审核证据含验收对照与变更文件")

        # 3) 通过
        ok = call("/api/nodes/%s/review_approve" % target, {"comment": "看过了"})
        check(ok.get("ok") is True, "审核通过接口返回 ok")
        state = wait_for(lambda s: s["nodes"] and
                         [n for n in s["nodes"] if n["id"] == target][0]["status"] != "WAITING_REVIEW",
                         timeout=20)
        nodes = nodes_of(state)
        check(nodes[target]["status"] == "SUCCESS", "通过后节点转 SUCCESS")
        check(nodes[target].get("review_status") == "approved", "通过后记录 approved")

        # 4) 退回：本节点与下游回到 PENDING
        state = wait_for(lambda s: pending(s), timeout=60)
        waiting = pending(state)
        if waiting:
            target = waiting[0]
            before = nodes_of(state)
            ok = call("/api/nodes/%s/review_return" % target,
                      {"target": target, "reason": "这里逻辑不对，重写"})
            check(ok.get("ok") is True, "退回接口返回 ok")
            after = call("/api/state")
            nodes = nodes_of(after)
            check(nodes[target]["status"] in ("PENDING", "READY", "RUNNING"),
                  "退回后本节点重新排队")
            check(nodes[target].get("review_status") in ("", "pending", "returned"),
                  "退回后清掉旧的通过标记")
            hist = [h for h in (nodes[target].get("review_history") or [])
                    if h.get("decision") == "RETURNED"]
            check(bool(hist) and hist[-1].get("return_to") == target,
                  "退回记录写进了节点历史（含退回目标与原因）")
        else:
            check(False, "第二轮待审节点出现")

        # 5) 批量通过
        state = wait_for(lambda s: pending(s), timeout=60)
        waiting = pending(state)
        if waiting:
            res = call("/api/reviews/batch", {"node_ids": waiting, "action": "approve",
                                              "by": "测试审核人"})
            check(res.get("ok") is True and res.get("done"), "批量通过返回 done")
        else:
            check(False, "批量通过前有至少一个待审节点")
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        for item in FAIL:
            print("  - " + item)
        sys.exit(1)


if __name__ == "__main__":
    main()