#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""关键审核关口验收：到点暂停、下游不执行、通过继续、退回指定节点重跑。"""
import copy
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
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SERVER = os.path.join(ROOT, "server.py")
BASE = ""
PASS, FAIL = [], []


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


def start_server():
    port = free_port()
    data_dir = tempfile.mkdtemp(prefix="autflow-approval-")
    env = dict(os.environ)
    env["AUTFLOW_DATA_DIR"] = data_dir
    for key in ("AUTFLOW_LLM_BASE_URL", "AUTFLOW_LLM_API_KEY", "AUTFLOW_LLM_MODE"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.Popen(
        [sys.executable, SERVER, "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc, "http://127.0.0.1:%d" % port


def call(path, body=None, method=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json"},
        method=method or ("POST" if data is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"ok": False, "message": raw}
        return exc.code, payload


def state():
    return call("/api/state")[1]


def by_id(snapshot):
    return {node["id"]: node for node in snapshot.get("nodes", [])}


def wait_until(pred, timeout=40, tick=0.15):
    end = time.time() + timeout
    snap = state()
    while time.time() < end:
        snap = state()
        if pred(snap):
            return snap
        time.sleep(tick)
    return snap


def wait_health(timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(BASE + "/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def generate(requirement, template="default"):
    code, result = call("/api/workflows/generate",
                        {"requirement": requirement, "template": template})
    check(code == 200 and result.get("ok"),
          "%s 模板生成成功" % template)
    return result.get("draft", {}).get("definition", {})


def approval_names(definition):
    return [n.get("name") for n in definition.get("nodes", [])
            if n.get("type") == "approval"]


def main():
    global BASE
    proc, BASE = start_server()
    try:
        check(wait_health(), "隔离测试服务已启动")
        requirement = "做一个登录与订单管理后台，包含测试、评审和交付上线"

        print("\n[1] 三套模板都有需求确认、技术方案评审、测试结果审核和交付审核")
        definitions = {}
        for template in ("default", "lean", "enterprise"):
            definition = generate(requirement, template)
            definitions[template] = definition
            names = approval_names(definition)
            check("需求与任务确认" in names, "%s 含需求与任务确认" % template)
            check("技术方案评审" in names, "%s 含技术方案评审" % template)
            check("测试结果审核" in names, "%s 含测试结果审核" % template)
            check("交付审核" in names, "%s 含交付审核" % template)
            approvals = [n for n in definition.get("nodes", []) if n.get("type") == "approval"]
            common = [n for n in approvals if n.get("name") in
                      ("需求与任务确认", "技术方案评审", "测试结果审核", "交付审核")]
            check(all(n.get("return_to") for n in common),
                  "%s 的通用审核都配置了 return_to" % template)
            check(all(n.get("review_items") for n in common),
                  "%s 的通用审核节点带有明确审核事项" % template)
            design = next((n for n in definition.get("nodes", [])
                           if n.get("role") == "architect"), None)
            technical = next((n for n in approvals
                              if n.get("name") == "技术方案评审"), None)
            check(bool(design and technical and technical.get("return_to") == design.get("id")
                       and design.get("id") in (technical.get("deps") or [])),
                  "%s 技术方案评审紧随设计节点并退回该节点" % template)
            check(len((technical or {}).get("review_items") or []) >= 4,
                  "%s 技术方案评审检查架构、接口、技术路线和风险" % template)
            test_review = next((n for n in approvals
                                if n.get("name") == "测试结果审核"), None)
            test_node = next((n for n in definition.get("nodes", [])
                              if n.get("name") == "集成测试执行与结果汇总"), None)
            check(bool(test_review and test_node
                       and test_node.get("out_schema") == "test-v1"
                       and test_node["id"] in (test_review.get("deps") or [])
                       and test_review.get("return_to") == test_node["id"]),
                  "%s 审核直接使用可重跑的 test-v1 测试节点产物" % template)
            check(len((test_review or {}).get("review_items") or []) >= 4,
                  "%s 测试结果审核覆盖执行状态、失败证据和验收映射" % template)
            if template == "enterprise":
                compliance = next(n for n in approvals if n.get("name") == "合规负责人审批")
                check(bool(compliance.get("review_items")),
                      "企业模板合规审批带有专属审核事项")
            code, valid = call("/api/validate", {"workflow": definition})
            check(code == 200 and valid.get("valid"),
                  "%s 模板审核链路通过 DAG 校验" % template)

        print("\n[2] 非法退回目标被校验器拒绝")
        bad = copy.deepcopy(definitions["default"])
        first = next(n for n in bad["nodes"] if n.get("name") == "需求与任务确认")
        first["return_to"] = first["id"]
        _, invalid = call("/api/validate", {"workflow": bad})
        check(not invalid.get("valid"), "审核退回自身被拒绝")
        check(any(e.get("code") == "E-APPROVAL-RETURN"
                  for e in invalid.get("errors", [])),
              "错误码为 E-APPROVAL-RETURN")

        print("\n[3] 任务确认暂停，下游没有执行")
        definition = generate(requirement, "default")
        start = call("/api/run/start",
                     {"speed": 8, "demo": False, "qa_mode": "pass"})[1]
        check(start.get("ok"), "生成的工作流启动成功")
        snap = wait_until(lambda s: s.get("run", {}).get("status") == "WAITING_HUMAN")
        nodes = by_id(snap)
        waiting = [n for n in snap.get("nodes", [])
                   if n.get("status") == "WAITING_HUMAN" and n.get("type") == "approval"]
        check(len(waiting) == 1, "停在第一个审核节点")
        first = waiting[0]
        pm_id = first.get("return_to")
        check(first.get("name") == "需求与任务确认",
              "第一个审核是需求与任务确认（实际 %s）" % first.get("name"))
        check(pm_id in nodes, "return_to 指向真实节点 %s" % pm_id)
        check(nodes[pm_id].get("role") == "pm", "退回目标是任务拆解 PM 节点")
        downstream_active = [
            n["id"] for n in snap.get("nodes", [])
            if n["id"] not in (first["id"], pm_id)
            and n.get("status") in ("READY", "RUNNING", "SUCCESS")
            and n.get("type") != "start"
        ]
        check(not downstream_active,
              "审核期间下游不执行（异常活动：%s）" % (downstream_active[:4] or "无"))
        pm_attempts = len(nodes[pm_id].get("attempts") or [])
        start_attempts = len(nodes["N1"].get("attempts") or [])

        print("\n[4] 退回修改：回到指定节点，无关上游不重跑")
        code, rejected = call(
            "/api/nodes/%s/approval" % first["id"],
            {"decision": "reject", "comment": "验收标准不完整，补充分页和权限边界"})
        check(code == 200 and rejected.get("ok"), "退回修改请求成功")
        again = wait_until(
            lambda s: any(n.get("id") == first["id"]
                          and n.get("status") == "WAITING_HUMAN"
                          for n in s.get("nodes", [])),
            timeout=30)
        again_nodes = by_id(again)
        check(len(again_nodes[pm_id].get("attempts") or []) > pm_attempts,
              "指定 PM 节点重新执行（%d → %d）"
              % (pm_attempts, len(again_nodes[pm_id].get("attempts") or [])))
        check(len(again_nodes["N1"].get("attempts") or []) == start_attempts,
              "已成功的起始节点没有重复执行")
        check(again_nodes[first["id"]].get("status") == "WAITING_HUMAN",
              "退回重跑后再次等待人工审核")
        check(again_nodes[first["id"]].get("return_count") == 1,
              "审核节点记录已退回 1 轮")

        print("\n[5] 需求审核后依次暂停于技术方案评审、测试结果审核和交付审核")
        code, approved = call(
            "/api/nodes/%s/approval" % first["id"],
            {"decision": "approve", "comment": "范围与验收标准确认"})
        check(code == 200 and approved.get("ok"), "任务确认审核通过")
        second = wait_until(
            lambda s: any(n.get("status") == "WAITING_HUMAN"
                          and n.get("type") == "approval"
                          and n.get("id") != first["id"]
                          for n in s.get("nodes", [])),
            timeout=60)
        second_wait = [n for n in second.get("nodes", [])
                       if n.get("status") == "WAITING_HUMAN"
                       and n.get("type") == "approval"
                       and n.get("id") != first["id"]]
        check(len(second_wait) == 1, "走到第二个审核节点")
        technical = second_wait[0] if second_wait else {}
        check(technical.get("name") == "技术方案评审",
              "第二个审核是技术方案评审（实际 %s）" % technical.get("name"))
        technical_nodes = by_id(second)
        design_id = technical.get("return_to")
        check(design_id in technical_nodes
              and technical_nodes[design_id].get("role") == "architect",
              "技术方案评审退回架构设计节点")
        check(technical_nodes.get(design_id, {}).get("status") == "SUCCESS",
              "技术方案评审前架构设计已完成")
        coding_active = [n["id"] for n in second.get("nodes", [])
                         if n.get("role") == "coder"
                         and n.get("status") in ("READY", "RUNNING", "SUCCESS")]
        check(not coding_active,
              "技术方案评审期间编码未启动（异常活动：%s）" % (coding_active[:4] or "无"))
        code, approved = call(
            "/api/nodes/%s/approval" % technical["id"],
            {"decision": "approve", "comment": "技术方案、接口和风险确认"})
        check(code == 200 and approved.get("ok"), "技术方案评审通过")
        third = wait_until(
            lambda s: any(n.get("status") == "WAITING_HUMAN"
                          and n.get("type") == "approval"
                          and n.get("id") not in (first["id"], technical["id"])
                          for n in s.get("nodes", [])),
            timeout=60)
        third_wait = [n for n in third.get("nodes", [])
                      if n.get("status") == "WAITING_HUMAN"
                      and n.get("type") == "approval"
                      and n.get("id") not in (first["id"], technical["id"])]
        check(len(third_wait) == 1, "走到第三个审核节点")
        test_review = third_wait[0] if third_wait else {}
        check(test_review.get("name") == "测试结果审核",
              "第三个审核是测试结果审核（实际 %s）" % test_review.get("name"))
        third_nodes = by_id(third)
        test_evidence = [third_nodes[d] for d in test_review.get("deps") or []
                         if d in third_nodes]
        check(bool(test_evidence and all(n.get("status") in ("SUCCESS", "SKIPPED")
                                         for n in test_evidence)),
              "测试结果审核等待前置测试节点完成")
        check(any((n.get("output") or {}).get("artifact") == "test-v1"
                  for n in third_nodes.values()),
              "测试结果审核前已有 test-v1 结果可供核对")
        test_node_id = test_review.get("return_to")
        test_attempts = len(third_nodes[test_node_id].get("attempts") or [])
        code, rejected_test = call(
            "/api/nodes/%s/approval" % test_review["id"],
            {"decision": "reject", "comment": "补充失败项复现信息后重新运行集成测试"})
        check(code == 200 and rejected_test.get("ok"), "测试结果审核可退回测试节点")
        test_again = wait_until(
            lambda s: any(n.get("id") == test_review["id"]
                          and n.get("status") == "WAITING_HUMAN"
                          for n in s.get("nodes", [])),
            timeout=60)
        retry_nodes = by_id(test_again)
        check(len(retry_nodes[test_node_id].get("attempts") or []) > test_attempts,
              "测试审核退回后重新执行测试结果节点")
        third_nodes = retry_nodes
        code, approved = call(
            "/api/nodes/%s/approval" % test_review["id"],
            {"decision": "approve", "comment": "测试数量、验收映射与遗留问题已核对"})
        check(code == 200 and approved.get("ok"), "测试结果审核通过")
        fourth = wait_until(
            lambda s: any(n.get("status") == "WAITING_HUMAN"
                          and n.get("type") == "approval"
                          and n.get("id") not in (first["id"], technical["id"],
                                                  test_review["id"])
                          for n in s.get("nodes", [])),
            timeout=60)
        fourth_wait = [n for n in fourth.get("nodes", [])
                       if n.get("status") == "WAITING_HUMAN"
                       and n.get("type") == "approval"
                       and n.get("id") not in (first["id"], technical["id"],
                                               test_review["id"])]
        check(len(fourth_wait) == 1, "走到第四个审核节点")
        delivery = fourth_wait[0] if fourth_wait else {}
        check(delivery.get("name") == "交付审核",
              "第四个审核是交付审核（实际 %s）" % delivery.get("name"))
        fourth_nodes = by_id(fourth)
        check(all(fourth_nodes[d].get("status") in ("SUCCESS", "SKIPPED")
                  for d in delivery.get("deps") or [] if d in fourth_nodes),
              "测试与评审链路完成后才进入交付审核")
        code, approved = call(
            "/api/nodes/%s/approval" % delivery["id"],
            {"decision": "approve", "comment": "交付内容确认"})
        check(code == 200 and approved.get("ok"), "交付审核通过")
        final = wait_until(
            lambda s: s.get("run", {}).get("status") in ("SUCCESS", "FAILED"),
            timeout=60)
        check(final.get("run", {}).get("status") == "SUCCESS",
              "审核通过后运行成功结束")
        history = final.get("run", {}).get("approval_history") or []
        check(len(history) == 6, "运行记录保留 6 次审核操作（实际 %d）" % len(history))
        check(any(h.get("decision") == "REJECTED" and h.get("return_to") == pm_id
                  for h in history), "审核历史记录退回目标和意见")
        check(any(e.get("type") == "approval.returned"
                  for e in final.get("events", [])),
              "时间线记录审核退回事件")

        print("\n结果:", "PASS" if not FAIL else "FAIL",
              "(%d/%d)" % (len(PASS), len(PASS) + len(FAIL)))
        return 0 if not FAIL else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
