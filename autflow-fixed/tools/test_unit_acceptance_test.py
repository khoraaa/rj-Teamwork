#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""阶段 3 测试单元验收：人工门、环境阻断、错误分级、回退熔断和报告门。"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import test_unit


def task_with(*criteria):
    return {
        "id": "T-TEST",
        "module": "demo",
        "acceptance": list(criteria),
        "acceptance_sources": ["SPEC/M1/acceptance/%d" % (i + 1)
                               for i in range(len(criteria))],
        "files": ["tests/test_demo.py"],
    }


class TestUnitAcceptance(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="autflow-test-unit-")
        self.workspace = os.path.join(self.root, "workspace")
        os.makedirs(os.path.join(self.workspace, "src"), exist_ok=True)
        with open(os.path.join(self.workspace, "src", "service.py"), "w",
                  encoding="utf-8") as stream:
            stream.write("def add(a, b):\n    return a + b\n")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def stage(self, code, task=None, node_id="T1", files=None):
        task = task or task_with("两数相加")
        node = {"id": node_id, "task_id": task["id"]}
        stage = test_unit.stage_dir(self.workspace, node_id, 1)
        os.makedirs(stage, exist_ok=True)
        rels = files or ["tests/test_demo.py"]
        for index, rel in enumerate(rels):
            target = os.path.join(stage, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w", encoding="utf-8") as stream:
                stream.write(code[index] if isinstance(code, list) else code)
        test_unit._write_manifest(stage, rels, task, node)
        return stage, node, task

    def test_acceptance_ids_and_source_mapping(self):
        task = task_with("注册成功", "重复注册被拒")
        items = test_unit.acceptance_spec(task)
        self.assertEqual([item["id"] for item in items], ["AC-1", "AC-2"])
        self.assertEqual(items[1]["source"], "SPEC/M1/acceptance/2")
        mapping = test_unit.scan_acceptance_map({
            "tests/test_demo.py": (
                "# acceptance: AC-2\n"
                "def test_duplicate_register():\n"
                "    assert True\n\n"
                "def test_ac1_register_success():\n"
                "    assert True\n"
            )
        })
        found = {
            item["case_id"]: item["acceptance_ids"]
            for item in mapping["tests/test_demo.py"]
        }
        self.assertEqual(found["test_duplicate_register"], ["AC-2"])
        self.assertEqual(found["test_ac1_register_success"], ["AC-1"])

    def test_test_gen_writes_only_staging_and_does_not_execute(self):
        class FakeClient:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, tools=None, timeout=60, ai_id=None):
                self.calls += 1
                if self.calls == 1:
                    return {
                        "content": "",
                        "tool_calls": [{
                            "id": "w1", "name": "write_file",
                            "arguments": {
                                "path": "tests/test_demo.py",
                                "content": (
                                    "def test_ac1_add():\n"
                                    "    from src.service import add\n"
                                    "    assert add(1, 2) == 3\n"
                                ),
                            },
                        }],
                        "usage": {"in": 1, "out": 1},
                    }
                return {
                    "content": "",
                    "tool_calls": [{
                        "id": "f1", "name": "finish",
                        "arguments": {
                            "summary": "生成 AC-1 用例",
                            "files": ["tests/test_demo.py"],
                        },
                    }],
                    "usage": {"in": 1, "out": 1},
                }

        agent = test_unit.TestGenAgent(
            FakeClient(), {"max_steps": 4}, self.workspace)
        result = agent.run(
            {"id": "T1", "task_id": "T1", "name": "测试", "kind": "verification"},
            {"task": task_with("两数相加"), "attempt": 1},
        )
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual(result["output"]["test_files"], ["tests/test_demo.py"])
        self.assertFalse(os.path.exists(
            os.path.join(self.workspace, "tests", "test_demo.py")))
        staged = result["output"]["test_stage"]
        self.assertTrue(os.path.isfile(os.path.join(staged, "tests", "test_demo.py")))
        self.assertFalse(os.path.exists(
            os.path.join(self.workspace, ".autflow", "junit-T1.xml")))

    def test_passing_test_writes_structured_report(self):
        stage, node, task = self.stage(
            "def test_ac1_add():\n"
            "    from src.service import add\n"
            "    assert add(1, 2) == 3\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertTrue(result["ok"], result)
        report = result["report"]
        self.assertEqual(report["summary"], {
            "passed": 1, "failed": 0, "skipped": 0, "collect_errors": 0,
        })
        self.assertEqual(report["cases"][0]["acceptance_id"], "AC-1")
        self.assertEqual(report["coverage"][0]["status"], "covered")
        self.assertIn("-m pytest", result["output"]["command"])
        self.assertEqual(result["report"]["runner"], "pytest")
        self.assertTrue(os.path.isfile(os.path.join(
            self.workspace, "test_report.json")))
        self.assertTrue(os.path.isfile(result["output"]["test_report_path"]))
        reviewed = test_unit.review_report(
            self.workspace, task, result["output"]["test_report_path"])
        self.assertTrue(reviewed["ok"], reviewed)
        self.assertTrue(reviewed["output"]["merged"])

    def test_assertion_failure_is_graded_and_keeps_tail(self):
        stage, node, task = self.stage(
            "def test_ac1_add():\n"
            "    assert 1 + 1 == 3, 'intentional assertion'\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "FAILED_ASSERTION")
        self.assertIn("intentional assertion",
                      result["report"]["output_tail"])
        self.assertEqual(result["report"]["summary"]["failed"], 1)

    def test_missing_dependency_is_blocked_before_execution(self):
        stage, node, task = self.stage(
            "def test_ac1_env():\n"
            "    import package_that_does_not_exist_98765\n"
            "    assert package_that_does_not_exist_98765\n"
        )
        with mock.patch.object(test_unit, "_run_process") as run:
            result = test_unit.execute_test_unit(
                self.workspace, stage, node, task, timeout=10)
        self.assertEqual(result["error"]["code"], "FAILED_ENV")
        self.assertIn("package_that_does_not_exist_98765",
                      result["error"]["reason"])
        run.assert_not_called()

    def test_syntax_error_is_test_code_error(self):
        stage, node, task = self.stage(
            "def test_ac1_broken(:\n"
            "    assert True\n"
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertEqual(result["error"]["code"], "FAILED_TEST")
        self.assertEqual(result["report"]["summary"]["collect_errors"], 1)

    def test_missing_acceptance_case_is_reported(self):
        stage, node, task = self.stage(
            "def test_ac1_add():\n"
            "    assert True\n",
            task=task_with("两数相加", "非法输入被拒"),
        )
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=10)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "FAILED_COVERAGE")
        self.assertEqual(result["report"]["uncovered_acceptance"], ["AC-2"])
        self.assertIn("有未验证的验收条款", result["error"]["reason"])

    def test_timeout_kills_test_process_tree(self):
        stage, node, task = self.stage(
            "import time\n"
            "def test_ac1_slow():\n"
            "    time.sleep(30)\n"
        )
        started = os.times().elapsed
        result = test_unit.execute_test_unit(
            self.workspace, stage, node, task, timeout=1)
        elapsed = os.times().elapsed - started
        self.assertEqual(result["error"]["code"], "FAILED_TIMEOUT")
        self.assertTrue(result["report"]["timeout"])
        self.assertLess(elapsed, 8)
        self.assertIn("强制终止进程树", result["error"]["reason"])

    def test_review_rejects_broken_or_incomplete_report(self):
        task = task_with("两数相加")
        path = os.path.join(self.workspace, "test_report.json")
        with open(path, "w", encoding="utf-8") as stream:
            json.dump({
                "summary": {"passed": 1, "failed": 0, "skipped": 0,
                            "collect_errors": 0},
                "cases": [{"id": "test_ac1_add", "acceptance_id": "AC-1",
                           "status": "passed", "file": "tests/test_demo.py"}],
                "coverage": [{"acceptance_id": "AC-1", "status": "uncovered",
                              "case_id": ""}],
            }, stream)
        result = test_unit.review_report(self.workspace, task, path)
        self.assertFalse(result["ok"])
        self.assertIn("有未验证的验收条款", result["error"]["reason"])

    def test_review_rejects_empty_report_even_with_zero_failures(self):
        task = task_with("两数相加")
        path = os.path.join(self.workspace, "test_report.json")
        with open(path, "w", encoding="utf-8") as stream:
            json.dump({
                "summary": {"passed": 0, "failed": 0, "skipped": 0,
                            "collect_errors": 0},
                "cases": [],
                "coverage": [],
            }, stream)
        result = test_unit.review_report(self.workspace, task, path)
        self.assertFalse(result["ok"])
        self.assertIn("没有任何测试用例", result["error"]["reason"])


class EngineTestUnitIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data_dir = tempfile.TemporaryDirectory(prefix="autflow-test-engine-")
        os.environ["AUTFLOW_DATA_DIR"] = cls.data_dir.name
        os.environ.pop("AUTFLOW_ENABLE_LOCAL_CODE_EXECUTION", None)
        global server
        import server as server_module
        server = server_module

    @classmethod
    def tearDownClass(cls):
        cls.data_dir.cleanup()

    def setUp(self):
        with server.ENGINE.lock:
            server.ENGINE.run["status"] = "IDLE"
            server.ENGINE.run["artifacts"] = []
            server.ENGINE.run["stats"] = {
                "dispatched": 0, "retries": 0, "skipped": 0,
                "human_waits": 0, "approval_returns": 0,
            }
            server.ENGINE.run["workspace"] = self.data_dir.name
            server.ENGINE.run["elapsed"] = 10
            server.ENGINE._thread = None

    def make_nodes(self):
        impl = {
            "id": "I1", "type": "agent", "kind": "implementation",
            "role": "coder", "status": "SUCCESS", "attempts": [{"attempt": 1}],
            "deps": [], "logs": [], "output": {}, "gate": {},
        }
        test = {
            "id": "T1", "type": "agent", "kind": "verification",
            "role": "tester", "status": "RUNNING", "deps": ["I1"],
            "attempts": [{"attempt": 1, "result": "running"}],
            "logs": [], "output": {}, "gate": {},
            "test_phase": "approved", "test_stage": "",
            "test_timeout": 60, "max_rollbacks": 3, "rollback_count": 0,
            "rework_history": [],
        }
        server.ENGINE.run["nodes"] = {"I1": impl, "T1": test}
        server.ENGINE.run["edges"] = [{"source": "I1", "target": "T1", "active": True}]
        return impl, test

    def failure(self, code, reason):
        return server.AgentResult.failure(server.make_error(code, reason))

    def test_assertion_rework_targets_implementation_with_last_50_lines(self):
        impl, test = self.make_nodes()
        lines = "\n".join("line-%d" % i for i in range(1, 81))
        result = self.failure("FAILED_ASSERTION", "assertion")
        result.output = {"artifact": "test-v1", "passed": 0, "total": 1,
                         "output_tail": lines, "test_report": {},
                         "test_report_path": "", "test_files": []}
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(test, result)
        self.assertEqual(impl["status"], "READY")
        self.assertEqual(test["status"], "PENDING")
        self.assertNotIn("line-1\n", impl["rework_context"])
        self.assertIn("line-80", impl["rework_context"])
        self.assertEqual(len(impl["rework_context"].splitlines()), 50)

    def test_environment_failure_escalates_without_rollback(self):
        _impl, test = self.make_nodes()
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(
                test, self.failure("FAILED_ENV", "缺少依赖"))
        self.assertEqual(test["status"], "WAITING_HUMAN")
        self.assertEqual(test["rollback_count"], 0)
        self.assertEqual(server.ENGINE.run["status"], "WAITING_HUMAN")

    def test_third_consecutive_rollback_opens_circuit(self):
        _impl, test = self.make_nodes()
        test["rollback_count"] = 2
        with server.ENGINE.lock:
            server.ENGINE._handle_test_failure(
                test, self.failure("FAILED_TEST", "测试代码错误"))
        self.assertEqual(test["rollback_count"], 3)
        self.assertEqual(test["status"], "WAITING_HUMAN")
        self.assertEqual(server.ENGINE.run["status"], "WAITING_HUMAN")

    def test_review_gate_requires_explicit_approval(self):
        _impl, test = self.make_nodes()
        test["status"] = "WAITING_REVIEW"
        test["test_phase"] = "review"
        server.ENGINE.run["status"] = "WAITING_REVIEW"
        with server.ENGINE.lock:
            ok, reason = server.ENGINE.review_test("T1", "approve", "验收映射完整")
        self.assertTrue(ok, reason)
        self.assertEqual(test["status"], "READY")
        self.assertEqual(test["test_phase"], "approved")
        self.assertEqual(server.ENGINE.run["status"], "RUNNING")


if __name__ == "__main__":
    unittest.main(verbosity=2)
