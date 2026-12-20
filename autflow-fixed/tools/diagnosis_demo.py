# -*- coding: utf-8 -*-
"""问题诊断台账的最小可运行示例。

运行：
    python tools/diagnosis_demo.py

示例完全使用临时工作区，不会修改真实运行的数据。
它演示：
1. 节点等待人工处理时生成问题卡片和可执行动作；
2. 页面刷新不会让 occurrence 膨胀；
3. 节点/运行成功后凭客观证据核销；
4. 已核销问题再次出现时标记为回归；
5. 问题暂时消失但没有通过证据时保持待核验，再次出现标记为未解决。
"""

import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, TOOLS)
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import contract
import diagnose
from contract_runtime_test import demo_workflow


def _workspace():
    root = tempfile.mkdtemp(prefix="autflow-diagnosis-demo-")
    workspace = os.path.join(root, "workspace")
    os.makedirs(os.path.join(workspace, ".autflow"), exist_ok=True)
    contract.write_contract(workspace, contract.generate_contract(
        demo_workflow(), freeze=True))
    return root, workspace


def _print_step(no, title, result):
    print("\n[%s] %s" % (no, title))
    print("  status=%s  summary=%s" % (result.get("status"), result.get("summary")))
    for finding in result.get("findings") or []:
        actions = ", ".join(
            "%s(%s)" % (item.get("label"), item.get("type"))
            for item in (finding.get("fix_actions") or []))
        print("  [%s] %s | occurrences=%s | actions=%s" % (
            finding.get("status"), finding.get("title"),
            finding.get("occurrences"), actions or "无"))
    for finding in result.get("fixed") or []:
        print("  [fixed] %s | 待核验：%s" % (
            finding.get("title"), finding.get("pending_reason")))
    for finding in result.get("resolved") or []:
        print("  [closed] %s | 证据：%s" % (
            finding.get("title"), finding.get("closed_evidence")))


def scenario_lifecycle():
    root, workspace = _workspace()
    try:
        node = {
            "id": "N1", "name": "实现登录接口", "status": "WAITING_HUMAN",
            "message": "模型超时，等待人工处理", "rollback_to": "N1",
        }
        waiting = {"run_id": "RUN-DEMO-1", "status": "WAITING_HUMAN"}
        first = diagnose.build_diagnosis(
            waiting, [node], workspace=workspace,
            now="2026-01-01T10:00:00+0800")
        _print_step(1, "节点等待人工处理：生成问题卡片和动作", first)

        again = diagnose.build_diagnosis(
            waiting, [node], workspace=workspace,
            now="2026-01-01T10:01:00+0800")
        _print_step(2, "刷新诊断页：问题不重复，occurrence 不变", again)

        ok_node = {"id": "N1", "name": "实现登录接口", "status": "SUCCESS"}
        ok_run = {"run_id": "RUN-DEMO-1", "status": "SUCCESS"}
        closed = diagnose.build_diagnosis(
            ok_run, [ok_node], workspace=workspace,
            now="2026-01-01T10:02:00+0800")
        _print_step(3, "节点和运行成功：凭客观证据核销", closed)

        regressed = diagnose.build_diagnosis(
            waiting, [node], workspace=workspace,
            now="2026-01-01T10:03:00+0800")
        _print_step(4, "同一问题再次出现：标记为回归", regressed)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def scenario_fixed():
    root, workspace = _workspace()
    try:
        os.makedirs(os.path.join(workspace, "tests"), exist_ok=True)
        with open(os.path.join(workspace, "tests", "test_n2.py"), "w",
                  encoding="utf-8") as fh:
            fh.write("def test_n2():\n    assert True\n")
        node = {
            "id": "N2", "name": "登录测试", "status": "FAILED",
            "message": "测试失败", "test_files": ["tests/test_n2.py"],
        }
        waiting = {"run_id": "RUN-DEMO-2", "status": "FAILED"}
        first = diagnose.build_diagnosis(
            waiting, [node], workspace=workspace,
            now="2026-01-01T11:00:00+0800")
        _print_step(1, "测试节点失败", first)

        ok_node = dict(node)
        ok_node["status"] = "SUCCESS"
        ok_run = {"run_id": "RUN-DEMO-2", "status": "SUCCESS"}
        pending = diagnose.build_diagnosis(
            ok_run, [ok_node], workspace=workspace,
            now="2026-01-01T11:01:00+0800")
        _print_step(2, "节点成功但缺少当前测试报告：保持待核验", pending)

        unresolved = diagnose.build_diagnosis(
            waiting, [node], workspace=workspace,
            now="2026-01-01T11:02:00+0800")
        _print_step(3, "待核验问题再次出现：标记为未解决", unresolved)
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    print("=" * 64)
    print("场景一：open -> closed -> regressed")
    print("=" * 64)
    scenario_lifecycle()
    print("\n" + "=" * 64)
    print("场景二：open -> fixed -> unresolved")
    print("=" * 64)
    scenario_fixed()
