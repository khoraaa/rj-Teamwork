#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""对运行中的原型做一次端到端冒烟测试（不依赖第三方库）。

用法: python tools/smoke_test.py [base_url] [--speed 4]

覆盖两段：
A. 顺利模式（qa_mode=pass）跑完整条链路，直到手动审批后成功；
B. 质量门模式（demo=true + qa_mode=auto，评分 72 < 80）必须在质量门处
   硬门终止：运行 FAILED、下游 CANCELLED、failure_reason 写清评分与阈值。
   默认模板的质量门阈值是 60，冒烟会把 N5 临时改成 80 再验证硬门。
"""
import json
import sys

try:  # Windows 控制台下打印 ✓/✗ 会撞 GBK，兜底成 replace 再输出
    import _console  # noqa: F401
except ImportError:
    pass
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8010"
SPEED = 4


def call(path, body=None, method=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method=method or ("POST" if data else "GET"))
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def state():
    return call("/api/state")


def run_to_end(qa_mode, demo, approve=True, timeout=120, workflow_id=None):
    call("/api/run/reset", {})
    if workflow_id:
        r = call("/api/workflows/%s/runs" % workflow_id,
                 {"speed": SPEED, "demo": demo, "qa_mode": qa_mode})
    else:
        r = call("/api/run/start", {"speed": SPEED, "demo": demo, "qa_mode": qa_mode})
    assert r["ok"], r
    seen, t0, approved = {}, time.time(), False
    while time.time() - t0 < timeout:
        s = state()
        for n in s["nodes"]:
            seen.setdefault(n["id"], set()).add(n["status"])
        run = s["run"]["status"]
        if run == "WAITING_HUMAN" and approve and not approved:
            waiting = [n for n in s["nodes"] if n["status"] == "WAITING_HUMAN"]
            print("   ⏸ 等待人工：", [(w["id"], w["name"]) for w in waiting])
            node = waiting[0]
            if node["type"] == "approval":
                print("   → 人工操作:", call("/api/nodes/%s/approval" % node["id"],
                                           {"decision": "approve"}))
            else:
                print("   → 人工操作:", call("/api/nodes/%s/retry" % node["id"], {}))
            approved = True
            continue
        if run in ("SUCCESS", "FAILED", "CANCELLED"):
            break
        time.sleep(0.25)
    s = state()
    print("=== 最终运行状态:", s["run"]["status"], " 用时 %.1fs" % s["run"]["elapsed"])
    for n in s["nodes"]:
        print("  %-4s %-10s %-14s attempts=%d retry=%d branch=%s" % (
            n["id"], n["status"], n["name"], len(n.get("attempts") or []),
            n.get("retry_count", 0), n.get("branch_taken")))
    print("=== 关键事件（后 12 条）===")
    for e in s["events"][-12:]:
        print("  [%6.2fs] %-22s %-4s %s" % (e["ts"], e["type"], e["node_id"] or "", e["message"]))
    return s, seen


def main():
    print("→ 冒烟 A：顺利模式（qa_mode=pass）")
    s, seen = run_to_end("pass", False)
    by = {n["id"]: n for n in s["nodes"]}
    ok = True

    def check(cond, msg):
        nonlocal ok
        print(("  ✓ " if cond else "  ✗ ") + msg)
        ok = ok and cond

    print("\n=== 断言 A：成功链路 ===")
    check(s["run"]["status"] == "SUCCESS", "运行最终成功")
    check(by["N5"]["branch_taken"] == "true", "顺利模式命中 TRUE 分支")
    check(by["N6"]["status"] == "SUCCESS", "命中分支 N6 正常执行")
    check(by["N7"]["status"] == "SKIPPED", "未命中的 N7 被标记 SKIPPED")
    check(by["N8"]["status"] == "SUCCESS", "汇聚节点 N8 在 any 策略下就绪")
    check(by["N9"]["status"] == "SUCCESS" and by["N9"]["output"], "N9 审批留痕")
    check(by["N10"]["status"] == "SUCCESS", "N10 交付完成")
    check(len(s["events"]) > 20, "事件流已记录（%d 条）" % len(s["events"]))

    print("\n→ 冒烟 B：质量门 72 分必须硬门终止（qa_mode=auto, demo=true）")
    editor = call("/api/editor")
    wf_id = editor["workflow_id"]
    definition = editor["draft"]["definition"]
    gate = next(n for n in definition["nodes"] if n["id"] == "N5")
    gate["expression"] = "qa_score >= 80"
    saved = call("/api/workflows/%s" % wf_id, {"definition": definition}, method="PUT")
    assert saved.get("ok"), saved
    s, seen = run_to_end("auto", True, approve=False, workflow_id=wf_id)
    by = {n["id"]: n for n in s["nodes"]}
    print("\n=== 断言 B：质量门失败即终止 ===")
    check(s["run"]["status"] == "FAILED", "运行最终失败")
    check(by["N5"]["status"] == "FAILED", "质量门节点标记 FAILED")
    check(by["N5"]["branch_taken"] == "false", "质量门命中 FALSE")
    check((by["N5"].get("output") or {}).get("result") is False, "判定结果为 false")
    reason = s["run"].get("failure_reason") or ""
    check("质量门" in reason and "72" in reason, "failure_reason 写清评分：" + reason[:80])
    check(by["N6"]["status"] == "CANCELLED" and by["N7"]["status"] == "CANCELLED",
          "false 分支不再执行，下游全部取消")
    check(by["N10"]["status"] == "CANCELLED", "交付节点被取消")

    print("\n结果:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
