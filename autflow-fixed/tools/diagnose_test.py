# -*- coding: utf-8 -*-
"""运行级问题诊断与问题台账的回归测试。"""

import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, TOOLS)

import contract
import diagnose
import server
from contract_runtime_test import demo_workflow


def valid_contract():
    return contract.generate_contract(demo_workflow(), freeze=True)


def write_valid_contract(workspace):
    item = valid_contract()
    contract.write_contract(workspace, item)
    return item


class DiagnoseTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-diagnose-")
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(self.workspace, exist_ok=True)
        os.makedirs(os.path.join(self.workspace, ".autflow"), exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def test_blocked_node_reports_and_ledger(self):
        write_valid_contract(self.workspace)
        nodes = [{
            "id": "N1", "name": "T11 单元测试", "status": "WAITING_HUMAN",
            "message": "测试生成失败，已转人工",
            "retry_unchanged": 2,
            "attempts": [{"attempt": 1, "diagnosis": {
                "class": "TEST_GEN", "title": "测试生成失败",
                "cause": "没有写入可用测试文件", "advice": "检查测试生成提示词",
                "evidence": "tests/test_m1.py 未生成"}}],
            "test_report": {"run_id": "RUN-OTHER", "node_id": "N1", "attempt": 1,
                            "totals": {"failed": 1}},
        }, {
            "id": "N2", "name": "T12 测试", "status": "FAILED",
            "message": "测试文件缺失", "test_files": ["tests/test_missing.py"],
        }]
        run_obj = {"run_id": "RUN-DIAG-1", "status": "WAITING_HUMAN",
                   "nodes": {n["id"]: n for n in nodes}}
        result = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace,
                                          now="2026-01-01T10:00:00+0800")
        self.assertTrue(result["ok"])
        self.assertEqual("blocked", result["status"])
        titles = [x["title"] for x in result["findings"]]
        self.assertTrue(any("等待人工处理" in title for title in titles))
        self.assertTrue(any("重复失败" in title for title in titles))
        self.assertTrue(any("测试报告缺少本次运行的出处" in title for title in titles))
        self.assertTrue(any("测试文件不在工作区" in title for title in titles))
        path = os.path.join(self.workspace, ".autflow", "diagnosis.json")
        self.assertTrue(os.path.isfile(path))
        with open(path, encoding="utf-8") as fh:
            first = json.load(fh)
        first_occurrences = {k: v["occurrences"] for k, v in first["findings"].items()}
        self.assertTrue(all(v == 1 for v in first_occurrences.values()))

        # 相同状态再检查：问题不重复堆积，occurrence 不因 UI 刷新而膨胀。
        again = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace,
                                         now="2026-01-01T10:01:00+0800")
        self.assertEqual(len(result["findings"]), len(again["findings"]))
        with open(path, encoding="utf-8") as fh:
            second = json.load(fh)
        self.assertEqual(first_occurrences,
                         {k: v["occurrences"] for k, v in second["findings"].items()})

        # 问题修复后：开放列表清空，原问题归档为 resolved。
        fixed_nodes = [{"id": "N1", "name": "T11 单元测试", "status": "SUCCESS"},
                       {"id": "N2", "name": "T12 测试", "status": "SUCCESS"}]
        fixed_run = {"run_id": "RUN-DIAG-1", "status": "SUCCESS"}
        resolved = diagnose.build_diagnosis(fixed_run, fixed_nodes,
                                            workspace=self.workspace,
                                            now="2026-01-01T10:02:00+0800")
        self.assertEqual([], resolved["findings"])
        self.assertTrue(resolved["resolved"])
        self.assertTrue(resolved["fixed"])
        with open(path, encoding="utf-8") as fh:
            final = json.load(fh)
        self.assertTrue(any(v.get("status") in ("closed", "resolved")
                            for v in final["findings"].values()))
        self.assertTrue(any(v.get("status") == "fixed"
                            for v in final["findings"].values()))

    def test_ledger_fix_actions_and_regression(self):
        write_valid_contract(self.workspace)
        nodes = [{
            "id": "N1", "name": "实现", "status": "WAITING_HUMAN",
            "message": "模型超时，等待人工处理", "rollback_to": "N1",
        }]
        run_obj = {"run_id": "RUN-DIAG-5", "status": "WAITING_HUMAN",
                   "nodes": {"N1": nodes[0]}}
        first = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace,
                                         now="2026-01-01T11:00:00+0800")
        card = next(x for x in first["findings"] if x.get("category") == "node")
        self.assertEqual("open", card["status"])
        self.assertEqual(2, len(card.get("fix_actions") or []))
        self.assertEqual(["retry", "rollback"],
                         [x.get("type") for x in card["fix_actions"]])
        self.assertEqual("N1", card["fix_actions"][0]["node_id"])

        # 同一问题再次诊断：保持 open，不能因为刷新界面重新计数。
        again = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace,
                                         now="2026-01-01T11:01:00+0800")
        same = next(x for x in again["findings"] if x.get("id") == card["id"])
        self.assertEqual("open", same["status"])
        self.assertEqual(1, same["occurrences"])

        # 客观证据出现：节点成功且运行成功，凭证据核销。
        ok_nodes = [{"id": "N1", "name": "实现", "status": "SUCCESS"}]
        ok_run = {"run_id": "RUN-DIAG-5", "status": "SUCCESS"}
        closed = diagnose.build_diagnosis(ok_run, ok_nodes, workspace=self.workspace,
                                          now="2026-01-01T11:02:00+0800")
        self.assertEqual([], closed["findings"])
        closed_card = next(x for x in closed["resolved"] if x.get("id") == card["id"])
        self.assertEqual("closed", closed_card["status"])
        self.assertIn("已成功", closed_card.get("closed_evidence") or "")

        # 已核销问题再次出现：标为回归，而不是当作新问题从 1 开始。
        regressed = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace,
                                             now="2026-01-01T11:03:00+0800")
        bad = next(x for x in regressed["findings"] if x.get("id") == card["id"])
        self.assertEqual("regressed", bad["status"])
        self.assertTrue(bad.get("reopened"))
        self.assertEqual(2, bad["occurrences"])
        self.assertEqual(1, regressed["summary"]["regressed"])
        self.assertTrue(bad.get("fix_actions"))

        # 回归问题再次拿到客观证据后重新核销。
        closed2 = diagnose.build_diagnosis(ok_run, ok_nodes, workspace=self.workspace,
                                           now="2026-01-01T11:04:00+0800")
        self.assertEqual([], closed2["findings"])
        self.assertTrue(any(x.get("id") == card["id"] and x.get("status") == "closed"
                            for x in closed2["resolved"]))

    def test_ledger_fixed_then_unresolved(self):
        write_valid_contract(self.workspace)
        os.makedirs(os.path.join(self.workspace, "tests"), exist_ok=True)
        with open(os.path.join(self.workspace, "tests", "test_x.py"),
                  "w", encoding="utf-8") as fh:
            fh.write("def test_x():\n    assert True\n")
        node = {"id": "N1", "name": "测试节点", "status": "FAILED",
                "message": "测试失败", "test_files": ["tests/test_x.py"]}
        run_obj = {"run_id": "RUN-DIAG-6", "status": "WAITING_HUMAN",
                   "nodes": {"N1": node}}
        first = diagnose.build_diagnosis(run_obj, [node], workspace=self.workspace,
                                         now="2026-01-01T12:00:00+0800")
        card = next(x for x in first["findings"] if x.get("category") == "node")

        # 节点成功但缺少当前测试报告：问题从列表消失，但不能核销。
        ok_node = dict(node)
        ok_node["status"] = "SUCCESS"
        ok_run = {"run_id": "RUN-DIAG-6", "status": "SUCCESS"}
        pending = diagnose.build_diagnosis(ok_run, [ok_node], workspace=self.workspace,
                                           now="2026-01-01T12:01:00+0800")
        self.assertEqual([], pending["findings"])
        fixed = next(x for x in pending["fixed"] if x.get("id") == card["id"])
        self.assertEqual("fixed", fixed["status"])
        self.assertIn("缺少当前测试报告", fixed.get("pending_reason") or "")
        self.assertNotIn("fix_actions", fixed)

        # 同一问题再次出现：标为 unresolved（修复过但没修好），occurrence 递增。
        again = diagnose.build_diagnosis(run_obj, [node], workspace=self.workspace,
                                         now="2026-01-01T12:02:00+0800")
        unresolved = next(x for x in again["findings"] if x.get("id") == card["id"])
        self.assertEqual("unresolved", unresolved["status"])
        self.assertEqual(2, unresolved["occurrences"])
        self.assertEqual(1, again["summary"]["unresolved"])

    def test_contract_missing_invalid_and_valid(self):
        nodes = [{"id": "N1", "task_id": "T1", "status": "SUCCESS"}]
        run_obj = {"run_id": "RUN-DIAG-2", "status": "SUCCESS"}
        missing = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace)
        self.assertTrue(any(x["category"] == "contract" and
                            "缺少项目契约" in x["title"] for x in missing["findings"]))
        with open(os.path.join(self.workspace, ".autflow", "contract.json"),
                  "w", encoding="utf-8") as fh:
            fh.write("{broken json")
        broken = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace)
        self.assertTrue(any(x["category"] == "contract" and
                            "契约校验失败" in x["title"] for x in broken["findings"]))
        write_valid_contract(self.workspace)
        valid = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace)
        self.assertFalse(any(x["category"] == "contract" for x in valid["findings"]))

    def test_deliverable_success_gaps(self):
        write_valid_contract(self.workspace)
        run_obj = {"run_id": "RUN-DIAG-3", "status": "SUCCESS"}
        nodes = [{"id": "N1", "status": "SUCCESS"}]
        deliverable = {
            "ok": True, "status": "SUCCESS", "ready": False,
            "not_ready_reason": "仍有 2 项测试未通过",
            "acceptance": [{"node_id": "N1", "id": "AC-1", "text": "接口可用",
                            "status": "missing"}],
            "manual_pending": [{"acceptance_id": "AC-2", "file": "tests/test_m1.py"}],
            "files": [{"path": "empty.py", "size": 0},
                      {"path": "pkg/__init__.py", "size": 0}], "file_count": 2,
        }
        result = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace,
                                          deliverable=deliverable)
        titles = [x["title"] for x in result["findings"]]
        self.assertTrue(any("交付成果尚未就绪" in title for title in titles))
        self.assertTrue(any("验收条款没有测试用例" in title for title in titles))
        self.assertTrue(any("需要人工验证" in title and
                            x["severity"] == "info"
                            for x in result["findings"] for title in [x["title"]]))
        self.assertTrue(any("空文件" in title for title in titles))
        self.assertTrue(any("可运行入口" in title for title in titles))
        empty_file_finding = next(x for x in result["findings"] if "空文件" in x["title"])
        self.assertIn("empty.py", empty_file_finding["detail"])
        self.assertNotIn("__init__.py", empty_file_finding["detail"])

    def test_run_status_mismatch(self):
        write_valid_contract(self.workspace)
        run_obj = {"run_id": "RUN-DIAG-4", "status": "WAITING_HUMAN"}
        nodes = [{"id": "N1", "status": "SUCCESS"}]
        result = diagnose.build_diagnosis(run_obj, nodes, workspace=self.workspace)
        self.assertTrue(any(x["category"] == "run" and
                            x["title"] == "运行状态与节点状态不一致"
                            for x in result["findings"]))

    def test_endpoint(self):
        write_valid_contract(self.workspace)
        run_obj = {"run_id": "RUN-DIAG-9", "status": "FAILED"}
        nodes = [{"id": "N1", "name": "实现", "status": "FAILED",
                  "message": "模型超时"}]
        handler = object.__new__(server.Handler)
        handler._workspace_of = lambda run_id: self.workspace
        handler._run_record = lambda run_id: (run_obj, nodes)
        handler._json = lambda data, status=200: {"json": data, "status": status}
        response = handler._run_diagnose("RUN-DIAG-9")
        self.assertEqual(200, response["status"])
        data = response["json"]
        self.assertTrue(data["ok"])
        self.assertEqual("RUN-DIAG-9", data["run_id"])
        self.assertTrue(any(x["node_id"] == "N1" for x in data["findings"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
