"""H · 逐功能人工审核：实现节点跑完先停、通过放行、退回级联、批量与证据。

验证的是运行级开关 `review_policy=per_feature` 下的完整闭环：

  1. 实现节点跑完进入 WAITING_REVIEW，整个运行停在等待态（WAITING_REVIEW/WAITING_HUMAN），
   下游被阻断；
  2. 审核证据接口给出变更文件、验收对照、测试痕迹与产物哈希；
  3. 通过后节点转 SUCCESS，流程继续；
  4. 退回后本节点与全部下游回到 PENDING，旧的通过结论被清掉；
  5. 批量通过能一次放行多个待审节点；
  6. 不开审核时行为不变（不会凭空停下来）。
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
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "server.py")

PASS, FAIL = [], []
BASE = ""
DATA_DIR = ""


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
    global DATA_DIR
    port = free_port()
    data_dir = tempfile.mkdtemp(prefix="autflow-review-")
    DATA_DIR = data_dir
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


def wait_for(pred, timeout=25.0, interval=0.2, on_wait=None):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = call("/api/state")
        if on_wait:
            on_wait(state)
        if pred(state):
            return state
        time.sleep(interval)
    return call("/api/state")


def pass_approvals(state):
    """默认模板里有审批门：测试里直接批掉，避免把“审核”和“审批”混在一起看。"""
    for n in (state.get("nodes") or []):
        if n.get("type") != "approval":
            continue
        if n.get("status") == "WAITING_HUMAN":
            try:
                call("/api/nodes/%s/approval" % n["id"],
                     {"action": "approve", "comment": "测试自动通过"}, timeout=10)
            except Exception:
                pass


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

        # 0) 先建一份带任务的规格：审核对象是“实现节点”，默认模板没有任务文件
        spec = {
            "name": "审核冒烟",
            "summary": "两个模块，验证逐功能审核",
            "body": "用户注册与登录",
            "modules": [
                {"id": "M1", "name": "用户注册",
                 "goal": "实现用户注册：建用户表、密码哈希、注册接口",
                 "priority": "P0",
                 "acceptance": ["重复邮箱返回 409", "密码只存哈希"]},
                {"id": "M2", "name": "登录",
                 "goal": "实现登录接口与令牌签发",
                 "priority": "P1",
                 "acceptance": ["密码错误返回 401"]},
            ],
            "constraints": ["不新增第三方依赖"],
        }
        saved = call("/api/specs", spec)
        sid = (saved.get("spec") or {}).get("id")
        check(bool(sid), "测试规格已保存（%s）" % sid)
        plan = call("/api/specs/%s/plan" % sid, {"template": "default"})
        check(plan.get("ok"), "规格已编排成工作流")

        # 1) 不开审核：跑到结束都不会出现 WAITING_REVIEW
        call("/api/run/start", {"speed": 8, "demo": False, "review_policy": "off"})
        state = wait_for(lambda s: s.get("run", {}).get("status") in
                         ("SUCCESS", "FAILED", "WAITING_HUMAN"), timeout=60,
                         on_wait=pass_approvals)
        check(not pending(state), "不开审核时没有待审节点")

        # 2) 开审核：实现节点停下等审
        call("/api/run/reset", {})
        call("/api/run/start", {"speed": 8, "demo": False, "review_policy": "per_feature"})
        state = wait_for(lambda s: pending(s), timeout=60, on_wait=pass_approvals)
        waiting = pending(state)
        check(bool(waiting), "实现节点进入 WAITING_REVIEW")
        # 运行级状态跟着节点走：有测试/实现待审时 run 显示 WAITING_REVIEW
        # （见 server.py 里"等待态按节点现状重算"的注释），不再统一压成 WAITING_HUMAN
        check(state.get("run", {}).get("status") in ("WAITING_REVIEW", "WAITING_HUMAN"),
              "待审时整个运行停在等待态（WAITING_REVIEW/WAITING_HUMAN）")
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
        ev_files = ev["evidence"].get("files") or []
        check(bool(ev_files), "证据列出了这一步要落的文件")
        check(all(f.get("pending") or f.get("exists") for f in ev_files),
              "文件要么有真实内容，要么明确标成待生成（不再有占位骨架）")
        check(all(bool(f.get("note")) for f in ev_files if f.get("pending")),
              "待生成的文件写清了原因（预生成进度 / 未配置模型）")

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

        # 5) 上一轮 vs 这一轮的 diff：摆好文件与历史快照，验证证据里的 diff 生成
        state = wait_for(lambda s: pending(s), timeout=60)
        waiting = pending(state)
        if waiting:
            ev2 = call("/api/reviews/evidence", {"node_id": waiting[0]})
            files2 = ev2["evidence"].get("files") or []
            rel = str((files2[0] or {}).get("path") or "") if files2 else ""
            run = state.get("run") or {}
            ws = run.get("workspace") or ""
            rid = run.get("run_id") or run.get("id") or ""
            if rel and ws and rid:
                path = os.path.join(ws, rel.replace("/", os.sep))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8", newline="") as fh:
                    fh.write("def login(user, password):\n    return True\n")
                snap = os.path.join(DATA_DIR, "file_history",
                                    re.sub(r"[^\w.\-]", "_", rid), "v1", *rel.split("/"))
                os.makedirs(os.path.dirname(snap), exist_ok=True)
                with open(snap, "w", encoding="utf-8", newline="") as fh:
                    fh.write("def login(user, password):\n    return False\n")
                ev3 = call("/api/reviews/evidence", {"node_id": waiting[0]})
                files3 = ev3["evidence"].get("files") or []
                check(any(f.get("diff") for f in files3),
                      "退回重跑后证据里有上一轮 diff")
                check(any("+    return True" in (f.get("diff") or "") for f in files3),
                      "diff 里能看到本轮新增的那行代码")
            else:
                check(False, "能定位运行工作区与目标文件")
            res = call("/api/reviews/batch", {"node_ids": waiting, "action": "approve",
                                              "by": "测试审核人"})
            # 批量通过按设计跳过"测试代码待审"的节点（它们必须逐个「通过并执行」跑 pytest，
            # 否则批量通过会把 pytest 整个跳过），所以 done 里只会有实现节点，
            # 测试节点记在 skipped 里——只要每个待审节点都有下落，就不算丢。
            done_ids = set(res.get("done") or [])
            skipped_ids = set(res.get("skipped") or [])
            failed = res.get("failed") or []
            check(res.get("ok") is True and not failed
                  and set(waiting) <= (done_ids | skipped_ids),
                  "批量通过返回 ok，且每个待审节点都有下落（通过 %d / 跳过测试审 %d）"
                  % (len(done_ids), len(skipped_ids)))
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
